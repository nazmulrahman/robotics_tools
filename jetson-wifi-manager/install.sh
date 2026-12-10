#!/usr/bin/env bash
# Installs the Petbotics Wi-Fi setup portal on the Jetson. Run: sudo ./install.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run with sudo: sudo ./install.sh" >&2
    exit 1
fi

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/petbotics-wifi

apt-get update
apt-get install -y python3-venv iw network-manager dnsmasq-base

install -d "$DEST"
cp -r "$SRC/app.py" "$SRC/netmgr.py" "$SRC/button.py" "$SRC/templates" "$DEST/"

python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install flask waitress

cp "$SRC/petbotics-wifi.service" /etc/systemd/system/petbotics-wifi.service
systemctl daemon-reload
systemctl enable petbotics-wifi
systemctl restart petbotics-wifi

# The first start writes the config with random passwords.
for _ in 1 2 3 4 5 6 7 8 9 10; do
    [ -f /etc/petbotics-wifi/config.json ] && break
    sleep 1
done

echo
echo "Installed. Put these on the robot's label:"
python3 - <<'PY'
import json
c = json.load(open("/etc/petbotics-wifi/config.json"))
print("  Setup network : %s" % c["ap_ssid"])
print("  Setup password: %s" % c["ap_password"])
print("  Page login    : %s / %s  (used over LAN, hotspot or Tailscale)" % (c["admin_user"], c["admin_password"]))
print("  Page address  : http://%s/ on the setup network, http://<robot-ip>/ otherwise" % c["ap_address"])
PY
echo
echo "Logs: journalctl -u petbotics-wifi -f"
