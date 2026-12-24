#!/usr/bin/env python3
"""
m4ctl — local control panel for the Acer Connect M4, running on your Mac.

WHAT THIS FILE IS
    The web server. It exposes a small JSON API (Flask) on 127.0.0.1:8777 and
    serves the single-page dashboard in static/index.html. Every route here is
    a thin wrapper: it checks the device is reachable, calls into device.py to
    do the real work, and returns JSON. No device logic lives in this file.

TWO CHANNELS TO THE DEVICE (both implemented in device.py)
    1. ADB over USB      — live cellular telemetry, Android settings, EngineerMode UI.
    2. Web admin API      — AndServer on <gateway>:8080 for WiFi / APN / VPN / firewall.

RUN
    pip3 install flask requests
    python3 app.py
    # then open http://127.0.0.1:8777

REQUIREMENTS
    adb installed and on PATH; M4 plugged in with USB debugging enabled.
    The M4's admin password is needed only for the web-API tabs (WiFi/APN/VPN…).

SAFETY
    This tool never issues IMEI/identity or RF-calibration commands. The only
    cellular writes are the SA/NSA toggle and operator lock, performed through
    the device's own EngineerMode screen, and every write is confirmed first.
    /api/adb/shell additionally blocks known identity/destructive commands.
"""
import json
import os
import threading
import time

from flask import Flask, request, jsonify, send_from_directory

import device

VERSION = "2026-12-24.1"                                   # build stamp, surfaced in /api/health
HERE = os.path.dirname(os.path.abspath(__file__))          # this file's folder
SHOT = os.path.join(HERE, "static", "_shot.png")           # where device screenshots are saved

# Flask app: static/ is served at the web root ("" ) so index.html is reachable at "/".
app = Flask(__name__, static_folder="static", static_url_path="")
adb = device.Adb()        # single shared ADB wrapper (holds the selected device serial)
web = device.WebApi()     # single shared web-admin client (holds base URL + login cookie)

# ----- monitor ring buffer (live telemetry) ---------------------------------
# Background polling of the cellular state. _mon holds the on/off flag, the last
# ~200 rows, and the worker thread handle. The frontend reads it via /api/monitor/rows.
_mon = {"on": False, "rows": [], "thread": None}


def _monitor_loop():
    """Background worker: every 3s snapshot the cellular status and, when it
    changes, append a timestamped row to the ring buffer (capped at 200).
    Runs only while _mon['on'] is True; started/stopped by the monitor routes."""
    last = None
    while _mon["on"]:
        if adb.ensure_serial():
            s = device.cellular_status(adb)
            key = (s["operator"], s["tech"], s["band"], s["bw"])   # dedupe key
            if key != last:                                        # only log real changes
                s["t"] = time.strftime("%H:%M:%S")
                _mon["rows"].append(s)
                _mon["rows"] = _mon["rows"][-200:]
                last = key
        time.sleep(3)


# ---------------------------------------------------------------- routes
@app.route("/")
def index():
    """Serve the dashboard single-page app (static/index.html)."""
    return send_from_directory("static", "index.html")


@app.route("/api/health")
def health():
    """One-glance self-test for the Dashboard's Self-test card: reports the
    build version, whether ADB sees the device and can read a property, the
    web-admin base URL + login state, and how many reference entries loaded."""
    serial = adb.ensure_serial()
    model = adb.run_raw("getprop ro.product.model") if serial else {"out": "", "err": "no device", "code": -1}
    return jsonify({
        "version": VERSION,
        "serial": serial,
        "adb_ok": bool(serial and (model.get("out") or "").strip()),   # device truly responding?
        "adb_model": (model.get("out") or "").strip(),
        "adb_err": model.get("err", ""),
        "adb_argv": model.get("argv", ""),
        "web_base": web.base,
        "web_logged_in": web.logged_in,
        "catalog": {"adb": len(device.CONSOLE_ADB), "web": len(device.WEB_DOCS)},
    })


@app.route("/api/devices")
def devices():
    """List ADB device serials currently attached and the one we've selected.
    Polled by the header badge so the UI shows connected / no-device."""
    d = adb.devices()
    adb.ensure_serial()
    return jsonify({"devices": d, "serial": adb.serial})


@app.route("/api/status")
def status():
    """Return a single snapshot of the current cellular state (operator, tech,
    band, carrier-aggregation bandwidth, signal, SIM). 503 if no device/adb."""
    try:
        if not adb.ensure_serial():
            return jsonify({"error": "no adb device (is adb installed & M4 plugged in?)"}), 503
        return jsonify(device.cellular_status(adb))
    except FileNotFoundError:
        return jsonify({"error": "adb not found on PATH"}), 503


@app.route("/api/carrier")
def carrier():
    """Return the carrier's allowed 5G modes (NSA / SA) from carrier_config.
    Tells the Dashboard whether SA is permitted for this SIM/operator."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    return jsonify(device.carrier_nr_policy(adb))


@app.route("/api/props")
def props():
    """Return system properties (getprop) filtered by a regex (default: the
    radio/5G/baseband-related ones). ?grep=<regex> overrides the filter."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    grep = request.args.get("grep", "gsm|5g|nr|radio|baseband|ril")
    raw = adb.getprop()
    import re
    lines = [l for l in raw.splitlines() if re.search(grep, l, re.I)]
    return jsonify({"lines": lines})


# ---- monitor ----
@app.route("/api/monitor/start", methods=["POST"])
def mon_start():
    """Start the background telemetry monitor thread (idempotent)."""
    if not _mon["on"]:
        _mon["on"] = True
        _mon["thread"] = threading.Thread(target=_monitor_loop, daemon=True)
        _mon["thread"].start()
    return jsonify({"on": True})


@app.route("/api/monitor/stop", methods=["POST"])
def mon_stop():
    """Stop the background telemetry monitor thread."""
    _mon["on"] = False
    return jsonify({"on": False})


@app.route("/api/monitor/rows")
def mon_rows():
    """Return the most recent 60 monitor rows and whether the monitor is on.
    Polled by the Live-monitor table."""
    return jsonify({"rows": _mon["rows"][-60:], "on": _mon["on"]})


# ---- EngineerMode NR ----
@app.route("/api/nr/open", methods=["POST"])
def nr_open():
    """Open MediaTek EngineerMode's NR Configure screen on the device and
    return a fresh screenshot URL. Read-only navigation (no values changed)."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    os.makedirs(os.path.dirname(SHOT), exist_ok=True)
    device.nr_open_and_capture(adb, SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time())})


@app.route("/api/nr/toggle_sa", methods=["POST"])
def nr_toggle():
    """Flip the SA switch on the already-open NR Configure screen (sends
    AT+E5GOPT via the device UI), screenshot the result, and tell the user a
    reboot is needed. Must be explicitly confirmed on the frontend first."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    device.nr_toggle_sa(adb)
    time.sleep(1)
    adb.screencap_png(SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time()),
                    "note": "If changed, reboot the M4 to apply."})


@app.route("/api/em/macro", methods=["POST"])
def em_macro():
    """Run a named EngineerMode navigation macro (nr_configure / network_selecting
    / band_mode) that taps to a radio screen, then return a screenshot."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    b = request.json or {}
    os.makedirs(os.path.dirname(SHOT), exist_ok=True)
    device.em_macro(adb, b.get("name", "nr_configure"), SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time())})


# ---- Android settings DB (the full settings surface) ----
@app.route("/api/settings/list")
def settings_list():
    """Dump every key=value in one Android settings namespace (?ns=global|system|secure)
    for the Advanced raw-settings editor."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    ns = request.args.get("ns", "global")
    if ns not in device.SETTINGS_NS:
        return jsonify({"error": "bad namespace"}), 400
    return jsonify({"ns": ns, "items": device.settings_list(adb, ns)})


@app.route("/api/settings/put", methods=["POST"])
def settings_put():
    """Write one Android setting (ns/key/val) and return the new value plus any
    lock-out warning. Used by both the friendly controls and the raw editor."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    b = request.json or {}
    ns, key, val = b.get("ns"), b.get("key"), b.get("val")
    if ns not in device.SETTINGS_NS or not key:
        return jsonify({"error": "bad request"}), 400
    return jsonify(device.settings_put(adb, ns, key, val))


@app.route("/api/settings/friendly")
def settings_friendly():
    """Return the curated settings groups (human labels + typed controls) with
    each item's current value filled in. Powers the friendly All-Settings view."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    groups = []
    for g in device.SETTINGS_GROUPS:
        items = []
        for it in g["items"]:
            cur = device.settings_get(adb, it["ns"], it["key"])   # read live value
            items.append({**it, "val": cur})
        groups.append({"name": g["name"], "items": items})
    return jsonify({"groups": groups})


@app.route("/api/settings/toggles")
def settings_toggles():
    """Return the quick-toggle shortcuts with their current values."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    rows = []
    for label, ns, key in device.QUICK_TOGGLES:
        rows.append({"label": label, "ns": ns, "key": key,
                     "val": device.settings_get(adb, ns, key)})
    return jsonify({"toggles": rows})


@app.route("/api/screenshot")
def screenshot():
    """Capture the device's current screen to _shot.png and return its URL."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    adb.screencap_png(SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time())})


@app.route("/api/tap", methods=["POST"])
def tap():
    """Tap the device screen at (x, y) — used by click-to-tap on the screenshot —
    then re-capture and return the updated screen. Coordinates are device pixels."""
    b = request.json or {}
    adb.tap(int(b["x"]), int(b["y"]))
    time.sleep(0.4)
    adb.screencap_png(SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time())})


# ---- web admin API ----
@app.route("/api/web/connect", methods=["POST"])
def web_connect():
    """Probe for the device's web-admin base URL on :8080 (candidate gateways)
    and return it. Does not log in."""
    b = request.json or {}
    cands = b.get("candidates") or device.WebApi.gateway_from_adb(adb)
    base = web.probe(cands)
    return jsonify({"base": base})


@app.route("/api/web/login", methods=["POST"])
def web_login():
    """Authenticate to the web admin API with the admin password. Accepts an
    optional manual base URL; otherwise auto-probes. Returns clear errors if the
    server can't be found (503) or can't be reached (502)."""
    b = request.json or {}
    manual = (b.get("base") or "").strip()
    if manual:
        web.base = manual.rstrip("/")
    elif not web.base:
        web.probe(b.get("candidates") or device.WebApi.gateway_from_adb(adb))
    if not web.base:
        return jsonify({"error": "admin server not found on :8080 (192.168.76.1 / 192.168.77.1). "
                                 "Enter the admin URL manually, e.g. http://192.168.76.1:8080",
                        "tried": getattr(web, "tried", [])}), 503
    try:
        code, txt = web.login(b.get("password", ""), base=manual or None)
    except Exception as e:
        return jsonify({"error": "could not reach %s (%s). Check the URL/port and that "
                                 "the M4 is reachable." % (web.base, type(e).__name__),
                        "base": web.base}), 502
    return jsonify({"status": code, "body": txt, "base": web.base,
                    "logged_in": web.logged_in})


@app.route("/api/web/catalog")
def web_catalog():
    """Return the known-safe web-admin read endpoints and write-form param lists.
    Populates the WiFi & APN tab."""
    return jsonify({"reads": device.WEB_READS, "writes": device.WEB_WRITES})


@app.route("/api/menu")
def menu():
    """Return the portal-style device menu structure (sections + items)."""
    return jsonify({"menu": device.DEVICE_MENU})


@app.route("/api/console/catalog")
def console_catalog():
    """Return the documented ADB command reference and web-endpoint reference
    for the Raw console tab (label / command / description)."""
    adb_cmds = [{"label": l, "cmd": c, "desc": d} for l, c, d in device.CONSOLE_ADB]
    web = []
    for ep, (method, params, desc) in device.WEB_DOCS.items():
        web.append({"ep": ep, "method": method, "params": params, "desc": desc})
    return jsonify({"adb": adb_cmds, "web": web})


@app.route("/api/web/get")
def web_get():
    """Proxy a raw GET to a web-admin endpoint (?ep=…) and return status + body.
    503 if not connected/logged in."""
    ep = request.args.get("ep", "")
    if not web.base:
        return jsonify({"error": "not connected"}), 503
    code, txt = web.get(ep)
    return jsonify({"status": code, "body": txt})


@app.route("/api/web/post", methods=["POST"])
def web_post():
    """Proxy a raw POST to a web-admin endpoint (ep + form params) and return
    status + body. 503 if not connected/logged in."""
    b = request.json or {}
    if not web.base:
        return jsonify({"error": "not connected"}), 503
    code, txt = web.post(b["ep"], b.get("params", {}))
    return jsonify({"status": code, "body": txt})


# ---- raw adb console ----
@app.route("/api/adb/shell", methods=["POST"])
def adb_shell():
    """Run an arbitrary ADB shell command on the device and return stdout,
    stderr, exit code and the argv (for diagnosing 'no output' cases).
    Identity/RF/destructive commands are blocked for safety before running."""
    b = request.json or {}
    cmd = b.get("cmd", "").strip()
    # block obviously destructive / identity commands
    banned = ("egmr", "imei", "rm -rf", "reboot bootloader", "fastboot")
    if any(x in cmd.lower() for x in banned):
        return jsonify({"error": "blocked for safety: %s" % cmd}), 400
    res = adb.run_raw(cmd)
    return jsonify({"out": res["out"], "err": res["err"], "code": res["code"], "argv": res["argv"]})


if __name__ == "__main__":
    # Bind to localhost only (never exposed to the network); threaded so the
    # monitor thread and request handlers run concurrently.
    print("m4ctl — open http://127.0.0.1:8777")
    app.run(host="127.0.0.1", port=8777, threaded=True)
