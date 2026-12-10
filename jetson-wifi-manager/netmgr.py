"""NetworkManager helpers and the setup-mode supervisor for the Petbotics Jetson.

Runs as root under systemd, so no sudoers rules are needed.

Behaviour
- Boot: give NetworkManager BOOT_GRACE seconds to join a saved network.
  If nothing joins (or nothing is saved), start the setup network (AP).
- Setup mode: the Jetson hosts a WPA2 access point and the portal on port 80.
  When nobody is on it for AP_IDLE_RETRY seconds, it pauses the AP for
  RETRY_WINDOW seconds and tries the saved networks (e.g. a phone hotspot
  that was just switched on).
- Online: if the connection is lost for OFFLINE_GRACE seconds, setup mode starts.
"""
import json
import logging
import os
import queue
import re
import secrets
import socket
import subprocess
import threading
import time

log = logging.getLogger("pb-wifi")

CONFIG_DIR = os.environ.get("PB_CONFIG_DIR", "/etc/petbotics-wifi")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
DNSMASQ_DIR = os.environ.get(
    "PB_DNSMASQ_DIR", "/etc/NetworkManager/dnsmasq-shared.d"
)

AP_PROFILE = "pb-setup-ap"
PROFILE_PREFIX = "pb-"

BOOT_GRACE = 45        # s: let NetworkManager auto-join a saved network at boot
OFFLINE_GRACE = 90     # s: offline this long -> start setup mode
AP_IDLE_RETRY = 45     # s: nobody on the setup network -> try saved networks
RETRY_WINDOW = 20      # s: how long the AP is paused while trying them
CONNECT_TIMEOUT = 45   # s: one connection attempt
TICK = 3               # s: supervisor loop period

OPEN_SECURITY = ("", "--", "open network")
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def _random(length):
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _device_suffix():
    for path in ("/etc/machine-id",):
        try:
            with open(path) as handle:
                return handle.read().strip()[-4:].upper()
        except OSError:
            pass
    return socket.gethostname()[-4:].upper()


def load_config():
    """Load /etc/petbotics-wifi/config.json, creating it with random secrets."""
    try:
        with open(CONFIG_PATH) as handle:
            cfg = json.load(handle)
        if not isinstance(cfg, dict):
            cfg = {}
    except (OSError, ValueError):
        cfg = {}

    defaults = {
        "iface": "wlP1p1s0",
        "ap_ssid": "Petbotics-" + _device_suffix(),
        "ap_password": _random(10),
        "ap_address": "10.42.0.1",
        "admin_user": "petbotics",
        "admin_password": _random(12),
        "ssh_user": "petbotics",
        "port": 70,
        "reset_button_pin": None,
        "reset_hold_seconds": 5,
    }
    changed = False
    for key, value in defaults.items():
        if key not in cfg:
            cfg[key] = value
            changed = True

    password = cfg.get("ap_password")
    if not isinstance(password, str) or not 8 <= len(password) <= 63:
        cfg["ap_password"] = _random(10)
        changed = True

    if changed:
        try:
            os.makedirs(CONFIG_DIR, exist_ok=True)
            fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(cfg, handle, indent=2)
            log.info("wrote %s", CONFIG_PATH)
        except OSError as error:
            log.warning("could not write %s: %s", CONFIG_PATH, error)
    return cfg


# --------------------------------------------------------------------------
# Command helpers
# --------------------------------------------------------------------------

def run(args, timeout=15):
    """Run a command without a shell. Returns (returncode, stdout, stderr)."""
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, check=False
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as error:
        return 127, "", str(error)


def nmcli(*args, **kwargs):
    return run(["nmcli"] + list(args), timeout=kwargs.get("timeout", 15))


def split_terse(line):
    """Split colon-separated nmcli output while respecting backslash escapes."""
    fields, current, escaped = [], [], False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(char)
    if escaped:
        current.append("\\")
    fields.append("".join(current))
    return fields


def unescape(value):
    return re.sub(r"\\(.)", r"\1", value or "")


def _to_int(text):
    match = re.search(r"\d+", text or "")
    return int(match.group()) if match else 0


# --------------------------------------------------------------------------
# Wi-Fi device queries
# --------------------------------------------------------------------------

def detect_iface(preferred):
    """Use the configured interface if it exists, else the first Wi-Fi device."""
    _, out, _ = nmcli("-t", "-f", "DEVICE,TYPE", "device", "status")
    wifis = []
    for line in out.splitlines():
        fields = split_terse(line)
        if len(fields) >= 2 and fields[1] == "wifi":
            wifis.append(fields[0])
    if not wifis or preferred in wifis:
        return preferred
    return wifis[0]


def device_state(iface):
    """Return (state, connection_name) for a device."""
    _, out, _ = nmcli("-t", "-f", "DEVICE,STATE,CONNECTION", "device", "status")
    for line in out.splitlines():
        fields = split_terse(line)
        if len(fields) >= 3 and fields[0] == iface:
            name = fields[2] if fields[2] and fields[2] != "--" else None
            return fields[1], name
    return "unavailable", None


def active_ssid(iface):
    _, uuid_, _ = nmcli("-g", "GENERAL.CON-UUID", "device", "show", iface)
    uuid_ = uuid_.strip()
    if not UUID_RE.match(uuid_):
        return None
    _, ssid, _ = nmcli("-g", "802-11-wireless.ssid", "connection", "show", "uuid", uuid_)
    return unescape(ssid) or None


def get_ip(iface):
    _, out, _ = run(["ip", "-4", "-o", "addr", "show", "dev", iface])
    match = re.search(r"\binet\s+(\d+(?:\.\d+){3})/", out)
    return match.group(1) if match else None


def get_tailscale_ip():
    _, out, _ = run(["tailscale", "ip", "-4"], timeout=5)
    return out.splitlines()[0].strip() if out else None


def scan_networks(iface, rescan=True):
    if rescan:
        nmcli("device", "wifi", "rescan", "ifname", iface)
        time.sleep(3)
    _, out, _ = nmcli(
        "-t", "-e", "yes", "-f", "IN-USE,SSID,SIGNAL,FREQ,SECURITY",
        "device", "wifi", "list", "ifname", iface, "--rescan", "no",
    )
    best = {}
    for line in out.splitlines():
        fields = split_terse(line)
        if len(fields) < 5:
            continue
        in_use, ssid, signal, freq, security = fields[:5]
        if not ssid:
            continue
        item = {
            "ssid": ssid,
            "signal": _to_int(signal),
            # nmcli prints "2437 MHz"; the old int() call turned that into 0.
            "frequency": _to_int(freq),
            "security": "" if security == "--" else security,
            "connected": in_use == "*",
        }
        old = best.get(ssid)
        if old is None or item["signal"] > old["signal"]:
            item["connected"] = item["connected"] or bool(old and old["connected"])
            best[ssid] = item
        elif item["connected"]:
            old["connected"] = True
    return sorted(best.values(), key=lambda n: n["signal"], reverse=True)


# --------------------------------------------------------------------------
# Saved profiles
# --------------------------------------------------------------------------

def list_saved_profiles():
    """Saved infrastructure Wi-Fi profiles (the setup AP and hotspots are skipped)."""
    rc, out, _ = nmcli("-t", "-f", "NAME,UUID,TYPE,ACTIVE", "connection", "show")
    if rc != 0:
        return []
    saved = []
    for line in out.splitlines():
        fields = split_terse(line)
        if len(fields) < 4:
            continue
        name, uuid_, ctype, active = fields[:4]
        if ctype != "802-11-wireless" or name == AP_PROFILE:
            continue
        _, mode, _ = nmcli("-g", "802-11-wireless.mode", "connection", "show", "uuid", uuid_)
        if mode.strip() == "ap":
            continue
        _, ssid, _ = nmcli("-g", "802-11-wireless.ssid", "connection", "show", "uuid", uuid_)
        _, prio, _ = nmcli(
            "-g", "connection.autoconnect-priority", "connection", "show", "uuid", uuid_
        )
        saved.append({
            "uuid": uuid_,
            "ssid": unescape(ssid),
            "priority": _to_int(prio),
            "active": active == "yes",
        })
    return saved


def friendly_error(stderr):
    text = (stderr or "").lower()
    if "secrets were required" in text or "(7)" in text:
        return "The password was rejected. Check it and try again."
    if "could not be found" in text or "no network with ssid" in text or "(53)" in text:
        return "The network wasn't found. Move closer or check the name."
    if "timeout" in text or "timed out" in text:
        return "The connection timed out. Check the signal and try again."
    if "ip configuration" in text or "dhcp" in text:
        return "Joined the network but got no IP address. Check the router."
    return "The connection failed. Check the name, password and signal."


def validate_credentials(ssid, password):
    """Return an error string, or None when the values are acceptable."""
    if not isinstance(ssid, str) or not isinstance(password, str):
        return "Invalid request."
    if not ssid.strip() or len(ssid.encode("utf-8")) > 32 or CTRL_RE.search(ssid):
        return "Enter a network name of 1 to 32 characters."
    if CTRL_RE.search(password):
        return "The password contains invalid characters."
    if password and (len(password) < 8 or len(password.encode("utf-8")) > 63):
        return "Wi-Fi passwords must be 8 to 63 characters."
    return None


# --------------------------------------------------------------------------
# Supervisor
# --------------------------------------------------------------------------

class Manager(object):
    """Owns the Wi-Fi radio: client mode, setup mode and connection jobs."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.iface = cfg["iface"]
        # starting | client | ap | connecting | retrying
        self.mode = "starting"
        self._lock = threading.RLock()
        self._jobs = queue.Queue()
        self._scan = {"networks": [], "time": 0.0}
        self._scan_lock = threading.Lock()
        self._state = {
            "status": "idle", "message": "Ready", "ssid": None,
            "updated": time.time(),
        }
        self._offline_since = time.time()
        self._ap_last_busy = time.time()
        self._sys_cache = (0.0, None, None)

    # ---- lifecycle -------------------------------------------------------

    def start(self):
        threading.Thread(target=self._supervise, name="wifi-supervisor", daemon=True).start()

    def _supervise(self):
        self._wait_for_nm()
        self.iface = detect_iface(self.cfg["iface"])
        self._write_captive_dns()
        log.info("managing %s; setup network is '%s'", self.iface, self.cfg["ap_ssid"])
        self._offline_since = time.time()
        try:
            if not list_saved_profiles():
                log.info("no saved networks; starting setup mode now")
                self._enter_ap()
        except Exception:
            log.exception("startup check failed")
        while True:
            try:
                self._tick()
            except Exception:
                log.exception("supervisor error")
                time.sleep(TICK)

    @staticmethod
    def _wait_for_nm():
        for _ in range(30):
            if nmcli("-t", "general", "status")[0] == 0:
                return
            time.sleep(2)
        log.warning("NetworkManager not answering; continuing anyway")

    def _write_captive_dns(self):
        """Answer every DNS lookup with the portal address so phones pop it up."""
        try:
            os.makedirs(DNSMASQ_DIR, exist_ok=True)
            path = os.path.join(DNSMASQ_DIR, "petbotics-captive.conf")
            with open(path, "w") as handle:
                handle.write("address=/#/%s\n" % self.cfg["ap_address"])
        except OSError as error:
            log.warning("could not write captive DNS config: %s", error)

    def _tick(self):
        try:
            job = self._jobs.get(timeout=TICK)
        except queue.Empty:
            job = None
        if job is not None:
            if job["kind"] == "connect":
                self._do_connect(job)
            elif job["kind"] == "reset":
                self._do_reset()
            return

        now = time.time()
        mode = self.mode
        if mode in ("starting", "client"):
            if self._connected():
                if mode != "client":
                    self._on_connected()
                self._offline_since = None
                return
            if self._offline_since is None:
                self._offline_since = now
            grace = BOOT_GRACE if mode == "starting" else OFFLINE_GRACE
            if now - self._offline_since >= grace:
                log.info("offline for %ds; starting setup mode", int(now - self._offline_since))
                self._enter_ap()
        elif mode == "ap":
            if self._station_count() > 0:
                self._ap_last_busy = now
            elif now - self._ap_last_busy >= AP_IDLE_RETRY:
                self._retry_saved()

    # ---- state helpers ---------------------------------------------------

    def _set_mode(self, mode):
        with self._lock:
            self.mode = mode

    def _set_state(self, status, message, ssid=None):
        with self._lock:
            self._state = {
                "status": status, "message": message, "ssid": ssid,
                "updated": time.time(),
            }

    def _connected(self):
        state, name = device_state(self.iface)
        return state == "connected" and name != AP_PROFILE

    def _on_connected(self):
        self._set_mode("client")
        self._offline_since = None
        if self._state["status"] != "error":
            ssid = active_ssid(self.iface)
            self._set_state("connected", "Connected to %s" % (ssid or "Wi-Fi"), ssid)
        log.info("online")

    def _station_count(self):
        rc, out, _ = run(["iw", "dev", self.iface, "station", "dump"], timeout=5)
        if rc == 0:
            return sum(1 for line in out.splitlines() if line.startswith("Station "))
        # Fallback when iw is missing: count neighbours seen on the AP subnet.
        _, out, _ = run(["ip", "neigh", "show", "dev", self.iface], timeout=5)
        return sum(
            1 for line in out.splitlines()
            if re.search(r"\b(REACHABLE|STALE|DELAY|PROBE)\b", line)
        )

    # ---- setup network ---------------------------------------------------

    def _refresh_scan(self):
        if not self._scan_lock.acquire(False):
            return
        try:
            networks = scan_networks(self.iface, rescan=True)
            if networks or not self._scan["networks"]:
                with self._lock:
                    self._scan = {"networks": networks, "time": time.time()}
        except Exception:
            log.exception("scan failed")
        finally:
            self._scan_lock.release()

    def _start_ap(self):
        cfg = self.cfg
        nmcli("connection", "delete", "id", AP_PROFILE)
        rc, _, err = nmcli(
            "connection", "add", "type", "wifi", "ifname", self.iface,
            "con-name", AP_PROFILE, "autoconnect", "no", "ssid", cfg["ap_ssid"],
            "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
            "802-11-wireless.channel", "6",
            "ipv4.method", "shared", "ipv4.addresses", cfg["ap_address"] + "/24",
            "ipv6.method", "ignore",
            "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn",
            "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp",
            "wifi-sec.psk", cfg["ap_password"],
        )
        if rc != 0:
            log.error("could not create setup network profile: %s", err)
            return False
        rc, _, err = nmcli(
            "-w", "20", "connection", "up", "id", AP_PROFILE, "ifname", self.iface,
            timeout=30,
        )
        if rc != 0:
            log.error("could not start setup network: %s", err)
            nmcli("connection", "delete", "id", AP_PROFILE)
            return False
        return True

    def _stop_ap(self):
        nmcli("connection", "down", "id", AP_PROFILE)
        nmcli("connection", "delete", "id", AP_PROFILE)

    def _enter_ap(self):
        self._refresh_scan()  # the radio can't scan while it hosts the AP
        if self._start_ap():
            self._set_mode("ap")
            self._ap_last_busy = time.time()
            log.info("setup network '%s' is up", self.cfg["ap_ssid"])
            return True
        self._set_mode("client")
        self._offline_since = time.time()  # try again after OFFLINE_GRACE
        return False

    def _retry_saved(self):
        log.info("setup network idle; trying saved networks")
        self._set_mode("retrying")
        self._stop_ap()
        nmcli("device", "wifi", "rescan", "ifname", self.iface)
        deadline = time.time() + RETRY_WINDOW
        last_try = 0.0
        while time.time() < deadline:
            if self._connected():
                self._on_connected()
                return
            if time.time() - last_try >= 6:
                nmcli("-w", "15", "device", "connect", self.iface, timeout=20)
                last_try = time.time()
            time.sleep(2)
        if self._connected():
            self._on_connected()
        else:
            self._enter_ap()

    # ---- jobs (run on the supervisor thread) -----------------------------

    def _add_profile(self, ssid, password, hidden, prefer, security):
        args = [
            "connection", "add", "type", "wifi", "ifname", "*",
            "con-name", PROFILE_PREFIX + ssid, "ssid", ssid,
            "connection.autoconnect", "yes",
            "connection.autoconnect-priority", "10" if prefer else "0",
            "connection.autoconnect-retries", "0",
        ]
        if hidden:
            args += ["802-11-wireless.hidden", "yes"]
        if password:
            sae_only = "SAE" in security and "WPA2" not in security and "WPA1" not in security
            args += [
                "wifi-sec.key-mgmt", "sae" if sae_only else "wpa-psk",
                "wifi-sec.psk", password,
            ]
        rc, out, err = nmcli(*args)
        match = re.search(r"\(([0-9a-fA-F-]{36})\)", out)
        if rc != 0 or not match:
            log.error("could not save network profile: %s", err)
            return None
        return match.group(1)

    def _delete_others(self, ssid, keep):
        for item in list_saved_profiles():
            if item["ssid"] == ssid and item["uuid"] != keep:
                nmcli("connection", "delete", "uuid", item["uuid"])

    def _do_connect(self, job):
        ssid = job["ssid"]
        was_ap = self.mode == "ap"
        self._set_state("connecting", "Connecting to %s…" % ssid, ssid)
        self._set_mode("connecting")
        if was_ap:
            time.sleep(3)  # let the browser receive the reply before the AP drops
            self._stop_ap()

        uuid_ = self._add_profile(
            ssid, job["password"], job["hidden"], job["prefer"], job["security"]
        )
        ok, message = False, "Could not save the network settings."
        if uuid_:
            rc, _, err = nmcli(
                "-w", str(CONNECT_TIMEOUT), "connection", "up", "uuid", uuid_,
                "ifname", self.iface, timeout=CONNECT_TIMEOUT + 10,
            )
            if rc == 0:
                ok = True
                self._delete_others(ssid, keep=uuid_)
            else:
                log.warning("connection to %r failed: %s", ssid, err)
                message = friendly_error(err)
                nmcli("connection", "delete", "uuid", uuid_)  # don't keep a bad profile

        if ok:
            self._set_state("connected", "Connected to %s" % ssid, ssid)
            self._set_mode("client")
            self._offline_since = None
            return

        self._set_state("error", message, ssid)
        if was_ap:
            self._enter_ap()
        else:
            nmcli("-w", "20", "device", "connect", self.iface, timeout=30)
            self._set_mode("client")
            self._offline_since = time.time()

    def _do_reset(self):
        for item in list_saved_profiles():
            nmcli("connection", "delete", "uuid", item["uuid"])
        self._set_state("idle", "Saved networks cleared.", None)
        log.info("saved networks cleared")
        if self.mode != "ap":
            self._stop_ap()
            self._enter_ap()

    # ---- public API (called from web threads) ----------------------------

    def _known_ssids(self):
        with self._lock:
            return {n["ssid"]: n for n in self._scan["networks"]}

    def _resolve_ssid(self, raw):
        """Keep an SSID exactly as scanned; trim stray spaces from typed ones."""
        if not isinstance(raw, str):
            return raw
        return raw if raw in self._known_ssids() else raw.strip()

    def request_connect(self, ssid, password, hidden=False, prefer=False):
        ssid = self._resolve_ssid(ssid)
        error = validate_credentials(ssid, password)
        if error:
            return 400, {"error": error}

        known = self._known_ssids().get(ssid)
        security = known["security"] if known else ""
        if "802.1X" in security:
            return 400, {"error": "Enterprise (802.1X) Wi-Fi isn't supported yet."}
        if known and security.lower() not in OPEN_SECURITY and not password:
            return 400, {"error": "This network needs a password."}

        with self._lock:
            if self.mode in ("connecting", "retrying") or self._state["status"] == "connecting":
                return 409, {"error": "A connection attempt is already running."}
            self._state = {
                "status": "connecting", "message": "Connecting to %s…" % ssid,
                "ssid": ssid, "updated": time.time(),
            }
            mode = self.mode
        self._jobs.put({
            "kind": "connect", "ssid": ssid, "password": password,
            "hidden": bool(hidden), "prefer": bool(prefer), "security": security,
        })
        return 202, {"message": "Connection attempt started for %s" % ssid, "mode": mode}

    def save_network(self, ssid, password, hidden=False, prefer=False):
        ssid = self._resolve_ssid(ssid)
        error = validate_credentials(ssid, password)
        if error:
            return 400, {"error": error}
        known = self._known_ssids().get(ssid)
        security = known["security"] if known else ""
        if "802.1X" in security:
            return 400, {"error": "Enterprise (802.1X) Wi-Fi isn't supported yet."}
        uuid_ = self._add_profile(ssid, password, hidden, prefer, security)
        if not uuid_:
            return 500, {"error": "Could not save the network settings."}
        self._delete_others(ssid, keep=uuid_)
        return 200, {"message": "Saved %s" % ssid, "uuid": uuid_}

    def list_saved(self):
        return list_saved_profiles()

    def delete_saved(self, uuid_):
        if not UUID_RE.match(uuid_ or ""):
            return 400, {"error": "Invalid network."}
        if uuid_ not in {item["uuid"] for item in list_saved_profiles()}:
            return 404, {"error": "That network isn't saved."}
        rc, _, _ = nmcli("connection", "delete", "uuid", uuid_)
        if rc != 0:
            return 500, {"error": "Could not forget this network."}
        return 200, {"message": "Network forgotten."}

    def request_reset(self):
        self._jobs.put({"kind": "reset"})

    def networks(self):
        live = self.mode in ("client", "starting")
        if live and self._scan_lock.acquire(False):
            try:
                found = scan_networks(self.iface, rescan=True)
                if found:
                    with self._lock:
                        self._scan = {"networks": found, "time": time.time()}
            finally:
                self._scan_lock.release()
        with self._lock:
            snapshot = dict(self._scan)
        saved = {item["ssid"] for item in list_saved_profiles()}
        networks = [dict(n, saved=n["ssid"] in saved) for n in snapshot["networks"]]
        age = int(time.time() - snapshot["time"]) if snapshot["time"] else None
        return {
            "networks": networks, "cached": not live, "age": age, "mode": self.mode,
        }

    def _sysinfo(self):
        now = time.time()
        mode = self.mode
        with self._lock:
            stamp, cached_mode, data = self._sys_cache
        if data is not None and cached_mode == mode and now - stamp < 2:
            return data
        in_ap = mode in ("ap", "connecting", "retrying")
        data = {
            "ssid": None if in_ap else active_ssid(self.iface),
            "ip": None if in_ap else get_ip(self.iface),
            "tailscale": get_tailscale_ip(),
        }
        with self._lock:
            self._sys_cache = (now, mode, data)
        return data

    def status(self):
        with self._lock:
            mode = self.mode
            state = dict(self._state)
        info = self._sysinfo()
        tailscale = info["tailscale"]
        host_ip = tailscale or info["ip"]

        conn_state = state["status"]
        if conn_state == "connected" and mode != "client":
            conn_state = "idle"  # a past success says nothing about right now

        return {
            "hostname": socket.gethostname(),
            "mode": mode,
            "ap_ssid": self.cfg["ap_ssid"] if mode == "ap" else None,
            "wifi_connection": info["ssid"] or "",
            "wifi_ip": info["ip"],
            "tailscale_ip": tailscale,
            "ssh_command": (
                "ssh %s@%s" % (self.cfg["ssh_user"], host_ip) if host_ip else None
            ),
            "connection": state,
            "connection_state": conn_state,
            "error": state["message"] if conn_state == "error" else None,
        }
