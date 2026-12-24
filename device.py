"""
device.py — all device communication for m4ctl.

WHAT THIS FILE IS
    Everything that actually talks to the Acer Connect M4 lives here. app.py
    only routes HTTP; this module does the work, over two channels:

      1. ADB (USB)      — live cellular telemetry, getprop/dumpsys, the Android
                          settings database, and EngineerMode UI automation.
      2. Web admin API  — AndServer on <gateway>:8080 — WiFi, APN, VPN, firewall,
                          SIM and network status.

LAYOUT (top to bottom)
    - class Adb          : thin wrapper around the `adb` CLI.
    - cellular parsing   : turn dumpsys text into a clean status dict.
    - EngineerMode       : scripted taps to reach radio screens (NR/band/operator).
    - Android settings   : read/write the global|system|secure namespaces + catalogs.
    - class WebApi       : HTTP client for the device's admin API.
    - reference catalogs : endpoint/command documentation surfaced in the UI.

GUARDRAILS
    No IMEI/identity writes, no RF calibration. The NR SA/NSA toggle and operator
    lock are the only cellular writes, performed through the device's own
    EngineerMode UI (not raw RIL), and every write is explicit.
"""
import json
import re
import subprocess
import time
import urllib.parse

import requests


# ----------------------------------------------------------------- ADB layer
class Adb:
    """Thin wrapper around the `adb` command-line tool for one device.

    Holds the selected device serial and offers small helpers for shell
    commands, input events (tap/swipe/key), app launch, and screenshots.
    All methods degrade gracefully to empty output if adb is missing or times
    out, so callers never crash on a disconnected device."""

    def __init__(self, serial=None):
        """Create the wrapper. `serial` may be None and resolved later via
        ensure_serial() once a device is detected."""
        self.serial = serial

    def _base(self):
        """Build the adb command prefix, pinning the chosen serial with -s when
        one is selected (so commands hit the right device if several attach)."""
        return ["adb"] + (["-s", self.serial] if self.serial else [])

    def devices(self):
        """Return the list of serials currently in the `device` state (ready).
        Empty list if adb is missing or times out."""
        try:
            out = subprocess.run(["adb", "devices"], capture_output=True,
                                 text=True, timeout=10).stdout
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return []
        devs = []
        for line in out.splitlines()[1:]:          # skip the "List of devices" header
            p = line.split()
            if len(p) >= 2 and p[1] == "device":   # ignore 'offline' / 'unauthorized'
                devs.append(p[0])
        return devs

    def ensure_serial(self):
        """Make sure a device serial is selected: return the current one, or pick
        the first attached device. Returns the serial, or None if none attached."""
        if self.serial:
            return self.serial
        d = self.devices()
        self.serial = d[0] if d else None
        return self.serial

    def shell(self, args, timeout=25):
        """Run `adb shell <args...>` and return stdout (empty string on error or
        non-zero exit). `args` is a list of already-split tokens."""
        self.ensure_serial()
        try:
            r = subprocess.run(self._base() + ["shell"] + args,
                               capture_output=True, text=True, timeout=timeout)
            return r.stdout if r.returncode == 0 else (r.stdout or "")
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return ""

    def run_raw(self, cmdstring, timeout=30):
        """Run a full shell command *string* on the device (pipes/quoting work,
        because the whole string is handed to the device's shell). Returns a
        dict with stdout, stderr, returncode and the argv — the richer form the
        Raw-console and Self-test use to diagnose 'no output' cases."""
        self.ensure_serial()
        argv = self._base() + ["shell", cmdstring]
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            return {"out": r.stdout, "err": r.stderr, "code": r.returncode,
                    "argv": " ".join(argv)}
        except FileNotFoundError:
            return {"out": "", "err": "adb not found on PATH", "code": -1, "argv": " ".join(argv)}
        except subprocess.TimeoutExpired:
            return {"out": "", "err": "command timed out", "code": -1, "argv": " ".join(argv)}

    def getprop(self, name=""):
        """Return one system property value if `name` is given, else the full
        getprop dump."""
        return self.shell(["getprop", name]).strip() if name else self.shell(["getprop"])

    def tap(self, x, y):
        """Inject a touch tap at device-pixel coordinates (x, y)."""
        self.shell(["input", "tap", str(x), str(y)])

    def swipe(self, x1, y1, x2, y2, ms=200):
        """Inject a swipe from (x1,y1) to (x2,y2) over `ms` milliseconds
        (used to scroll the tiny EngineerMode lists)."""
        self.shell(["input", "swipe", str(x1), str(y1), str(x2), str(y2), str(ms)])

    def key(self, code):
        """Inject a hardware key event by Android keycode."""
        self.shell(["input", "keyevent", str(code)])

    def am_start(self, component):
        """Launch an Activity by `package/.Class` component name."""
        return self.shell(["am", "start", "-n", component])

    def screencap_png(self, out_path):
        """Grab the device framebuffer as a PNG and write it to `out_path`.
        Returns True on success, False on any error."""
        try:
            with open(out_path, "wb") as f:
                subprocess.run(self._base() + ["exec-out", "screencap", "-p"],
                               stdout=f, timeout=20)
            return True
        except Exception:
            return False


# ----------------------------------------------- cellular telemetry parsing
def _nr_state(data_block, nr_carrier):
    """Classify the radio state from one telephony.registry data block.

    Inputs: the PS/WWAN data block text, and whether a wide (NR) carrier was
    seen. Returns a human label:
        5G-SA            — registered directly on NR
        5G-ACTIVE(NSA)   — on LTE with EN-DC up and an NR carrier aggregated
        4G (5G avail)    — on LTE, EN-DC advertised but no NR carrier active
        4G               — plain LTE
        <tech> / '?'     — anything else / unknown."""
    endc = "isEnDcAvailable = true" in data_block                      # NSA capability flag
    m = re.search(r"accessNetworkTechnology=(\w+)", data_block)
    tech = m.group(1) if m else ""
    if tech == "NR":
        return "5G-SA"
    if tech == "LTE" and endc and nr_carrier:
        return "5G-ACTIVE(NSA)"
    if tech == "LTE" and endc:
        return "4G (5G avail)"
    if tech == "LTE":
        return "4G"
    return tech or "?"


def cellular_status(adb: Adb):
    """Return a single snapshot dict of the current cellular state.

    Parses `dumpsys telephony.registry` for operator, access technology,
    bands, carrier-aggregation bandwidths and signal (RSRP/SINR), and fills in
    SIM details from getprop. Keys: operator, tech, band, bw, rsrp, sinr,
    sim_type, sim_operator, mccmnc. Missing values are left as '?' or ''."""
    txt = adb.shell(["dumpsys", "telephony.registry"])
    s = {"operator": "?", "tech": "?", "band": "?", "bw": "", "rsrp": "", "sinr": "",
         "sim_type": adb.getprop("gsm.sim.type").split(",")[0],
         "sim_operator": adb.getprop("gsm.sim.operator.alpha").split(",")[0],
         "mccmnc": adb.getprop("gsm.operator.numeric").split(",")[0]}
    if not txt:
        return s
    # Operator name: take the last non-null mOperatorAlphaLong seen.
    ops = [o for o in re.findall(r"mOperatorAlphaLong=([^,]+),", txt) if o and o != "null"]
    if ops:
        s["operator"] = ops[-1]
    nr_carrier = False
    # Cell bandwidths come in kHz; convert to MHz and join (e.g. "10+100MHz").
    bws = [b for b in re.findall(r"mCellBandwidths=\[([\d,\s]*)\]", txt) if b.strip()]
    if bws:
        widths = [int(x) // 1000 for x in bws[-1].split(",") if x.strip()]
        s["bw"] = "+".join(str(w) for w in widths) + "MHz"
        nr_carrier = any(w >= 50 for w in widths)      # a >=50MHz carrier implies NR
    # The PS/WWAN block carries the access technology and serving bands.
    blocks = re.findall(r"domain=PS transportType=WWAN.*?isUsingCarrierAggregation=\w+", txt)
    if blocks:
        s["tech"] = _nr_state(blocks[-1], nr_carrier)
        mb = re.search(r"mBands=\[([\d,\s]*)\]", blocks[-1])
        if mb and mb.group(1).strip():
            s["band"] = "B" + mb.group(1).strip()
    # Signal: ignore the Integer.MAX_VALUE sentinel (2147483647 = "unknown").
    rsrp = re.findall(r"rsrp=(-?\d+)", txt)
    if rsrp and rsrp[-1] != "2147483647":
        s["rsrp"] = rsrp[-1]
    sinr = re.findall(r"rssnr=(-?\d+)", txt)
    if sinr and sinr[-1] != "2147483647":
        s["sinr"] = sinr[-1]
    return s


def carrier_nr_policy(adb: Adb):
    """Read the carrier's allowed 5G modes from carrier_config.
    carrier_nr_availabilities_int_array uses 1=NSA, 2=SA. Returns
    {nsa: bool, sa: bool, raw: [ints]}."""
    txt = adb.shell(["dumpsys", "carrier_config"])
    m = re.search(r"carrier_nr_availabilities_int_array = \[([0-9,\s]*)\]", txt)
    vals = []
    if m:
        vals = [int(x) for x in m.group(1).split(",") if x.strip()]
    return {"nsa": 1 in vals, "sa": 2 in vals, "raw": vals}


# ------------------------------------------------ EngineerMode NR automation
# Tap path mapped live on the 320x240 screen:
#   main EM -> Telephony tab (30,52) -> scroll -> Nr Configure -> SA toggle.
EM_MAIN = "com.mediatek.engineermode/.EngineerMode"


def nr_open_and_capture(adb: Adb, out_png):
    """Navigate EngineerMode to the NR Configure screen and screenshot it.

    Launches EngineerMode, taps the Telephony tab, scrolls down to the NR
    Configure row and opens it, then saves a screenshot to `out_png` (returned).
    Read-only navigation — changes nothing. Best-effort UI automation: the tap
    coordinates are tuned to this device's 320x240 screen."""
    adb.am_start(EM_MAIN)
    time.sleep(1.2)
    adb.tap(30, 52)          # Telephony tab
    time.sleep(0.6)
    for _ in range(3):       # scroll to NR Configure
        adb.swipe(120, 280, 120, 60)
        time.sleep(0.3)
    adb.tap(120, 130)        # Nr Configure row (position after scroll)
    time.sleep(1.5)
    adb.screencap_png(out_png)
    return out_png


def nr_read_mode(adb: Adb):
    """Return the last 40 logcat lines so the caller can see the AT+E5GOPT query
    the device emits when NR Configure opens. The mode value isn't logged as
    plain text, so the actual SA/NSA state is read from the screenshot, not here."""
    return adb.shell(["logcat", "-d", "-t", "40"])


def nr_toggle_sa(adb: Adb):
    """Tap the SA switch on the NR Configure screen (which must already be open).
    This makes the device send AT+E5GOPT with SA flipped; a reboot is needed to
    apply. Caller is responsible for confirming with the user first."""
    adb.tap(105, 205)
    time.sleep(0.5)


# EngineerMode "macros": scripted tap routes to common radio screens.
# Each ends with a screenshot the caller returns. Best-effort (UI-dependent).
def em_macro(adb: Adb, name, out_png):
    """Run a named navigation macro inside EngineerMode and screenshot the result.

    `name` selects the destination screen:
        nr_configure       — the SA/NSA (AT+E5GOPT) screen
        network_selecting  — operator / RAT selection
        band_mode          — band locking
    Opens EngineerMode -> Telephony tab, then taps/scrolls to the target.
    Returns `out_png`. Best-effort: coordinates are screen-specific."""
    adb.am_start(EM_MAIN)
    time.sleep(1.2)
    adb.tap(30, 52)            # Telephony tab
    time.sleep(0.6)
    if name == "nr_configure":
        for _ in range(3):
            adb.swipe(120, 280, 120, 60); time.sleep(0.3)
        adb.tap(120, 130)
    elif name == "network_selecting":
        for _ in range(3):
            adb.swipe(120, 280, 120, 60); time.sleep(0.3)
        adb.tap(120, 165)      # "Network Selecting" row (approx, after scroll)
    elif name == "band_mode":
        adb.tap(120, 160)      # "BandMode" near top of Telephony list
    time.sleep(1.5)
    adb.screencap_png(out_png)
    return out_png


# -------------------------------------------------- Android settings DB layer
# The adb shell user holds WRITE_SECURE_SETTINGS, so it can read/write all three
# namespaces directly — this is the full, legitimate "all settings" surface.
SETTINGS_NS = ("global", "system", "secure")


def settings_list(adb: Adb, ns):
    """Return every key=value in the given settings namespace as a dict."""
    out = adb.shell(["settings", "list", ns])
    items = {}
    for line in out.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            items[k.strip()] = v.strip()
    return items


def settings_get(adb: Adb, ns, key):
    """Return the current value of one setting (stripped). Empty if unset."""
    return adb.shell(["settings", "get", ns, key]).strip()


def settings_put(adb: Adb, ns, key, val):
    """Write one setting and return {ok, out, new, note}. `new` is the value
    read back after writing. `note` warns when disabling a key that could cut
    this app's own control channel (e.g. adb_enabled)."""
    # reversible value writes; guard a few that can lock you out
    locky = {"adb_enabled", "development_settings_enabled"}
    note = ""
    if key in locky and str(val) == "0":
        note = "warning: disabling this can cut your control channel"
    out = adb.shell(["settings", "put", ns, key, str(val)])
    return {"ok": True, "out": out, "new": settings_get(adb, ns, key), "note": note}


# Curated quick-toggles surfaced as switches in the UI.
# Each tuple is (display label, namespace, setting key).
QUICK_TOGGLES = [
    ("Developer options", "global", "development_settings_enabled"),
    ("Stay awake while charging", "global", "stay_on_while_plugged_in"),
    ("ADB enabled", "global", "adb_enabled"),
    ("Mobile data", "global", "mobile_data"),
    ("Airplane mode", "global", "airplane_mode_on"),
    ("Wi-Fi scan always", "global", "wifi_scan_always_enabled"),
    ("Animator duration scale", "global", "animator_duration_scale"),
    ("Show taps", "system", "show_touches"),
    ("Pointer location", "system", "pointer_location"),
]

# Friendly catalog: human labels, descriptions, and typed controls.
# Each item: {ns, key, type, label, [desc], [options], [warn]}
#   type  : "bool" | "enum" | "int" | "text" | "ro" (read-only)
#   options (enum only): list of [value, label] pairs
#   warn  : caution text shown and confirmed before writing
_BOOL = [["1", "On"], ["0", "Off"]]
SETTINGS_GROUPS = [
    {"name": "Developer", "items": [
        {"ns": "global", "key": "development_settings_enabled", "type": "bool",
         "label": "Developer options", "desc": "Master switch for developer settings."},
        {"ns": "global", "key": "adb_enabled", "type": "bool",
         "label": "USB debugging (ADB)", "desc": "Needed for this app to work — don't turn off.",
         "warn": "Turning this off cuts this app's control channel."},
        {"ns": "global", "key": "stay_on_while_plugged_in", "type": "enum",
         "label": "Stay awake while charging",
         "options": [["0", "Never"], ["7", "Always (AC/USB/Wireless)"], ["2", "USB only"], ["1", "AC only"]],
         "desc": "Keep the screen on while powered."},
        {"ns": "global", "key": "window_animation_scale", "type": "enum",
         "label": "Window animation scale",
         "options": [["0", "Off"], ["0.5", "0.5x"], ["1", "1x (default)"], ["2", "2x"]]},
        {"ns": "global", "key": "transition_animation_scale", "type": "enum",
         "label": "Transition animation scale",
         "options": [["0", "Off"], ["0.5", "0.5x"], ["1", "1x (default)"], ["2", "2x"]]},
        {"ns": "global", "key": "animator_duration_scale", "type": "enum",
         "label": "Animator duration scale",
         "options": [["0", "Off"], ["0.5", "0.5x"], ["1", "1x (default)"], ["2", "2x"]]},
    ]},
    {"name": "Network & SIM", "items": [
        {"ns": "global", "key": "mobile_data", "type": "bool", "label": "Mobile data"},
        {"ns": "global", "key": "data_roaming", "type": "bool", "label": "Data roaming"},
        {"ns": "global", "key": "airplane_mode_on", "type": "bool", "label": "Airplane mode"},
        {"ns": "global", "key": "preferred_network_mode", "type": "enum",
         "label": "Preferred network mode",
         "desc": "Which radio types the modem may use. 'Global' is safest; restrictive modes can drop you to no service. May need a reboot, and EngineerMode is the more reliable path.",
         "warn": "Restrictive modes (NR only / LTE only) can leave you with no signal if that network isn't present. 'Global (recommended)' is the safe default.",
         "options": [["32", "Global — NR/LTE/3G/2G (recommended)"],
                     ["26", "NR/LTE/CDMA/GSM/WCDMA"], ["23", "NR + LTE"],
                     ["9", "LTE/GSM/WCDMA"], ["11", "LTE only"], ["22", "NR (5G) only"]]},
        {"ns": "global", "key": "wifi_on", "type": "bool", "label": "Wi-Fi radio"},
        {"ns": "global", "key": "wifi_scan_always_enabled", "type": "bool", "label": "Wi-Fi scanning always"},
    ]},
    {"name": "Display & sound", "items": [
        {"ns": "system", "key": "screen_brightness", "type": "int",
         "label": "Screen brightness", "desc": "0–255."},
        {"ns": "system", "key": "screen_brightness_mode", "type": "enum",
         "label": "Brightness mode", "options": [["0", "Manual"], ["1", "Automatic"]]},
        {"ns": "system", "key": "screen_off_timeout", "type": "enum",
         "label": "Screen timeout",
         "options": [["15000", "15 sec"], ["30000", "30 sec"], ["60000", "1 min"],
                     ["120000", "2 min"], ["300000", "5 min"], ["600000", "10 min"],
                     ["1800000", "30 min"], ["2147483647", "Never"]]},
        {"ns": "system", "key": "accelerometer_rotation", "type": "bool", "label": "Auto-rotate screen"},
        {"ns": "system", "key": "haptic_feedback_enabled", "type": "bool", "label": "Haptic feedback"},
    ]},
    {"name": "Input & debug overlays", "items": [
        {"ns": "system", "key": "show_touches", "type": "bool", "label": "Show taps on screen"},
        {"ns": "system", "key": "pointer_location", "type": "bool", "label": "Pointer location overlay"},
    ]},
    {"name": "Time & location", "items": [
        {"ns": "global", "key": "auto_time", "type": "bool", "label": "Automatic date & time"},
        {"ns": "global", "key": "auto_time_zone", "type": "bool", "label": "Automatic time zone"},
        {"ns": "secure", "key": "location_mode", "type": "enum", "label": "Location mode",
         "options": [["0", "Off"], ["1", "Sensors only"], ["2", "Battery saving"], ["3", "High accuracy"]]},
    ]},
    {"name": "Identity", "items": [
        {"ns": "global", "key": "device_name", "type": "text", "label": "Device name"},
        {"ns": "global", "key": "boot_count", "type": "ro", "label": "Boot count"},
    ]},
]


# -------------------------------------------------------- Web admin API layer
class WebApi:
    """HTTP client for the device's AndServer admin API (<gateway>:8080).

    Keeps the discovered base URL, a requests.Session (so the login cookie
    persists across calls), and a logged_in flag. Used for the WiFi / APN /
    VPN / firewall / SIM / network-status features the ADB channel can't reach."""

    def __init__(self, base=None):
        """Create the client. `base` may be None and discovered later via probe()."""
        self.base = base
        self.s = requests.Session()
        self.logged_in = False

    @staticmethod
    def gateway_from_adb(adb: Adb):
        """Return candidate gateway IPs to probe. The AndServer admin binds
        0.0.0.0:8080, reachable on the WiFi LAN (192.168.76.1) and the
        USB-tether subnet (192.168.77.1); 192.168.1.1 is a common fallback."""
        return ["192.168.76.1", "192.168.77.1", "192.168.1.1"]

    def probe(self, candidates):
        """Find the admin base URL by trying each candidate IP on :8080 then :80.
        Requires /user/version to answer 200 with JSON, so we don't lock onto a
        stray 404/HTML server. Sets and returns self.base, or None (recording
        everything tried in self.tried)."""
        tried = []
        for ip in candidates:
            for port in (8080, 80):
                url = f"http://{ip}:{port}"
                tried.append(url)
                try:
                    r = self.s.get(url + "/user/version", timeout=3)
                except requests.RequestException:
                    continue
                body = (r.text or "").lstrip()
                if r.status_code == 200 and (body.startswith("{") or body.startswith("[")):
                    self.base = url
                    return url
        self.tried = tried
        return None

    def login(self, password, remember=True, base=None):
        """POST /user/login with the admin password (optionally overriding base).
        Marks logged_in True when the server answers 200 with JSON. Returns
        (status_code, body[:400]). Raises if no base URL is set."""
        if base:
            self.base = base.rstrip("/")
        if not self.base:
            raise RuntimeError("admin base URL not set")
        r = self.s.post(self.base + "/user/login",
                        data={"password": password, "rememberMe": str(remember).lower()},
                        timeout=8)
        # AndServer returns JSON on success; a 404/HTML means wrong base.
        ok = r.status_code == 200 and (r.text or "").lstrip().startswith(("{", "["))
        self.logged_in = ok
        return r.status_code, r.text[:400]

    def get(self, endpoint):
        """GET an admin endpoint (on the current base, using the session cookie).
        Returns (status_code, body)."""
        r = self.s.get(self.base + endpoint, timeout=8)
        return r.status_code, r.text

    def post(self, endpoint, params):
        """POST form `params` to an admin endpoint. Returns (status_code, body)."""
        r = self.s.post(self.base + endpoint, data=params, timeout=8)
        return r.status_code, r.text


# ======================================================================
# Reference catalogs
# Static documentation surfaced in the dashboard (WiFi/APN forms, Device Menu,
# Raw-console reference tables). Editing these changes what the UI offers — they
# are descriptions of the device's real endpoints/commands, not executable code.
# ======================================================================

# Known-safe read endpoints surfaced as buttons in the WiFi & APN tab
# (display label -> endpoint path).
WEB_READS = {
    "Device info": "/api/device-info",
    "Version": "/user/version",
    "Network status": "/user/getNetworkStatus",
    "SIM type": "/user/getSimType",
    "Has SIM": "/user/hasSimCard",
    "Show SIMO": "/user/showSimo",
    "APN list": "/user/getApnList",
    "Hotspot": "/user/gethotspot",
    "VPN list": "/user/vpnList",
    "Firewall list": "/user/getFirewallList",
    "DMZ list": "/user/getDmzList",
    "Gateway IP": "/user/getGatewayIp",
}

# Device-style menu, mirroring the M4 web portal (labels from its locale file).
# Each item kind: "read" (GET ep, show result) | "form" (POST ep with params) | "info"
DEVICE_MENU = [
    {"section": "Dashboard", "items": [
        {"label": "Network status", "kind": "read", "ep": "/user/getNetworkStatus"},
        {"label": "Device info", "kind": "read", "ep": "/api/device-info"},
        {"label": "Version", "kind": "read", "ep": "/user/version"},
    ]},
    {"section": "SIM Settings", "items": [
        {"label": "SIM type", "kind": "read", "ep": "/user/getSimType"},
        {"label": "Has SIM card", "kind": "read", "ep": "/user/hasSimCard"},
        {"label": "SIMO status", "kind": "read", "ep": "/user/showSimo"},
    ]},
    {"section": "WiFi", "items": [
        {"label": "Current hotspot", "kind": "read", "ep": "/user/gethotspot"},
        {"label": "Set hotspot", "kind": "form", "ep": "/user/setHotspot",
         "params": ["ssid", "password", "security2g", "open2g", "ssid5g", "password5g"]},
    ]},
    {"section": "APN Profile", "items": [
        {"label": "APN list", "kind": "read", "ep": "/user/getApnList"},
        {"label": "Add APN", "kind": "form", "ep": "/user/addApn",
         "params": ["profilename", "apn", "type", "protocol", "iptype", "user", "password"]},
        {"label": "Switch APN", "kind": "form", "ep": "/user/switchApn", "params": ["key"]},
    ]},
    {"section": "VPN", "items": [
        {"label": "VPN list", "kind": "read", "ep": "/user/vpnList"},
    ]},
    {"section": "DMZ & Port Forwarding", "items": [
        {"label": "DMZ list", "kind": "read", "ep": "/user/getDmzList"},
        {"label": "Set DMZ status", "kind": "form", "ep": "/user/setDmzStatus", "params": ["status"]},
    ]},
    {"section": "Firewall", "items": [
        {"label": "Firewall list", "kind": "read", "ep": "/user/getFirewallList"},
    ]},
    {"section": "WhiteList / BlackList", "items": [
        {"label": "Black list", "kind": "read", "ep": "/user/getBlackList"},
        {"label": "Set black list", "kind": "form", "ep": "/user/setBlackList", "params": ["list"]},
    ]},
    {"section": "Admin", "items": [
        {"label": "Change admin password", "kind": "form", "ep": "/user/modipwd",
         "params": ["password", "newpwd"]},
        {"label": "Gateway IP", "kind": "read", "ep": "/user/getGatewayIp"},
    ]},
]

# Raw-console reference: handy ADB commands (safe; identity/RF excluded).
# Each tuple is (label, command, description of exactly what it does).
CONSOLE_ADB = [
    ("Cellular status", "dumpsys telephony.registry",
     "Full cellular dump: operator, network type (LTE / NSA / SA), active bands, signal, and EN-DC (NSA) state. The source for the dashboard."),
    ("SIM & operator props", "getprop | grep -i gsm",
     "All GSM/SIM system properties: serving operator, SIM type (physical/virtual), SIM state, and MCC-MNC code."),
    ("Baseband version", "getprop gsm.version.baseband",
     "The modem firmware (baseband) version string, e.g. MOLY.NR15.R3.MP.V209.3.P5."),
    ("Model", "getprop ro.product.model", "Device model name (M4)."),
    ("Preferred network mode", "settings get global preferred_network_mode",
     "Current allowed radio types as a bitmask (e.g. 32 = NR/LTE/3G/2G). Shown per SIM slot."),
    ("Carrier 5G policy", "dumpsys carrier_config",
     "Carrier configuration. Look for carrier_nr_availabilities_int_array: 1 = NSA allowed, 2 = SA allowed. Large output."),
    ("Battery", "dumpsys battery",
     "Battery level, charging state, health and temperature."),
    ("Screen size", "wm size", "Display resolution of the device's own screen (used for tap automation)."),
    ("Running services", "service list",
     "Every running system service — including antaiuiserver, the EngineerMode AT bridge."),
    ("Installed packages", "pm list packages", "All installed app package names on the device."),
    ("Open EngineerMode", "am start -n com.mediatek.engineermode/.EngineerMode",
     "Launches MediaTek EngineerMode on the device screen (gateway to NR Configure, BandMode, Network Selecting)."),
    ("NR config log", "logcat -d -t 40",
     "Last 40 log lines. Run right after opening NR Configure to see the AT+E5GOPT query the device sends."),
    ("Mobile data ON", "svc data enable", "Turns the cellular data connection on."),
    ("Mobile data OFF", "svc data disable", "Turns the cellular data connection off."),
    ("List settings (global)", "settings list global", "Dumps every key=value in the global settings namespace."),
    ("List settings (system)", "settings list system", "Dumps every key=value in the system settings namespace."),
    ("List settings (secure)", "settings list secure", "Dumps every key=value in the secure settings namespace."),
    ("Reboot device", "reboot",
     "Reboots the M4. Needed to apply an NR-mode (E5GOPT) change. Drops the connection while it restarts."),
]

# Documentation for the web admin endpoints, keyed by path:
#   value = (HTTP method, [param names], description of exactly what it does).
WEB_DOCS = {
    "/api/device-info":       ("GET", [], "Device model, serial, firmware version, MAC, IP, uptime and storage."),
    "/user/version":          ("GET", [], "Firmware and web-app version information."),
    "/user/getNetworkStatus": ("GET", [], "Live network info: operator name, network type, band, cell ID, RSRP/RSSI, your number."),
    "/user/getSimType":       ("GET", [], "Which SIM is active: physical SIM, eSIM, or virtual (SIMO)."),
    "/user/hasSimCard":       ("GET", [], "Whether a physical SIM is inserted."),
    "/user/showSimo":         ("GET", [], "SIMO virtual-SIM status and availability."),
    "/user/getApnList":       ("GET", [], "All configured APN profiles."),
    "/user/gethotspot":       ("GET", [], "Current WiFi hotspot config: SSID, security and enabled bands."),
    "/user/vpnList":          ("GET", [], "Configured VPN profiles."),
    "/user/getFirewallList":  ("GET", [], "Current firewall rules."),
    "/user/getDmzList":       ("GET", [], "DMZ / port-forwarding rules."),
    "/user/getGatewayIp":     ("GET", [], "The device's LAN gateway IP address."),
    "/user/userInfo":         ("GET", [], "Current admin session / user info."),
    "/user/pooling":          ("GET", [], "Status polling: connection state and data usage."),
    "/user/getBlackList":     ("GET", [], "MAC black/white list entries."),
    "/user/login":            ("POST", ["password", "rememberMe"], "Authenticate to the admin API; sets the session cookie."),
    "/user/modipwd":          ("POST", ["password", "newpwd"], "Change the admin password (current password -> new password)."),
    "/user/setHotspot":       ("POST", ["ssid", "password", "security2g", "open2g", "ssid5g", "password5g", "security5g", "open5g"],
                               "Update the WiFi hotspot SSID / password / security per band. Clients reconnect."),
    "/user/addApn":           ("POST", ["profilename", "apn", "type", "protocol", "iptype", "user", "password"],
                               "Create a new APN profile."),
    "/user/switchApn":        ("POST", ["key"], "Switch the active APN to the profile with this key."),
    "/user/delapn":           ("POST", ["key"], "Delete the APN profile with this key."),
    "/user/setDmzStatus":     ("POST", ["status"], "Enable (1) or disable (0) DMZ."),
    "/user/setBlackList":     ("POST", ["list"], "Set the MAC black/white list."),
}

# Write endpoints with their documented params (for the forms + raw console),
# keyed by the short endpoint name.
WEB_WRITES = {
    "setHotspot": ["ssid", "password", "security2g", "open2g",
                   "ssid5g", "password5g", "security5g", "open5g"],
    "addApn": ["profilename", "apn", "type", "protocol", "iptype", "user", "password"],
    "switchApn": ["key"],
    "delapn": ["key"],
    "modipwd": ["password", "newpwd"],
    "setDmzStatus": ["status"],
    "setBlackList": ["list"],
}
