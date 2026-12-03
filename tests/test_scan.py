import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).parents[1]

_dev_spec = importlib.util.spec_from_file_location("dev", REPO / "dev.py")
dev = importlib.util.module_from_spec(_dev_spec)
sys.modules["dev"] = dev  # scan.py's `import dev` must resolve to this instance
_dev_spec.loader.exec_module(dev)

_scan_spec = importlib.util.spec_from_file_location("scan", REPO / "scan.py")
scan = importlib.util.module_from_spec(_scan_spec)
_scan_spec.loader.exec_module(scan)


class Fake:
    """Injectable System double; no live ss/tailscale/systemd calls."""

    def __init__(self):
        self.listen = {}          # {port: {"host": ..., "pids": {...}}}
        self.cmdlines = {}        # {pid: argv}
        self.cwds = {}            # {pid: Path}
        self.branches = {}        # {cwd: branch}
        self.instances = {}       # {pid: process instance}
        self.ready_ports = set()  # ports that answer HTTP
        self.status = {}          # canned `tailscale serve status --json`
        self.published = {}       # {port: target} recorded by serve_publish
        self.unpublished = []     # ports passed to serve_unpublish
        self.publish_ok = True

    def loopback_listeners(self):
        return self.listen

    def cmdline(self, pid):
        return self.cmdlines.get(pid)

    def cwd(self, pid):
        return self.cwds.get(pid)

    def branch(self, cwd):
        return self.branches.get(cwd)

    def identity(self, pid):
        return self.instances.get(pid)

    def http_ready(self, url):
        # url encodes the port at the end, e.g. ".../4100/"
        port = int(url.rstrip("/").rsplit(":", 1)[-1])
        return port in self.ready_ports

    def serve_status(self):
        return self.status

    def serve_publish(self, port, target):
        if not self.publish_ok:
            return False
        self.published[port] = target
        return True

    def serve_unpublish(self, port):
        self.unpublished.append(port)
        return True


class ListenerTests(unittest.TestCase):
    def test_does_not_publish_loopback_sharing_a_port_with_a_wildcard(self):
        system = scan.System()
        lines = [
            'LISTEN 0 128 127.0.0.1:4100 *:* users:(("node",pid=123,fd=20))',
            'LISTEN 0 128 [::]:4100 [::]:*',
        ]
        system.command = lambda argv: SimpleNamespace(
            returncode=0, stdout="\n".join(lines) if argv[0] == "ss" else "100.64.0.1\n")
        self.assertEqual(system.loopback_listeners(), {})

    def test_scoped_endpoints_preserve_loopback_filter(self):
        system = scan.System()
        endpoints = [
            "127.0.0.1%lo:4100",
            "[::1]%lo:4101",
            "100.64.0.1%tailscale0:4102",
            "[fd7a::1]%tailscale0:4103",
            "192.168.1.1%eth0:4104",
            "0.0.0.0:4105",
            "[::]:4106",
        ]
        output = "\n".join(f'tcp LISTEN 0 128 {address} *:* users:(("node",pid=123,fd=20))'
                           for address in endpoints)
        system.command = lambda *args: SimpleNamespace(stdout=output)
        self.assertEqual(system.loopback_listeners(), {
            4100: {"host": "127.0.0.1", "pids": {123}},
            4101: {"host": "::1", "pids": {123}},
        })


class ClassifierTests(unittest.TestCase):
    def test_specific_tool_matches_regardless_of_position(self):
        self.assertEqual(scan.dev_server_label(["node", "./node_modules/.bin/../vite/bin/vite.js", "--host", "127.0.0.1"]), "vite")
        self.assertEqual(scan.dev_server_label(["node", "/repo/node_modules/.bin/next", "dev"]), "next")

    def test_wrapper_requires_dev_shaped_subcommand(self):
        self.assertEqual(scan.dev_server_label(["pnpm", "dev"]), "pnpm")
        self.assertEqual(scan.dev_server_label(["npm", "run", "dev"]), "npm")
        self.assertEqual(scan.dev_server_label(["bun", "dev"]), "bun")
        self.assertIsNone(scan.dev_server_label(["npm", "run", "build"]))
        self.assertIsNone(scan.dev_server_label(["npm", "test"]))

    def test_bare_interpreter_never_matches(self):
        self.assertIsNone(scan.dev_server_label(["node", "server.js"]))
        self.assertIsNone(scan.dev_server_label(["python3", "script.py"]))
        self.assertIsNone(scan.dev_server_label(["python3"]))

    def test_django_and_webpack_get_short_labels(self):
        self.assertEqual(scan.dev_server_label(["python3", "manage.py", "runserver"]), "django")
        self.assertEqual(scan.dev_server_label(["node", "webpack-dev-server"]), "webpack")

    def test_php_builtin_server_flag(self):
        self.assertEqual(scan.dev_server_label(["php", "-S", "127.0.0.1:8000"]), "php")
        self.assertIsNone(scan.dev_server_label(["php", "artisan", "migrate"]))

    def test_known_false_positives_stay_excluded(self):
        # Real listeners observed on this host that must never qualify.
        self.assertIsNone(scan.dev_server_label(["opencode", "serve", "--hostname=127.0.0.1", "--port=36039"]))
        self.assertIsNone(scan.dev_server_label(["cloudflared", "tunnel", "run"]))

    def test_non_list_argv_is_safe(self):
        self.assertIsNone(scan.dev_server_label(None))
        self.assertIsNone(scan.dev_server_label([]))
        self.assertIsNone(scan.dev_server_label("vite"))


class NameDerivationTests(unittest.TestCase):
    def test_worktree_hash_suffix_uses_parent(self):
        cwd = Path("/home/developer/.local/share/t3code/worktrees/example-web/t3code-12345678")
        self.assertEqual(scan.derive_name(cwd, 4100, set()), "example-web")

    def test_plain_directory_name(self):
        self.assertEqual(scan.derive_name(Path("/home/developer/my-vite-app"), 5173, set()), "my-vite-app")

    def test_empty_or_invalid_leaf_falls_back_to_session_port(self):
        self.assertEqual(scan.derive_name(None, 4100, set()), "session-4100")
        self.assertEqual(scan.derive_name(Path("/"), 4100, set()), "session-4100")
        self.assertEqual(scan.derive_name(Path("/home/developer/123"), 4100, set()), "session-4100")

    def test_collision_gets_port_suffix(self):
        self.assertEqual(scan.derive_name(Path("/home/developer/app"), 4100, {"app"}), "app-4100")

    def test_branch_from_git_directory(self):
        with tempfile.TemporaryDirectory() as root:
            cwd = Path(root)
            system = scan.System()
            self.assertEqual(system.command(["git", "init", "-q", str(cwd)]).returncode, 0)
            self.assertEqual(system.command(["git", "-C", str(cwd), "symbolic-ref", "HEAD", "refs/heads/feat/shrink-hero"]).returncode, 0)
            self.assertEqual(system.branch(cwd), "feat/shrink-hero")
            self.assertIsNone(system.branch(cwd.parent))


class ServeJsonParsingTests(unittest.TestCase):
    def test_background_mappings_are_top_level_no_wrapper(self):
        # Verified against live Tailscale 1.102.2: --bg mappings are NOT
        # nested under a "Background" key, unlike Foreground sessions.
        status = {"TCP": {"18391": {"HTTPS": True}},
                   "Web": {"workstation.example.ts.net:18391": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:18391"}}}}}
        self.assertEqual(scan.background_mappings(status), {18391: "http://127.0.0.1:18391"})

    def test_foreground_ports_are_nested_and_excluded_from_background(self):
        status = {"Foreground": {"d1a9c1fd5bd957df": {
            "TCP": {"4100": {"HTTPS": True}},
            "Web": {"workstation.example.ts.net:4100": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:4100"}}}}}}}
        self.assertEqual(scan.foreground_ports(status), {4100})
        self.assertEqual(scan.background_mappings(status), {})

    def test_empty_status(self):
        self.assertEqual(scan.background_mappings({}), {})
        self.assertEqual(scan.foreground_ports({}), set())

    def test_ipv6_loopback_candidate_targets_localhost_not_a_literal_address(self):
        # Tailscale 1.102.2's own --bg proxy dialer accepts and stores a
        # literal ::1/[::1] target but then fails every request with "500
        # unknown proxy destination" (verified against the live host, not
        # assumed). "localhost" resolves to the same loopback address and
        # proxies correctly, so it's what a ::1-bound candidate must use.
        fake = Fake()
        fake.listen = {18396: {"host": "::1", "pids": {1}}}
        fake.cmdlines = {1: ["pnpm", "dev"]}
        fake.cwds = {1: Path("/tmp/scratch-vite")}
        fake.ready_ports = {18396}
        owned, sessions = scan.tick(fake, {})
        self.assertEqual(fake.published[18396], "http://localhost:18396")


class TickReconciliationTests(unittest.TestCase):
    def test_tcp_only_and_non_root_serve_mappings_are_left_alone(self):
        fake = Fake()
        fake.listen = {port: {"host": "127.0.0.1", "pids": {1}} for port in (4100, 4101)}
        fake.cmdlines = {1: ["node", "vite/bin/vite.js"]}
        fake.ready_ports = {4100, 4101}
        fake.status = {"TCP": {"4100": {"TCPForward": "127.0.0.1:3306"}},
                       "Web": {"workstation.example.ts.net:4101": {"Handlers": {
                           "/api": {"Proxy": "http://127.0.0.1:8000"}}}}}
        self.assertEqual(scan.tick(fake, {}), ({}, []))
        self.assertFalse(fake.published)

    def test_replaced_mapping_is_never_unpublished(self):
        fake = Fake()
        fake.status = {"Web": {"workstation.example.ts.net:4100": {"Handlers": {
            "/": {"Proxy": "http://127.0.0.1:8082"}}}}}
        owned = {4100: {"target": "http://127.0.0.1:4100", "published_at": dev.now()}}
        self.assertEqual(scan.tick(fake, owned), ({}, []))
        self.assertFalse(fake.unpublished)

    def test_publishes_a_new_valid_candidate(self):
        fake = Fake()
        fake.listen = {4100: {"host": "127.0.0.1", "pids": {620162}}}
        fake.cmdlines = {620162: ["node", "vite/bin/vite.js", "--host", "127.0.0.1", "--port", "4100"]}
        fake.cwds = {620162: Path("/home/developer/app")}
        fake.ready_ports = {4100}
        owned, sessions = scan.tick(fake, {})
        self.assertIn(4100, owned)
        self.assertEqual(fake.published[4100], "http://127.0.0.1:4100")
        self.assertEqual(sessions, [{"name": "app", "project": "app", "url": dev.url_for(4100), "port": 4100,
                                       "started_at": owned[4100]["published_at"], "runtime": "vite"}])

    def test_reserved_port_is_never_published(self):
        fake = Fake()
        fake.listen = {8080: {"host": "127.0.0.1", "pids": {1972}}}
        fake.cmdlines = {1972: ["node", "vite/bin/vite.js"]}
        fake.cwds = {1972: Path("/home/developer/app")}
        fake.ready_ports = {8080}
        owned, sessions = scan.tick(fake, {})
        self.assertEqual(owned, {})
        self.assertEqual(sessions, [])
        self.assertNotIn(8080, fake.published)

    def test_port_already_foreground_is_skipped(self):
        fake = Fake()
        fake.listen = {4100: {"host": "127.0.0.1", "pids": {620162}}}
        fake.cmdlines = {620162: ["node", "vite/bin/vite.js"]}
        fake.cwds = {620162: Path("/home/developer/app")}
        fake.ready_ports = {4100}
        fake.status = {"Foreground": {"x": {"Web": {"workstation.example.ts.net:4100": {}}}}}
        owned, sessions = scan.tick(fake, {})
        self.assertEqual(owned, {})
        self.assertNotIn(4100, fake.published)

    def test_non_dev_server_listener_is_ignored(self):
        fake = Fake()
        fake.listen = {36039: {"host": "127.0.0.1", "pids": {620830}}}
        fake.cmdlines = {620830: ["opencode", "serve", "--hostname=127.0.0.1", "--port=36039"]}
        fake.ready_ports = {36039}
        owned, sessions = scan.tick(fake, {})
        self.assertEqual(owned, {})
        self.assertEqual(sessions, [])

    def test_dead_listener_gets_unpublished_and_dropped(self):
        fake = Fake()
        fake.listen = {}  # the backend is gone this tick
        fake.status = {"Web": {"workstation.example.ts.net:4100": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:4100"}}}}}
        owned = {4100: {"target": "http://127.0.0.1:4100", "published_at": dev.now()}}
        new_owned, sessions = scan.tick(fake, owned)
        self.assertEqual(new_owned, {})
        self.assertEqual(sessions, [])
        self.assertIn(4100, fake.unpublished)

    def test_restart_recovers_ownership_of_a_still_live_mapping(self):
        # Simulates a daemon restart: `owned` is loaded from disk from a
        # previous run, and the backend + Serve mapping are both still live.
        fake = Fake()
        fake.listen = {4100: {"host": "127.0.0.1", "pids": {620162}}}
        fake.cmdlines = {620162: ["node", "vite/bin/vite.js"]}
        fake.cwds = {620162: Path("/home/developer/app")}
        fake.ready_ports = {4100}
        fake.status = {"Web": {"workstation.example.ts.net:4100": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:4100"}}}}}
        owned = {4100: {"target": "http://127.0.0.1:4100", "published_at": "2026-09-26T00:00:00Z"}}
        new_owned, sessions = scan.tick(fake, owned)
        self.assertIn(4100, new_owned)
        self.assertNotIn(4100, fake.unpublished)
        self.assertNotIn(4100, fake.published)  # not re-published; already live
        self.assertEqual(sessions[0]["name"], "app")
        # The original publish timestamp must survive the restart, not reset
        # to "now" -- otherwise every session would show "started just now"
        # forever regardless of actual uptime.
        self.assertEqual(new_owned[4100]["published_at"], "2026-09-26T00:00:00Z")
        self.assertEqual(sessions[0]["started_at"], "2026-09-26T00:00:00Z")

    def test_foreign_background_mapping_is_never_touched(self):
        # A --bg mapping present in Serve but never recorded in our owned
        # state (a human ran `tailscale serve` by hand) must survive a tick
        # untouched, even though its port has no matching loopback listener.
        fake = Fake()
        fake.listen = {}
        fake.status = {"Web": {"workstation.example.ts.net:9000": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9000"}}}}}
        new_owned, sessions = scan.tick(fake, {})
        self.assertEqual(new_owned, {})
        self.assertEqual(fake.unpublished, [])

    def test_name_collision_across_two_sessions_suffixes_port(self):
        fake = Fake()
        fake.listen = {4100: {"host": "127.0.0.1", "pids": {1}}, 4101: {"host": "127.0.0.1", "pids": {2}}}
        fake.cmdlines = {1: ["pnpm", "dev"], 2: ["pnpm", "dev"]}
        fake.cwds = {1: Path("/home/developer/app"), 2: Path("/home/developer/app")}
        fake.ready_ports = {4100, 4101}
        owned, sessions = scan.tick(fake, {})
        names = sorted(s["name"] for s in sessions)
        self.assertEqual(names, ["app", "app-4101"])
        self.assertEqual({s["project"] for s in sessions}, {"app"})

    def test_branch_is_separate_from_stable_session_name(self):
        fake = Fake()
        cwd = Path("/home/developer/.local/share/t3code/worktrees/app/t3code-12345678")
        fake.listen = {5173: {"host": "127.0.0.1", "pids": {1}}}
        fake.cmdlines = {1: ["pnpm", "dev"]}
        fake.cwds = {1: cwd}
        fake.branches = {cwd: "t3code/feat/shrink-hero-section"}
        fake.instances = {1: "1:1234"}
        fake.ready_ports = {5173}
        _, sessions = scan.tick(fake, {})
        self.assertEqual(sessions[0]["name"], "app")
        self.assertEqual(sessions[0]["project"], "app")
        self.assertEqual(sessions[0]["branch"], "t3code/feat/shrink-hero-section")
        self.assertEqual(sessions[0]["instance"], "1:1234")
        fake.branches = {}
        _, sessions = scan.tick(fake, {})
        self.assertNotIn("branch", sessions[0])


if __name__ == "__main__":
    unittest.main()
