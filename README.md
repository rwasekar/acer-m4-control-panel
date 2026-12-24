# M4 Control Panel (`m4ctl`)

A local dashboard that runs **on your Mac** and controls the Acer Connect M4 over
USB. Any change you make in the browser is applied to the device.

It talks to the M4 two ways:
- **ADB (USB)** — live cellular telemetry, props, and the EngineerMode screens
  (NR SA/NSA toggle, operator lock) driven by screenshot + tap.
- **Web admin API** (`AndServer` on port 8080) — WiFi hotspot, APN, VPN,
  firewall, DMZ, SIM and network status.

## Setup (once)

```bash
# needs Python 3 and adb (android-platform-tools)
brew install android-platform-tools      # if not already
pip3 install flask requests
```

## Run

```bash
cd m4ctl
python3 app.py
# open http://127.0.0.1:8777 in your browser
```

Plug the M4 in with **USB debugging on** and (for the WiFi/APN/VPN tabs) have the
**admin password** ready.

## Tabs

- **Dashboard** — live operator / tech (4G / NSA / **SA**) / band / carrier-agg /
  signal / SIM, the carrier SA-policy flag, and a rolling live monitor.
- **Cellular / 5G** — opens EngineerMode → **NR Configure**, shows the device
  screen, and lets you flip the **SA** switch (sends `AT+E5GOPT`, reversible,
  needs a reboot). Click anywhere on the device image to tap that spot — handy
  for the 2.4" screen (e.g. to reach "Network Selecting" for operator lock).
- **WiFi & APN** — connect with the admin password, read all status endpoints,
  and write WiFi hotspot / APN settings via forms.
- **VPN / Firewall** — list VPNs, firewall, DMZ (extend with forms as needed).
- **Raw console** — run any `adb shell` command, or call any web-API endpoint
  (GET/POST) directly.

## Safety

This tool **refuses** IMEI/identity writes (`AT+EGMR`), bootloader/fastboot, and
`rm -rf`, and it does **not** touch RF calibration. The only cellular writes are
the SA/NSA toggle and operator selection, done through the device's own
EngineerMode UI, and every write asks for confirmation first.

Changing the SA/NSA mode or band can affect how the radio attaches to the
network; it's reversible, but note what you change. On this unit SA was already
enabled — see the investigation notes.

## Files

- `app.py` — Flask server + dashboard routes
- `device.py` — ADB, web-API client, EngineerMode automation, telemetry parser
- `static/index.html` — the dashboard UI
