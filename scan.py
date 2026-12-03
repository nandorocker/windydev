#!/usr/bin/env python3
"""Automatic, registration-free dev-session detector for the Windy landing page.

Continuously finds loopback-only (127.0.0.1/::1) dev-server HTTP listeners
already running on this host and publishes each one through a *background*
Tailscale Serve mapping at the same port number, with no invocation required
-- unlike dev.py's `run`/`auto`/`expose`, which only publish a session you
explicitly started through them. This module never starts, stops, or
supervises anything; it only detects and (un)publishes. dev.py remains
available, unmodified, for manual supervised sessions (memory/CPU limits,
explicit TTL) -- this file imports a few of its shared primitives rather
than duplicating them.

Safety property this is built around: never publish a loopback listener that
isn't actually a dev server. Plain "any loopback HTTP listener" is not a
safe signal on this host -- it would also catch OpenCode's own control
listener (`opencode serve --hostname=127.0.0.1 --port=NNNNN`) and
cloudflared's local metrics listener, neither of which may ever be
tailnet-published. So a listener is only a candidate when its owning
process's argv matches a known dev-server invocation (see
`dev_server_label`), in addition to being loopback-bound, not on a reserved
port, and HTTP-live.
"""
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import dev  # HOSTNAME, CATALOG_PATH, atomic_json, now, url_for, NAME_RE

POLL_INTERVAL = 5
STATE_ROOT = dev.STATE_ROOT
OWNED_PATH = STATE_ROOT / "owned.json"
CATALOG_PATH = STATE_ROOT / "discovered.json"

# Infrastructure and the standalone Development view.
RESERVED_PORTS = {22, 25, 80, 139, 443, 445, 8080, 8443, 9119, 11434, dev.DASHBOARD_PORT}

# Tier 1: a specific dev-server tool name found anywhere in the first dozen
# argv tokens is an unconditional match. Safe as a bare match because a
# listener only ever reaches this check after already being confirmed as a
# loopback-bound HTTP listener -- these names aren't otherwise ambiguous.
DEV_SERVER_TOKENS = {
    "vite", "next", "astro", "storybook", "remix", "svelte-kit",
    "webpack-dev-server", "parcel", "gatsby", "nuxt", "ng", "hugo",
    "jekyll", "manage.py", "uvicorn", "gunicorn", "flask", "rails",
}
# Landing-page runtime label must match ^[a-z][a-z0-9_-]{0,15}$ (16 chars,
# no dots) -- a couple of matched tokens need a shorter/cleaner display label.
LABEL_OVERRIDES = {"webpack-dev-server": "webpack", "manage.py": "django"}

# Tier 2: a bare package-manager/runtime wrapper only counts alongside a
# dev-shaped subcommand. Unlike Tier 1, these names are too generic to trust
# alone -- `npm test`, `npm run build`, etc. must not qualify.
WRAPPER_EXES = {"npm", "npx", "pnpm", "pnpx", "yarn", "yarnpkg", "bun", "bunx", "deno"}
DEV_SUBCOMMANDS = {"dev", "start", "serve", "preview"}

# Bare interpreters (node, python, ruby, go, php, cargo, ...) never match on
# their own, deliberately: that would auto-publish any loopback listener
# merely written in a common language, not just dev servers.

SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".exe")
WORKTREE_HASH_RE = re.compile(r"^(.*)-[0-9a-f]{6,}$")
NAME_COLLAPSE_RE = re.compile(r"[^a-z0-9-]+")


def _basename_sans_suffix(token):
    name = Path(token).name.lower()
    for suffix in SCRIPT_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def dev_server_label(argv):
    """Return a coarse runtime label if argv is a known dev-server
    invocation eligible for automatic publishing, else None.

    Deliberately narrower than dev.py's cosmetic runtime_hint(): that
    function exists only to pick a landing-page icon for a session a human
    already chose to publish via `dev run`/`dev auto`, and falls back to
    labeling *any* bare interpreter (node/python/...). Reusing that fallback
    here as the eligibility gate would auto-publish arbitrary loopback
    listeners in those languages. This function has no such fallback.
    """
    if not isinstance(argv, (list, tuple)) or not argv:
        return None
    tokens = [t for t in argv[:12] if isinstance(t, str) and t]
    if not tokens:
        return None
    names = [_basename_sans_suffix(t) for t in tokens]

    for name in names:
        if name in DEV_SERVER_TOKENS:
            return LABEL_OVERRIDES.get(name, name)
    if names[0] in WRAPPER_EXES and DEV_SUBCOMMANDS & set(names[1:]):
        return names[0]
    if names[0] == "php" and "-s" in names[1:]:
        return "php"
    return None


class System:
    """External boundary; replace this object in tests."""

    def command(self, argv, timeout=10):
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)

    def loopback_listeners(self):
        """Return {port: {"host": "127.0.0.1"|"::1", "pids": {int, ...}}}
        for listeners bound exactly to a loopback address, with at least one
        resolvable owning pid. Docker-published services (docker-proxy runs
        as root) and other-user processes naturally show no pid here and are
        skipped -- the same non-root `ss` visibility boundary dev.py relies
        on.
        """
        result = self.command(["ss", "-H", "-ltnp"])
        listeners = {}
        other_hosts = {}
        for line in result.stdout.splitlines():
            fields = line.split()
            offset = 1 if fields and fields[0] == "tcp" else 0
            if len(fields) < 5 + offset:
                continue
            # Use the queue columns because process details may be absent.
            host, port = dev.split_ss_endpoint(fields[3 + offset])
            if not port.isdigit():
                continue
            port = int(port)
            if host not in ("127.0.0.1", "::1"):
                other_hosts.setdefault(port, set()).add(host)
                continue
            pids = {int(v) for v in re.findall(r"pid=(\d+)", line)}
            if not pids:
                continue
            entry = listeners.setdefault(port, {})
            entry.setdefault(host, set()).update(pids)
        shared = listeners.keys() & other_hosts.keys()
        if shared:
            result = self.command(["tailscale", "ip"])
            tailnet = set(result.stdout.split()) if result.returncode == 0 else set()
            for port in shared:
                if other_hosts[port] - tailnet:
                    del listeners[port]
        for port, addresses in listeners.items():
            host = "127.0.0.1" if "127.0.0.1" in addresses else "::1"
            listeners[port] = {"host": host, "pids": addresses[host]}
        return listeners

    def cmdline(self, pid):
        try:
            raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
        except OSError:
            return None
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        return argv or None

    def cwd(self, pid):
        try:
            return Path(f"/proc/{pid}/cwd").resolve()
        except OSError:
            return None

    def identity(self, pid):
        """PID plus kernel start tick, so a reused PID is a different server."""
        try:
            stat = (Path("/proc") / str(pid) / "stat").read_text()
            start_tick = int(stat.rpartition(") ")[2].split()[19])
            return f"{pid}:{start_tick}"
        except (OSError, ValueError, IndexError):
            return None

    def terminate(self, pid, instance):
        """Signal the pinned process, never a new occupant of a recycled PID."""
        fd = os.pidfd_open(pid)
        try:
            if self.identity(pid) != instance:
                return False
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            return True
        finally:
            os.close(fd)

    def branch(self, cwd):
        if not cwd:
            return None
        try:
            result = self.command(["git", "-C", str(cwd), "symbolic-ref", "--quiet", "--short", "HEAD"])
        except OSError:
            return None
        branch = result.stdout.strip() if result.returncode == 0 else ""
        if not branch or len(branch) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in branch):
            return None
        return branch

    def http_ready(self, url):
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                return response.status < 500
        except Exception as e:
            return getattr(e, "code", 599) < 500

    def serve_status(self):
        result = self.command(["tailscale", "serve", "status", "--json"])
        if result.returncode:
            raise dev.DevError("could not read Tailscale Serve status")
        status = json.loads(result.stdout)
        if not isinstance(status, dict):
            raise dev.DevError("invalid Tailscale Serve status")
        return status

    def serve_publish(self, port, target):
        result = self.command(["tailscale", "serve", "--bg", f"--https={port}", target])
        return result.returncode == 0

    def serve_unpublish(self, port):
        result = self.command(["tailscale", "serve", f"--https={port}", "off"])
        return result.returncode == 0


def foreground_ports(status):
    """Ports already covered by a dev.py-style Foreground mapping. Skipped
    entirely so this daemon never contends with an active `dev run`/`dev
    auto` session for the same external port -- the two systems otherwise
    can't see each other's mappings at all, since Tailscale nests Foreground
    entries under a "Foreground" key that Background mappings never use.
    """
    ports = set()

    def visit(value):
        if isinstance(value, dict):
            tcp = value.get("TCP", {})
            if isinstance(tcp, dict):
                ports.update(int(key) for key in tcp if key.isdigit())
            web = value.get("Web")
            if isinstance(web, dict):
                for key in web:
                    _, _, port_str = key.rpartition(":")
                    if port_str.isdigit():
                        ports.add(int(port_str))
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(status.get("Foreground", {}))
    return ports


def background_mappings(status):
    """{port: proxy_target} for every --bg Serve mapping. Unlike Foreground
    mappings, these appear directly at the top level of `status --json`
    (Web/TCP keys, no wrapper) -- verified empirically against Tailscale
    1.102.2, since this differs from dev.py's own Foreground-only parser.
    """
    web = status.get("Web")
    if not isinstance(web, dict):
        return {}
    result = {}
    for key, entry in web.items():
        _, _, port_str = key.rpartition(":")
        if not port_str.isdigit():
            continue
        handlers = entry.get("Handlers", {}) if isinstance(entry, dict) else {}
        if not isinstance(handlers, dict) or set(handlers) != {"/"}:
            continue
        if status.get("AllowFunnel", {}).get(key):
            continue
        root = handlers["/"]
        proxy = root.get("Proxy") if isinstance(root, dict) else None
        if proxy:
            result[int(port_str)] = proxy
    return result


def derive_name(cwd, port, taken):
    """Display name from a process's cwd basename. If the leaf looks like a
    worktree-hash directory (trailing `-<hex>` suffix, e.g. T3 Code's
    `t3code-8abfbba2`), use the parent segment instead -- verified against a
    live worktree cwd `.../worktrees/freelance-unlocked-web/t3code-8abfbba2`,
    which should show as `freelance-unlocked-web`. This heuristic is built
    from that one example; expect it to need adjustment for other tools'
    worktree-naming conventions.
    """
    leaf = cwd.name if cwd else ""
    if cwd and WORKTREE_HASH_RE.match(leaf) and cwd.parent.name:
        leaf = cwd.parent.name
    slug = NAME_COLLAPSE_RE.sub("-", leaf.lower()).strip("-")[:40]
    if not slug or not dev.NAME_RE.fullmatch(slug):
        slug = f"session-{port}"
    if slug in taken:
        suffix = f"-{port}"
        slug = slug[: 40 - len(suffix)] + suffix
    return slug


class OwnedStore:
    """Tracks which published ports this daemon itself created, so a
    restarted daemon can tell its own leftover --bg mappings apart from one
    a human made by hand with `tailscale serve` -- Background mappings are
    otherwise indistinguishable in `status --json` regardless of origin.
    """

    def __init__(self, path=OWNED_PATH):
        self.path = Path(path)

    def load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return {int(k): v for k, v in data.items()} if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, owned):
        dev.atomic_json(self.path, {str(k): v for k, v in owned.items()}, 0o600)


def find_candidates(system, reserved_ports, fg_ports):
    """One classified, HTTP-live candidate per port: {port: {label, name}}."""
    candidates = {}
    for port, info in system.loopback_listeners().items():
        if port in reserved_ports or port in fg_ports:
            continue
        for pid in sorted(info["pids"]):
            argv = system.cmdline(pid)
            label = dev_server_label(argv)
            if not label:
                continue
            url = f"http://{'127.0.0.1' if info['host'] == '127.0.0.1' else '[::1]'}:{port}/"
            if not system.http_ready(url):
                continue
            candidates[port] = {
                "label": label,
                "pid": pid,
                "instance": system.identity(pid),
                "cwd": system.cwd(pid),
                # "localhost", not a literal ::1/[::1], for an IPv6-loopback
                # backend: verified empirically that Tailscale 1.102.2's own
                # `--bg` proxy dialer accepts and stores a literal ::1
                # target but then fails every request with "500 unknown
                # proxy destination" -- a real limitation in Tailscale
                # itself, not something under this daemon's control.
                # "localhost" resolves to the same loopback address and
                # proxies correctly (confirmed: real response body, HTTP
                # 200, against a disposable ::1-only Vite server).
                "target": f"http://{'127.0.0.1' if info['host'] == '127.0.0.1' else 'localhost'}:{port}",
            }
            break
    return candidates


def tick(system, owned):
    """One reconciliation pass. `owned` is the previous {port: record} state
    (already cross-checked against live mappings by the caller); returns
    (new_owned, catalog_sessions).
    """
    status = system.serve_status()
    fg_ports = foreground_ports(status)
    live_bg = background_mappings(status)
    # Recognize only ports both recorded as ours and still live in Serve;
    # anything else in `owned` is stale bookkeeping from a mapping that's
    # already gone, and anything in live_bg but not in `owned` is foreign --
    # never touched.
    mine = {port for port in owned
            if live_bg.get(port) == owned[port]["target"] and port not in fg_ports}
    occupied = fg_ports | {int(key) for key in status.get("TCP", {}) if key.isdigit()}
    for key in status.get("Web", {}):
        _, _, port = key.rpartition(":")
        if port.isdigit():
            occupied.add(int(port))

    candidates = find_candidates(system, RESERVED_PORTS, occupied - mine)

    # Drop ownership we hold but that no longer has a valid candidate.
    for port in list(mine):
        candidate = candidates.get(port)
        if candidate and candidate["target"] == owned[port]["target"]:
            continue
        if not system.serve_unpublish(port):
            # Keep ownership so the next reconciliation can retry.
            candidates.pop(port, None)
            continue
        mine.remove(port)

    # Publish every valid candidate we don't already hold.
    new_owned = {port: owned[port] for port in mine}
    for port, info in candidates.items():
        target = info["target"]
        if port not in mine:
            if not system.serve_publish(port, target):
                continue
            mine.add(port)
            new_owned[port] = {"target": target, "published_at": dev.now()}
        else:
            # Preserve the original publish timestamp across ticks and
            # daemon restarts alike -- only overwrite `target` in case a
            # backend's bind address changed while it kept the same port.
            # Without this, "started_at" would reset to "now" every 5s.
            new_owned[port] = {"target": target, "published_at": new_owned[port]["published_at"]}

    taken = set()
    sessions = []
    for port in sorted(mine):
        if port not in candidates:
            continue
        info = candidates[port]
        project = derive_name(info["cwd"], port, set())
        name = derive_name(info["cwd"], port, taken)
        taken.add(name)
        session = {
            "name": name, "project": project, "url": dev.url_for(port), "port": port,
            "started_at": new_owned[port]["published_at"], "runtime": info["label"],
        }
        branch = system.branch(info["cwd"])
        if branch:
            session["branch"] = branch
        if info["instance"]:
            session["instance"] = info["instance"]
        sessions.append(session)
    return new_owned, sorted(sessions, key=lambda s: s["name"])


def write_catalog(sessions):
    payload = {"schema_version": 1, "generated_at": dev.now(), "sessions": sessions}
    dev.atomic_json(CATALOG_PATH, payload, 0o600)

def remove_owned_routes(store, system):
    owned = store.load()
    status = system.serve_status()
    live = background_mappings(status)
    foreground = foreground_ports(status)
    remaining = {}
    for port, record in owned.items():
        if live.get(port) != record["target"] or port in foreground:
            continue
        if not system.serve_unpublish(port):
            remaining[port] = record
    store.save(remaining)
    write_catalog([])
    return not remaining


def main():
    system = System()
    store = OwnedStore()
    if sys.argv[1:] == ["--cleanup"]:
        return 0 if remove_owned_routes(store, system) else 1
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    owned = store.load()
    while running:
        try:
            owned, sessions = tick(system, owned)
            store.save(owned)
            write_catalog(sessions)
        except Exception as e:  # noqa: BLE001 - a single bad tick must not kill the daemon
            print(f"windy-dev-scan: tick failed: {e}", file=sys.stderr)
        for _ in range(POLL_INTERVAL * 10):
            if not running:
                break
            time.sleep(0.1)
    try:
        return 0 if remove_owned_routes(store, system) else 1
    except (OSError, ValueError, dev.DevError) as error:
        print(f"windydev-scan: cleanup failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
