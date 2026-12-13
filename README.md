# Internet checker

Small Raspberry Pi watchdog that **power-cycles an ISP router** through a Tuya smart plug when WAN is down, plus **`volta`**: a live terminal dashboard for plug voltage and power.

Fork it, copy `config.env.example` → `config.env`, and point it at your own Tuya plug. **Pull requests and issues are not accepted** (see [Contributing](#contributing)).

Licensed under [PolyForm Noncommercial 1.0.0](LICENSE): free to use, fork, and modify for **noncommercial** purposes (personal, hobby, education, charity, research). **Commercial use is not allowed.**

## Why the plug uses a countdown

The Tuya plug sits on the **router power cable** (wall → plug → router). When the plug turns off, the LAN/Wi-Fi AP usually dies with the router, so the Pi often **cannot** send “turn on” over the LAN.

The cycle therefore sends, in one local command:

- `switch_1 = false` (cut power now)
- `countdown_1 = PLUG_OFF_SEC` (plug firmware turns itself **on** after that many seconds)

A best-effort ON from the Pi still runs after the wait; it is expected to fail while the router is booting.

## Architecture

One **systemd user** service (`checker.py loop`) probes the internet on an interval. Overlapping work is blocked in two layers:

1. **`fcntl.flock`** on `state/run.lock` (`LOCK_EX | LOCK_NB`). A second `once` / `force` / loop tick **exits immediately** while a check or cycle is in progress (including the off window).
2. **`state/block_until`** after a successful cycle: `now + PLUG_OFF_SEC + COOLDOWN_SEC`. Later ticks take the lock, see remaining cooldown, and skip. This survives process death and Wi-Fi drop; the flock is not held for the whole modem boot.

Two consecutive failed probes (`FAILS_BEFORE_CYCLE`) are required before a cycle so a single ICMP blip does not bounce the router.

`volta` is **read-only** telemetry. It does not take the watchdog lock and does not switch plugs.

```
checker.py loop ── every CHECK_INTERVAL_SEC
       │
       ├─ internet up → reset fail count
       ├─ internet down → increment fails
       └─ fails ≥ N → flock → Tuya off+countdown → block_until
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
systemctl --user daemon-reload
systemctl --user enable --now internet-checker.service
./internet-checker status
./internet-checker simulate
```

Helper CLI: `./internet-checker` (colors; `NO_COLOR` / non-TTY supported).

## Configuration

Copy `config.env.example` → `config.env`. All intervals are **seconds**. Reloaded every loop tick (or `./internet-checker restart`).

| Key | Default | Meaning |
|---|---|---|
| `CHECK_INTERVAL_SEC` | 30 | Time between WAN probes |
| `PLUG_OFF_SEC` | 30 | Plug stays off (device-side countdown) |
| `COOLDOWN_SEC` | 300 | Skip checks after a cycle (modem boot) |
| `FAILS_BEFORE_CYCLE` | 2 | Consecutive downs before cycling |
| `PLUG_NAME` / `PLUG_IP` / `PLUG_ID` / `PLUG_KEY` / `PLUG_VERSION` | `someDevice` / `someIp` / `someDeviceId` | Your plug (from TinyTuya scan/wizard) |
| `PLUG_SWITCH_DPS` / `PLUG_COUNTDOWN_DPS` | 1 / 9 | DPS ids (`switch_1`, `countdown_1`) |
| `PROBE_HOSTS` | `1.1.1.1,8.8.8.8` | WAN is up if **any** host answers ICMP or TCP/443 |
| `PROBE_TIMEOUT_SEC` | 2 | Per-host timeout |

**Never commit `config.env`.** The local key, TinyTuya cloud credentials (`tinytuya.json`), and wizard dumps (`devices.json`, `tuya-raw.json`, `snapshot.json`) are gitignored.

### Local key

`PLUG_KEY` is the Smart Life **local key**, not the Tuya IoT Access Secret.

1. Pair the plug on the **owner** Smart Life account (not a guest).
2. Create a Tuya IoT [cloud project](https://iot.tuya.com) (Smart Home, data centre matching the app — often **Central Europe** / TinyTuya region `eu`).
3. Subscribe **IoT Core** + **Authorization**. Link the app: **Devices → Link Tuya App Account**.
4. From this directory: `.venv/bin/python -m tinytuya wizard -nocolor -yes` (reuses `tinytuya.json` after the first run).
5. Copy `"key"` for your plug into `PLUG_KEY`. Re-pair resets the key.

## CLI

| Command | What it does |
|---|---|
| `./internet-checker start` / `stop` / `restart` | systemd user service |
| `./internet-checker force-restart` | `reset-failed` + restart (not the plug) |
| `./internet-checker enable` / `disable` | start on boot |
| `./internet-checker status` | config, lock, cooldown, WAN, service |
| `./internet-checker log` | follow `logs/checker.log` |
| `./internet-checker once` | one check; skips if lock or cooldown |
| `./internet-checker force` | **real** router power-cycle + cooldown |
| `./internet-checker simulate` | dry-run: probes + write **current** switch only |
| `./internet-checker plug-status` | live DPS |
| `./internet-checker devices` | `devices.json` (`--keys` prints local keys) |
| `./internet-checker unlock` | clear cooldown / fail count |
| `./volta` | live power/voltage dashboard (10s refresh, Ctrl-C) |
| `./volta --once` / `./volta -n 5` | one snapshot / 5s interval |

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

## Layout

```
internet-checker          helper CLI
volta                     live telemetry
checker.py                watchdog
volta.py                  volta implementation
ui.py                     terminal styling
config.env.example        template (no secrets)
systemd/internet-checker.service
```

Unit: `~/.config/systemd/user/internet-checker.service` → `checker.py loop`, `Restart=always`.

## Security notes

- Local Tuya traffic is LAN-only; the **local key** is the credential that matters.
- Device id and RFC1918 IP in `config.env.example` identify this household’s plug; they are **not** enough to switch it from the internet.
- `chmod 600` on `config.env` and wizard dumps.

## License

[PolyForm Noncommercial License 1.0.0](LICENSE). You may use, copy, modify, and share this software for personal, hobby, educational, research, and other **noncommercial** purposes. You may **not** use it for commercial purposes. See `LICENSE` for the full terms.

## Contributing

**Forks are welcome. Direct contributions to this repository are not.**

- Do not open pull requests; they will not be merged.
- Issues, wiki, Projects, Discussions, and GitHub Actions are disabled.
- Only the owner can push or update `main`.
- Adapt your fork for your own plug/Pi; keep keys out of git.
