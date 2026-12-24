#!/usr/bin/env python3
"""
m4ctl — local control panel for the Acer Connect M4, running on your Mac.

It drives the M4 over USB (ADB) and over its web admin API, and serves a
dashboard at http://127.0.0.1:8777 . Open that in a browser.

Run:
    pip3 install flask requests
    python3 app.py
    # then open http://127.0.0.1:8777

Requirements: adb installed, M4 plugged in with USB debugging on.
The M4's admin password is needed only for the web-API tabs (WiFi/APN/VPN…).

Safety: this tool never issues IMEI/identity or RF-calibration commands.
The only cellular writes are the SA/NSA toggle and operator lock, performed
through the device's own EngineerMode screen, and every write asks first.
"""
import json
import os
import threading
import time

from flask import Flask, request, jsonify, send_from_directory

import device

VERSION = "2026-12-17.8"
HERE = os.path.dirname(os.path.abspath(__file__))
SHOT = os.path.join(HERE, "static", "_shot.png")

app = Flask(__name__, static_folder="static", static_url_path="")
adb = device.Adb()
web = device.WebApi()

# ----- monitor ring buffer (live telemetry) -----
_mon = {"on": False, "rows": [], "thread": None}


def _monitor_loop():
    last = None
    while _mon["on"]:
        if adb.ensure_serial():
            s = device.cellular_status(adb)
            key = (s["operator"], s["tech"], s["band"], s["bw"])
            if key != last:
                s["t"] = time.strftime("%H:%M:%S")
                _mon["rows"].append(s)
                _mon["rows"] = _mon["rows"][-200:]
                last = key
        time.sleep(3)


# ---------------------------------------------------------------- routes
@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/api/health")
def health():
    """One-glance self test: build version, ADB reachability, web-admin state."""
    serial = adb.ensure_serial()
    model = adb.run_raw("getprop ro.product.model") if serial else {"out": "", "err": "no device", "code": -1}
    return jsonify({
        "version": VERSION,
        "serial": serial,
        "adb_ok": bool(serial and (model.get("out") or "").strip()),
        "adb_model": (model.get("out") or "").strip(),
        "adb_err": model.get("err", ""),
        "adb_argv": model.get("argv", ""),
        "web_base": web.base,
        "web_logged_in": web.logged_in,
        "catalog": {"adb": len(device.CONSOLE_ADB), "web": len(device.WEB_DOCS)},
    })


@app.route("/api/devices")
def devices():
    d = adb.devices()
    adb.ensure_serial()
    return jsonify({"devices": d, "serial": adb.serial})


@app.route("/api/status")
def status():
    try:
        if not adb.ensure_serial():
            return jsonify({"error": "no adb device (is adb installed & M4 plugged in?)"}), 503
        return jsonify(device.cellular_status(adb))
    except FileNotFoundError:
        return jsonify({"error": "adb not found on PATH"}), 503


@app.route("/api/carrier")
def carrier():
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    return jsonify(device.carrier_nr_policy(adb))


@app.route("/api/props")
def props():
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
    if not _mon["on"]:
        _mon["on"] = True
        _mon["thread"] = threading.Thread(target=_monitor_loop, daemon=True)
        _mon["thread"].start()
    return jsonify({"on": True})


@app.route("/api/monitor/stop", methods=["POST"])
def mon_stop():
    _mon["on"] = False
    return jsonify({"on": False})


@app.route("/api/monitor/rows")
def mon_rows():
    return jsonify({"rows": _mon["rows"][-60:], "on": _mon["on"]})


# ---- EngineerMode NR ----
@app.route("/api/nr/open", methods=["POST"])
def nr_open():
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    os.makedirs(os.path.dirname(SHOT), exist_ok=True)
    device.nr_open_and_capture(adb, SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time())})


@app.route("/api/nr/toggle_sa", methods=["POST"])
def nr_toggle():
    # Explicit, confirmed on the frontend. Flips the SA switch on the open screen.
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    device.nr_toggle_sa(adb)
    time.sleep(1)
    adb.screencap_png(SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time()),
                    "note": "If changed, reboot the M4 to apply."})


@app.route("/api/em/macro", methods=["POST"])
def em_macro():
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    b = request.json or {}
    os.makedirs(os.path.dirname(SHOT), exist_ok=True)
    device.em_macro(adb, b.get("name", "nr_configure"), SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time())})


# ---- Android settings DB (the full settings surface) ----
@app.route("/api/settings/list")
def settings_list():
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    ns = request.args.get("ns", "global")
    if ns not in device.SETTINGS_NS:
        return jsonify({"error": "bad namespace"}), 400
    return jsonify({"ns": ns, "items": device.settings_list(adb, ns)})


@app.route("/api/settings/put", methods=["POST"])
def settings_put():
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    b = request.json or {}
    ns, key, val = b.get("ns"), b.get("key"), b.get("val")
    if ns not in device.SETTINGS_NS or not key:
        return jsonify({"error": "bad request"}), 400
    return jsonify(device.settings_put(adb, ns, key, val))


@app.route("/api/settings/friendly")
def settings_friendly():
    """Return the curated groups with current values filled in."""
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    groups = []
    for g in device.SETTINGS_GROUPS:
        items = []
        for it in g["items"]:
            cur = device.settings_get(adb, it["ns"], it["key"])
            items.append({**it, "val": cur})
        groups.append({"name": g["name"], "items": items})
    return jsonify({"groups": groups})


@app.route("/api/settings/toggles")
def settings_toggles():
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    rows = []
    for label, ns, key in device.QUICK_TOGGLES:
        rows.append({"label": label, "ns": ns, "key": key,
                     "val": device.settings_get(adb, ns, key)})
    return jsonify({"toggles": rows})


@app.route("/api/screenshot")
def screenshot():
    if not adb.ensure_serial():
        return jsonify({"error": "no adb device"}), 503
    adb.screencap_png(SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time())})


@app.route("/api/tap", methods=["POST"])
def tap():
    b = request.json or {}
    adb.tap(int(b["x"]), int(b["y"]))
    time.sleep(0.4)
    adb.screencap_png(SHOT)
    return jsonify({"shot": "/_shot.png?t=%d" % int(time.time())})


# ---- web admin API ----
@app.route("/api/web/connect", methods=["POST"])
def web_connect():
    b = request.json or {}
    cands = b.get("candidates") or device.WebApi.gateway_from_adb(adb)
    base = web.probe(cands)
    return jsonify({"base": base})


@app.route("/api/web/login", methods=["POST"])
def web_login():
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
    return jsonify({"reads": device.WEB_READS, "writes": device.WEB_WRITES})


@app.route("/api/menu")
def menu():
    return jsonify({"menu": device.DEVICE_MENU})


@app.route("/api/console/catalog")
def console_catalog():
    adb_cmds = [{"label": l, "cmd": c, "desc": d} for l, c, d in device.CONSOLE_ADB]
    web = []
    for ep, (method, params, desc) in device.WEB_DOCS.items():
        web.append({"ep": ep, "method": method, "params": params, "desc": desc})
    return jsonify({"adb": adb_cmds, "web": web})


@app.route("/api/web/get")
def web_get():
    ep = request.args.get("ep", "")
    if not web.base:
        return jsonify({"error": "not connected"}), 503
    code, txt = web.get(ep)
    return jsonify({"status": code, "body": txt})


@app.route("/api/web/post", methods=["POST"])
def web_post():
    b = request.json or {}
    if not web.base:
        return jsonify({"error": "not connected"}), 503
    code, txt = web.post(b["ep"], b.get("params", {}))
    return jsonify({"status": code, "body": txt})


# ---- raw adb console ----
@app.route("/api/adb/shell", methods=["POST"])
def adb_shell():
    b = request.json or {}
    cmd = b.get("cmd", "").strip()
    # block obviously destructive / identity commands
    banned = ("egmr", "imei", "rm -rf", "reboot bootloader", "fastboot")
    if any(x in cmd.lower() for x in banned):
        return jsonify({"error": "blocked for safety: %s" % cmd}), 400
    res = adb.run_raw(cmd)
    return jsonify({"out": res["out"], "err": res["err"], "code": res["code"], "argv": res["argv"]})


if __name__ == "__main__":
    print("m4ctl — open http://127.0.0.1:8777")
    app.run(host="127.0.0.1", port=8777, threaded=True)
