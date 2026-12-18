# Internet checker

Small Raspberry Pi watchdog that **power-cycles an ISP router** through a Tuya smart plug when WAN is down, plus **`volta`**: a live terminal dashboard and a **`volta-checker`** service that logs voltage, power, and current for every plug.

Fork it, copy `config.env.example` → `config.env`, and point it at your own Tuya plug. **Pull requests and issues are not accepted** (see [Contributing](#contributing)).

Licensed under [PolyForm Noncommercial 1.0.0](LICENSE): free to use, fork, and modify for **noncommercial** purposes (personal, hobby, education, charity, research). **Commercial use is not allowed.**

## Why the plug uses a countdown

The Tuya plug sits on the **router power cable** (wall → plug → router). When the plug turns off, the LAN/Wi-Fi AP usually dies with the router, so the Pi often **cannot** send “turn on” over the LAN.

On this plug `countdown_1` follows the **current relay state**. While the relay is on, the timer turns it **off**. While the relay is off, the timer turns it **on**. A countdown on its own, or a countdown sent before the switch, cuts the router and leaves it off. The plug can acknowledge only the countdown, the router dies when that timer fires, and the later ON never lands because the AP is already dead.

The cycle sends one local command with the **switch first**:

- `switch_1 = false` (cut power now)
- `countdown_1 = PLUG_OFF_SEC` (turn **on** after that many seconds, because the relay is already off in this command)

The checker reads the plug back immediately.

- Relay **off** and countdown **running** — the firmware will turn the router back on. The checker waits, then sends a best-effort ON (expected to fail while the AP is down).
- Relay **still on** and a countdown is running — that timer would turn the router off and leave it off. The checker clears the countdown, holds the relay on, and does not cycle. The next try waits 120 seconds.
- Plug **does not answer** — no switch command is sent. `state/plug_offline` is set. Further ticks skip the cycle until the plug is back.
- Plug **comes back** (the button on the plug) — checks wait out `COOLDOWN_SEC` so the router can boot before another cycle. If the relay is already off while the plug is reachable, the checker turns it on and starts that same wait.

## Architecture

Two **systemd user** services. `volta` (the dashboard) and `volta-checker` are **read-only**. They do not take the watchdog lock and do not switch plugs.

| Unit | Process | Log |
|---|---|---|
| `internet-checker.service` | `checker.py loop` | `logs/internet-checker.log` |
| `volta-checker.service` | `volta.py --log` | `logs/volta-checker.log` |

The watchdog blocks overlapping work in two layers:

1. **`fcntl.flock`** on `state/run.lock` (`LOCK_EX | LOCK_NB`). A second `once` / `force` / loop tick **exits immediately** while a check or cycle is in progress (including the off window).
2. **`state/block_until`** skips later ticks until the time is up. This survives process death and Wi-Fi drop; the flock is not held for the whole modem boot. The block is set for:
   - `PLUG_OFF_SEC + COOLDOWN_SEC` after a cycle whose turn-on countdown was accepted
   - `COOLDOWN_SEC` after the plug comes back on the LAN, or after the checker turns a relay back on
   - 120 seconds after an unsafe countdown is cancelled

Two consecutive failed probes (`FAILS_BEFORE_CYCLE`) are required before a cycle so a single ICMP blip does not bounce the router.

```
checker.py loop ── every CHECK_INTERVAL_SEC
       │
       ├─ internet up → reset fail count, clear plug_offline
       ├─ internet down → increment fails
       ├─ plug offline → no power command
       ├─ plug just came back → wait COOLDOWN_SEC
       └─ fails ≥ N → switch off, then countdown to turn on
              ├─ relay off and countdown running → wait, best-effort ON
              └─ relay still on with a countdown → cancel, leave the relay on
```

## Requirements

- Raspberry Pi (or any Linux box) on the **same LAN** as the plug, with network that **survives** a router reboot if possible (this setup uses Pi Wi-Fi on that same router — the Pi process keeps running locally).
- Python 3.11+ with `venv`
- Tuya / Smart Life plug with **local** control (TCP 6668). Protocol **3.3** is used here; TinyTuya also supports 3.1–3.5.
- systemd **user** lingering (`loginctl show-user $USER -p Linger` → `yes`) so the timer/service runs after logout.

## Install

```bash
git clone https://github.com/aaronns87/internet-checker.git
cd internet-checker
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.env.example config.env
# edit config.env: PLUG_IP, PLUG_ID, PLUG_KEY, PLUG_VERSION
chmod 600 config.env
mkdir -p ~/.config/systemd/user
cp systemd/internet-checker.service ~/.config/systemd/user/
cp systemd/volta-checker.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now internet-checker.service
systemctl --user enable --now volta-checker.service
./internet-checker status
./internet-checker simulate
```

Helper CLI: `./internet-checker` (colors; `NO_COLOR` / non-TTY supported).

## Update

From the Pi checkout (`~/internet-checker` tracks `origin/main`):

```bash
./refresh.sh
```

`refresh.sh` fetches `origin`, checks out `main`, and fast-forwards. It installs `requirements.txt` into `.venv` (creating the venv if it is missing), copies both unit files into `~/.config/systemd/user/`, and restarts `internet-checker` and `volta-checker`.

It stops if the directory is not a git checkout, or if tracked files have local changes. `config.env`, `devices.json`, the Tuya key dumps, `logs/`, and `state/` are gitignored and stay put.

## Configuration

Copy `config.env.example` → `config.env`. All intervals are **seconds**. Reloaded every loop tick (or `./internet-checker restart`).

| Key | Default | Meaning |
|---|---|---|
| `CHECK_INTERVAL_SEC` | 30 | Time between WAN probes |
| `PLUG_OFF_SEC` | 30 | Plug stays off (device-side countdown) |
| `COOLDOWN_SEC` | 300 | Skip checks after a cycle, and after the plug comes back, so the modem can boot |
| `FAILS_BEFORE_CYCLE` | 2 | Consecutive downs before cycling |
| `PLUG_NAME` / `PLUG_IP` / `PLUG_ID` / `PLUG_KEY` / `PLUG_VERSION` | `someDevice` / `someIp` / `someDeviceId` | Your plug (from TinyTuya scan/wizard) |
| `PLUG_SWITCH_DPS` / `PLUG_COUNTDOWN_DPS` | 1 / 9 | DPS ids (`switch_1`, `countdown_1`) |
| `PROBE_HOSTS` | `1.1.1.1,8.8.8.8` | WAN is up if **any** host answers ICMP or TCP/443 |
| `PROBE_TIMEOUT_SEC` | 2 | Per-host timeout |
| `VOLTA_LOG_INTERVAL_SEC` | 600 | Seconds between `volta-checker` log lines |

**Never commit `config.env`.** The local key, TinyTuya cloud credentials (`tinytuya.json`), and wizard dumps (`devices.json`, `tuya-raw.json`, `snapshot.json`) are gitignored.

### Local key (Tuya Developer Platform)

`PLUG_KEY` is the Smart Life **device local key**. It is **not** the cloud **Access ID / Access Secret**, and it is not shown in the Smart Life app UI. You pull it once from Tuya Cloud, then this project talks to the plug **on the LAN** (TCP 6668). Re-pairing or resetting the plug **changes** the local key.

Official console: [platform.tuya.com](https://platform.tuya.com) (same login as [iot.tuya.com](https://iot.tuya.com)). Docs: [Smart Home PaaS wizard](https://developer.tuya.com/en/docs/iot/Platform_Configuration_smarthome?id=Kamcgamwoevrx).

#### 1. Pair the plug in Smart Life

1. Install **Smart Life** or **Tuya Smart** (not a guest/shared account).
2. Add the plug on Wi-Fi as usual.
3. Note the app **region**: **Me → Settings → Account and Security → Region**. The cloud project data centre **must** match this, or the device list will be empty.

#### 2. Create a cloud project

1. Register / log in at [platform.tuya.com](https://platform.tuya.com). If it asks for account type, you can skip industry onboarding.
2. Left nav: **Cloud** → **Development** (or **Cloud Project**) → **Create Cloud Project**.
3. Fill in:

   | Field | What to choose |
   |---|---|
   | Project name | Anything (e.g. `home`) |
   | Industry | Smart Home |
   | Development method | **Smart Home** |
   | Data centre | Must serve your Smart Life region. Europe is often **Central Europe** (TinyTuya `eu`), not Western Europe (`eu-w`). US is typically Western America (`us`) or Eastern America (`us-e`). UK users often need Central Europe. |

4. On **Authorize API Services**, keep at least:
   - **IoT Core** (sometimes shown as trial; renew when it expires or the wizard returns permission errors)
   - **Authorization**
   - **Smart Home Basic Service** / **Industry Basic Service**
   - **Device Status Notification**
5. Click **Authorize**. Disable popup blockers; Subscribe can fail silently otherwise.
6. Open the project **Overview**. Copy:
   - **Access ID / Client ID** → TinyTuya “API ID”
   - **Access Secret / Client Secret** → TinyTuya “Secret” (eye icon to reveal)

   These two are **cloud** credentials. Do not put them in `PLUG_KEY`. TinyTuya stores them in gitignored `tinytuya.json`.

#### 3. Subscribe APIs if the wizard was skipped

**Service API** (or **Cloud Services**) on the project:

- Confirm **IoT Core** and **Authorization** are listed and **authorized to this project**.
- If missing: subscribe again → **Go to Authorize** → select the API group → Subscribe.

**IoT Core trial expired:** Cloud → Project Management → **Upgrade IoT Core Plan** / **Extend trial period** (free trial questionnaire). Until that is active, the wizard cannot list local keys.

#### 4. Link the Smart Life account

1. Project → **Devices** → **Link Tuya App Account** (sometimes **Link App Account**).
2. **Add App Account**.
3. Linking: **Automatic** is fine. Permission **Read only** is enough for TinyTuya to fetch keys (you still send LAN commands yourself).
4. Scan the QR code with Smart Life: **Me** → the **scan / `[..]`** button (upper right), not the camera app.
5. Confirm on the phone.
6. **Devices → All Devices**: your plugs must appear. If the list is empty, the **data centre does not match** the app region — edit the project or create a new one with another centre (try Central Europe vs Western Europe) and link again.

#### 5. Optional: LAN scan (device id + version, not the key)

On the Pi, with the venv:

```bash
cd ~/internet-checker   # or your clone path
.venv/bin/python -m tinytuya scan
```

UDP 6666/6667/7000 and TCP 6668 must be allowed on the LAN. You get **Address**, **Device ID**, **Version** (`3.3`, `3.4`, `3.5`, …). The **key** field stays empty until the wizard.

Put `PLUG_IP` (prefer a DHCP reservation), `PLUG_ID`, and `PLUG_VERSION` into `config.env`.

#### 6. TinyTuya wizard (this is what prints `PLUG_KEY`)

First run (interactive):

```bash
cd ~/internet-checker
.venv/bin/python -m tinytuya wizard
```

Prompts:

| Wizard asks | Use |
|---|---|
| API ID | Access ID from Overview |
| Secret | Access Secret from Overview |
| Region | TinyTuya code for the **project data centre**: `eu`, `eu-w`, `us`, `us-e`, `cn`, `in`, `sg` |
| Device ID | From the scan, or type `scan`, or copy an id from **Devices → All Devices** |

It writes `devices.json`, `tuya-raw.json`, and `tinytuya.json` (all gitignored). Find your plug’s `"key"` in `devices.json`.

```bash
./internet-checker devices --keys
```

Copy that key into `config.env` as `PLUG_KEY=...` (`chmod 600 config.env`), then:

```bash
./internet-checker restart
./internet-checker simulate
./internet-checker plug-status
```

Later refreshes (credentials already in `tinytuya.json`):

```bash
.venv/bin/python -m tinytuya wizard -nocolor -yes
```

#### Troubleshooting

| Symptom | What to try |
|---|---|
| Empty device list after QR | Wrong data centre vs Smart Life region; relink on a new project |
| Wizard `permission deny` | IoT Core / Authorization not subscribed or trial expired |
| Scan finds the plug, `simulate` fails | Wrong `PLUG_KEY` or `PLUG_VERSION`; re-run wizard after a re-pair |
| QR will not scan | Disable dark-reader / theme extensions on the console page |
| Guest Smart Life user | Use the **owner** account; guest links get dropped |

Tuya’s portal labels move around; if **Create Cloud Project** is missing, look under **Cloud → Development / Project Management**.

## CLI

| Command | What it does |
|---|---|
| `./internet-checker start` / `stop` / `restart` | systemd user service |
| `./internet-checker force-restart` | `reset-failed` + restart (not the plug) |
| `./internet-checker enable` / `disable` | start on boot |
| `./internet-checker status` | config, lock, cooldown, plug-offline flag, WAN, service |
| `./internet-checker log` | follow `logs/internet-checker.log` |
| `./refresh.sh` | pull `main`, reinstall deps and both units, restart |
| `./internet-checker once` | one check; skips if lock or cooldown |
| `./internet-checker force` | **real** router power-cycle + cooldown |
| `./internet-checker simulate` | dry-run: probes + write **current** switch only |
| `./internet-checker plug-status` | live DPS |
| `./internet-checker devices` | `devices.json` (`--keys` prints local keys) |
| `./internet-checker unlock` | clear cooldown / fail count |
| `./volta` | live power/voltage dashboard (10s refresh, Ctrl-C) |
| `./volta --once` / `./volta -n 5` | one snapshot / 5s interval |
| `./volta --log` | append combined samples to `logs/volta-checker.log` (default 600s; `-n` overrides) |
| `./volta-chart` | voltage-over-time chart from `logs/volta-checker.log` |

`force` cycles the **plug**. `force-restart` only restarts the **service**.

### Safe tests

```bash
./internet-checker simulate
./internet-checker once
./internet-checker status
./volta --once
```

`./internet-checker force` **will** cut ISP router power for `PLUG_OFF_SEC`.

## volta

Polls every smart plug in `devices.json` that exposes power + voltage DPS (TinyTuya `cur_power` / `cur_voltage`). Parallel LAN status, horizontal cards, voltage-over-time chart (same Y → dots side by side per device). Read-only.

If a plug is unreachable (typical after a router reboot when DHCP issues a new address), volta **UDP-scans the LAN** and remaps it by Tuya device id, then writes the new IP into `devices.json`. The watchdog plug (`PLUG_IP` / `PLUG_ID`) and any `VOLTA_FIXED_IPS` are left alone. `--no-discover` skips this. A rescan is at most every 45s while devices stay down.

`volta-checker` is that same poll as a systemd user service (`volta.py --log`). Every `VOLTA_LOG_INTERVAL_SEC` (default 600, ten minutes) it appends **one line** to `logs/volta-checker.log`. Every plug is on that line, separated by `|`:

```
2026-12-16 13:11:01 INFO SBB Router  221.0 V  13.2 W  0.114 A  switch=on | Pump Heater  229.6 V  0.0 W  0.000 A  switch=on | Cat House  220.0 V  0.0 W  0.000 A  switch=off
```

A plug that does not answer appears as `Name  unreachable  …` in its slot, and the line is logged as a warning. DHCP plugs that miss a poll are scanned and remapped the same way as the dashboard. The watchdog plug is not remapped.

```bash
systemctl --user enable --now volta-checker.service
tail -f logs/volta-checker.log
./volta-chart
```

`./volta-chart` draws that log in the same voltage chart as the live dashboard (Y = volts, one sub-column per plug). It shows the newest samples that fit the terminal. `-n 0` draws every sample, `-n N` uses N columns (min–max when a column covers more than one sample), `-t` keeps the last N samples.

## Logs

`logs/internet-checker.log` is one watchdog event per line (up, down, cycle, skip). `logs/volta-checker.log` is the combined sample line above.

Both files are reopened on the next write if you delete them. The services do not keep writing into a removed file. Each file is also trimmed to its tail once it passes 1 MB, by replacing the file so the open logger picks up the new one.

## Layout

```
internet-checker          helper CLI
refresh.sh                git pull and reinstall services
volta                     live telemetry
volta-chart               voltage chart from the volta-checker log
checker.py                watchdog
volta.py                  volta implementation
logfiles.py               log files that reopen after delete
ui.py                     terminal styling
config.env.example        template (no secrets)
systemd/internet-checker.service
systemd/volta-checker.service
```

Units under `~/.config/systemd/user/`: `internet-checker.service` → `checker.py loop`, `volta-checker.service` → `volta.py --log`. Both `Restart=always`. `./refresh.sh` copies those units again on each update.

## Security notes

- Local Tuya traffic is LAN-only; the **local key** is the credential that matters.
- Device id and LAN IP belong in `config.env` only; they are **not** enough to switch a plug from the internet without the local key.
- `chmod 600` on `config.env` and wizard dumps.

## License

[PolyForm Noncommercial License 1.0.0](LICENSE). You may use, copy, modify, and share this software for personal, hobby, educational, research, and other **noncommercial** purposes. You may **not** use it for commercial purposes. See `LICENSE` for the full terms.

## Contributing

**Forks are welcome. Direct contributions to this repository are not.**

- Do not open pull requests; they will not be merged.
- Issues, wiki, Projects, Discussions, and GitHub Actions are disabled.
- Only the owner can push or update `main`.
- Adapt your fork for your own plug/Pi; keep keys out of git.
