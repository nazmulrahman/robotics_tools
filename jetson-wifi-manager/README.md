# Petbotics Wi-Fi setup portal

Camera-style Wi-Fi setup for a headless Jetson.

## Install
    sudo ./install.sh
It prints the setup-network name, setup password and page login. Put them on the robot's label.
They live in `/etc/petbotics-wifi/config.json` (root only). Logs: `journalctl -u petbotics-wifi -f`.

## How it behaves
- Boot: joins a saved network (45 s). Nothing saved, or nothing in range: starts the setup network.
- Setup network: WPA2, 2.4 GHz. Join it and the setup page opens (captive portal), or go to http://10.42.0.1/.
- Nobody on the setup network for ~45 s: it pauses for ~20 s and tries saved networks (so a phone hotspot you
  saved and then switched on gets joined). A phone on the setup network stops this.
- Online but connection lost for 90 s: setup mode starts again.
- Over LAN / hotspot / Tailscale the page asks for the page login. On the setup network it does not.

## Saving your phone hotspot
Open the page, "Add a network", enter the hotspot name and password, "Save for later".
Leave the setup network, switch the hotspot on. Tick "Prefer" to win over other saved networks.

## Reset button (optional)
Set `"reset_button_pin"` (BOARD numbering) in config.json and restart the service.
Button between the pin and GND, with an external pull-up to 3.3 V. Hold 5 s: forgets all saved networks
and restarts setup mode.

## Notes
- Port 80 by default (`"port"` in config.json). Change it if something else uses 80.
- The captive-portal DNS rule applies to every NetworkManager "shared" connection on the Jetson.
- Not supported: WPA-Enterprise (802.1X).
- The password is passed to `nmcli` as an argument, so other local users could see it in `ps` for a moment.
