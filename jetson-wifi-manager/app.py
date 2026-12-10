"""Petbotics Wi-Fi setup portal.

Serves the setup page and API. Network logic lives in netmgr.py.
Run as root (systemd) so it can manage NetworkManager and bind port 80.
"""
import hmac
import logging
import time

from flask import Flask, Response, jsonify, redirect, render_template, request

import netmgr

cfg = netmgr.load_config()
manager = netmgr.Manager(cfg)
app = Flask(__name__)

AP_PREFIX = cfg["ap_address"].rsplit(".", 1)[0] + "."


def _on_setup_network():
    """True for a client that joined the robot's own setup network."""
    remote = request.remote_addr or ""
    return manager.mode == "ap" and remote.startswith(AP_PREFIX)


def _credentials_ok():
    auth = request.authorization
    if not auth:
        return False
    user_ok = hmac.compare_digest(
        (auth.username or "").encode("utf-8"), cfg["admin_user"].encode("utf-8")
    )
    pass_ok = hmac.compare_digest(
        (auth.password or "").encode("utf-8"), cfg["admin_password"].encode("utf-8")
    )
    return user_ok and pass_ok


@app.before_request
def guard():
    # Joining the setup network needs the WPA2 password, so that is the login.
    if _on_setup_network():
        host = (request.host or "").split(":")[0]
        if host != cfg["ap_address"]:
            # Captive-portal probes (Android, iOS, Windows) land here.
            return redirect("http://%s/" % cfg["ap_address"], code=302)
        return None

    if request.remote_addr in ("127.0.0.1", "::1"):
        return None

    # Anyone reaching the page over the LAN, hotspot or Tailscale must log in.
    if not _credentials_ok():
        time.sleep(1)  # slow down password guessing
        return Response(
            "Authentication required", 401,
            {"WWW-Authenticate": 'Basic realm="Petbotics Wi-Fi"'},
        )
    return None


@app.after_request
def no_store(response):
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/status")
def api_status():
    return jsonify(manager.status())


@app.route("/api/networks")
def api_networks():
    return jsonify(manager.networks())


def _body():
    """JSON body only: a cross-site form post can't send application/json."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@app.route("/api/connect", methods=["POST"])
def api_connect():
    data = _body()
    code, payload = manager.request_connect(
        data.get("ssid"), data.get("password", ""),
        hidden=data.get("hidden") is True, prefer=data.get("prefer") is True,
    )
    return jsonify(payload), code


@app.route("/api/saved", methods=["GET"])
def api_saved():
    return jsonify(manager.list_saved())


@app.route("/api/saved", methods=["POST"])
def api_save():
    data = _body()
    code, payload = manager.save_network(
        data.get("ssid"), data.get("password", ""),
        hidden=data.get("hidden") is True, prefer=data.get("prefer") is True,
    )
    return jsonify(payload), code


@app.route("/api/saved/<uuid_>", methods=["DELETE"])
def api_forget(uuid_):
    code, payload = manager.delete_saved(uuid_)
    return jsonify(payload), code


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    log = logging.getLogger("pb-wifi")
    log.info(
        "setup network: %s | admin login: %s (see %s)",
        cfg["ap_ssid"], cfg["admin_user"], netmgr.CONFIG_PATH,
    )
    manager.start()

    pin = cfg.get("reset_button_pin")
    if pin:
        import button
        button.start(manager, int(pin), float(cfg.get("reset_hold_seconds", 5)))

    try:
        from waitress import serve
    except ImportError:
        log.warning("waitress not installed; using the Flask development server")
        app.run(host="0.0.0.0", port=int(cfg["port"]), threaded=True)
        return
    serve(app, host="0.0.0.0", port=int(cfg["port"]), threads=6)


if __name__ == "__main__":
    main()
