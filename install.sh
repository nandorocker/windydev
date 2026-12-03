#!/bin/sh
set -eu
src=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
app="$HOME/.local/share/windydev"
bin="$HOME/.local/bin"
config="$HOME/.config/windydev"
units="$HOME/.config/systemd/user"

for command in python3 systemctl tailscale ss git; do
    command -v "$command" >/dev/null || { printf 'Missing dependency: %s\n' "$command" >&2; exit 1; }
done
install -d "$app/dashboard" "$bin" "$config" "$units"
if [ ! -e "$config/config.json" ]; then
    CONFIG_PATH="$config/config.json" python3 - <<'PY'
import json
import os
import re
import subprocess
from pathlib import Path

status = json.loads(subprocess.check_output(["tailscale", "status", "--json"], text=True))
hostname = (status.get("Self") or {}).get("DNSName", "").rstrip(".")
if status.get("BackendState") != "Running" or not re.fullmatch(r"[a-zA-Z0-9.-]+\.ts\.net", hostname):
    raise SystemExit("Connect to your tailnet and enable MagicDNS before installing.")
path = Path(os.environ["CONFIG_PATH"])
path.write_text(json.dumps({"hostname": hostname}, indent=2) + "\n")
path.chmod(0o600)
PY
fi

if [ "$src" != "$app" ]; then
    install -m 755 "$src/dev.py" "$src/scan.py" "$src/dashboard.py" "$app/"
    install -m 644 "$src"/dashboard/* "$app/dashboard/"
fi
install -m 644 "$src"/systemd/windydev* "$units/"
ln -sfn "$app/dev.py" "$bin/windy-dev"
systemctl --user daemon-reload
printf '%s\n' 'Installed Windy Dev. See the quick start to enable scanning and share the Development view.'
