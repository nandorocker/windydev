# Windy Dev

Find the dev previews running on your remote Linux machine. Start your app with
its usual command. Windy Dev discovers supported loopback dev servers, gives
them private Tailscale HTTPS links, and lists their projects and Git branches
in one Development view.

[Project website](https://windydev.nan.do/) · [MIT license](LICENSE)

## Quick start

Use a trusted Linux development account with Python 3.9+, Git, `ss` (iproute2),
user systemd, and a connected Tailscale client. Enable MagicDNS and HTTPS in
your tailnet. Windy Dev can make matching apps reachable by any device permitted
by your tailnet policy, so install it on a machine whose dev apps you intend to
share with those devices.

```sh
git clone https://github.com/nandorocker/windydev.git
cd windydev
./install.sh
```

The installer copies files into your home directory and reads the machine's
Tailscale DNS name. To let your unprivileged user manage Serve, a machine
administrator can run `sudo tailscale set --operator="$USER"` from that
user's shell. Use the existing operator arrangement if it already grants access.

```sh
systemctl --user enable --now windydev-scan.service windydev-dashboard.service
```

The Development view listens on `127.0.0.1:8744`. To reach it remotely, choose
a free HTTPS port in `tailscale serve status`. For example, if 8443 is free:

```sh
tailscale serve --bg --https=8443 http://127.0.0.1:8744
```

Open the returned HTTPS URL on a device connected to your tailnet. Keep the
dashboard inside the tailnet, since project and branch names are visible there.
If you want the user services to keep running after logging out, enable linger
for this user with `loginctl enable-linger "$USER"` (administrator authorization
may be required).

### Start a preview

In a project that uses Vite:

```sh
pnpm dev --host 127.0.0.1
```

The command assumes your project's dev script forwards arguments to Vite.
You can also configure the framework to bind to loopback in the project.
The scanner checks roughly every five seconds. It considers listeners owned by
your Linux user whose command lines match supported dev servers, including
Vite, Astro and Next.js, and known npm, pnpm, Bun or Yarn dev invocations.
The dashboard refreshes its list independently. Previews use the backend's port
on your machine's Tailscale hostname.

If Vite rejects the external hostname, set
`__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS` to your exact Tailscale hostname in
the environment that launches the dev process, or use Vite's exact
`server.allowedHosts` entry. Restart the dev process to apply the change.
Other frameworks can have their own hostname or origin checks.

### Optional supervised previews

Use `~/.local/bin/windy-dev` (or add `~/.local/bin` to your PATH) when a preview
needs its own timeout or resource limits.

```sh
windy-dev run my-app --ttl 2h -- pnpm dev --host '{host}' --port '{port}' --strictPort
windy-dev auto my-app -- pnpm dev
windy-dev list
windy-dev logs my-app -f
windy-dev stop my-app
```

The first example passes Vite flags explicitly. The automatic runner discovers
one HTTP server owned by the command's process tree on literal `127.0.0.1`.
Supervised sessions use ports 4100–4199, allow two simultaneous sessions, and
default to an eight-hour timeout. Stopping a session stops its owned process.
Enable `windydev-gc.timer` to periodically reconcile stale supervised state.

### Configuration and removal

Files live in `~/.local/share/windydev/` and user systemd configuration.
The hostname is in `~/.config/windydev/config.json`. The two catalogs and
private runtime state live in `~/.local/state/windydev/`.

Stop any supervised previews with `windy-dev stop <name>`, then disable the
services:

```sh
systemctl --user disable --now windydev-scan.service windydev-dashboard.service
systemctl --user disable --now windydev-gc.timer
```

The scanner removes its own routes on shutdown. If cleanup failed, retry with
`python3 ~/.local/share/windydev/scan.py --cleanup`. If you added a dashboard
route, confirm the exact mapping in `tailscale serve status` and remove that
route using `tailscale serve --https=8443 off` (substitute the port you chose).
Then remove the installed files and run `systemctl --user daemon-reload`.

### Development

```sh
python3 -m unittest discover -s tests
```
