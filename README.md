# Internet checker

Watchdog on the Raspberry Pi that power-cycles the **sbb router** Tuya plug when WAN is down. Code lives in `~/internet-checker` on host `rpi`.

The plug sits on the **router power cable** (wall → plug → router). When the plug turns off, the LAN often dies too, so the Pi cannot reliably send “turn on” afterwards. The checker therefore sends **off + a firmware countdown** so the plug turns itself back on.

Only this device is used:

| | |
|---|---|
| Name | sbb router |
| IP | `192.168.0.240` (fixed) |
| Other Tuya devices on the LAN | ignored |

## Helper

All ops go through `~/internet-checker/internet-checker`:

```bash
ssh rpi
cd ~/internet-checker
./internet-checker status
```

| Command | What it does |
|---|---|
| `./internet-checker start` | Start the systemd user service |
| `./internet-checker stop` | Ask the loop to exit, then stop the service |
| `./internet-checker restart` | Restart the service (pick up `config.env` changes) |
| `./internet-checker force-restart` | `reset-failed` + restart (stuck unit) |
| `./internet-checker enable` / `disable` | Boot on/off (`systemd --user`, linger is enabled) |
| `./internet-checker status` | Config, internet, lock, cooldown, service |
| `./internet-checker log` | Follow `logs/checker.log` |
| `./internet-checker once` | One check; **skips** if another run holds the lock or cooldown is active |
| `./internet-checker force` | **Really** power-cycle the router now, then start cooldown |
| `./internet-checker simulate` | Dry-run: probes + plug read/write of the *current* switch state. Does **not** turn the plug off, does **not** set cooldown |
| `./internet-checker plug-status` | Raw Tuya DPS |
| `./internet-checker devices` | Names/IPs/IDs from `devices.json`; `./internet-checker devices --keys` includes local keys |
| `./internet-checker unlock` | Clear cooldown and fail counter |
| `./volta` | Live dashboard + voltage-over-time chart; refresh 10s until Ctrl-C (`--once`, `-n 5`) |

`force` vs `force-restart`: `force` cycles the **plug**. `force-restart` only restarts the **service**.

## Behaviour

1. Loop every `CHECK_INTERVAL_SEC` (default 30).
2. Probe `PROBE_HOSTS` (ICMP, then TCP 443). Any success = internet up.
3. Up → reset fail count, sleep, repeat.
4. Down → increment fail count. Need `FAILS_BEFORE_CYCLE` consecutive failures (default 2) before cycling, so one blip is ignored.
5. Cycle:
   - Take an exclusive flock so no overlapping run can talk to the plug.
   - Send DPS `countdown_1 = PLUG_OFF_SEC` and `switch_1 = false` in one command.
   - Wait `PLUG_OFF_SEC`, then best-effort `switch_1 = true` (often fails because the router is off — that is expected).
   - Write `state/block_until` = now + `PLUG_OFF_SEC` + `COOLDOWN_SEC` (default 30 + 300).
6. Until that timestamp, every `once` / loop tick **exits immediately**. After ~5 minutes the modem should be up; checks resume.

The lock is only held for a single invocation (including the 30s off window). After that, the **timestamp file** is what blocks the next 5 minutes even if the process dies or Wi-Fi drops.

## Config

Edit `config.env`, then `./internet-checker restart`. All intervals are seconds.

| Key | Default | Meaning |
|---|---|---|
| `CHECK_INTERVAL_SEC` | 30 | Time between probes |
| `PLUG_OFF_SEC` | 30 | How long the plug stays off (device countdown) |
| `COOLDOWN_SEC` | 300 | Skip checks after a cycle (modem boot) |
| `FAILS_BEFORE_CYCLE` | 2 | Consecutive downs required |
| `PLUG_IP` / `PLUG_ID` / `PLUG_KEY` / `PLUG_VERSION` | sbb router | Local Tuya credentials |
| `PLUG_SWITCH_DPS` / `PLUG_COUNTDOWN_DPS` | 1 / 9 | Confirmed for this socket |
| `PROBE_HOSTS` | `1.1.1.1,8.8.8.8` | WAN targets |
| `PROBE_TIMEOUT_SEC` | 2 | Per-host timeout |

`PLUG_KEY` is the Smart Life **local key**, not the Tuya Access Secret. If you re-pair the plug, the key changes: from this folder run `.venv/bin/python -m tinytuya wizard` (region `eu`) and update `PLUG_KEY`.

Do not commit or paste keys. `config.env`, `tinytuya.json`, and wizard dumps are gitignored. Copy `config.env.example` → `config.env`. Keep those files mode `600` on the Pi.

## Layout

```
~/internet-checker/
  internet-checker   helper CLI
  volta              live plug power / voltage
  ui.py              terminal colors
  checker.py         check / cycle / simulate
  config.env         intervals + plug
  systemd/           user unit (copied to ~/.config/systemd/user/)
  logs/checker.log
  state/             lock, block_until, fail_count
  .venv/             tinytuya
```

Service unit: `~/.config/systemd/user/internet-checker.service`  
Runs: `checker.py loop` with `Restart=always`.

## Safe testing

```bash
./internet-checker simulate      # should report plug reachable, switch unchanged
./internet-checker once          # with WAN up, prints "up"
./internet-checker status
```

`./internet-checker force` **will** cut power to the ISP router for `PLUG_OFF_SEC`. Use it only when you mean to bounce the modem.

## Local key (if it breaks)

1. [iot.tuya.com](https://iot.tuya.com) project **home-test**, data centre Central Europe (`eu`).
2. **Service API**: IoT Core + Authorization subscribed.
3. **Devices → Link Tuya App Account** (owner Smart Life account).
4. `cd ~/internet-checker && .venv/bin/python -m tinytuya wizard`
5. Copy `"key"` for **SBB Router** into `PLUG_KEY`, then `./internet-checker restart` and `./internet-checker simulate`.
