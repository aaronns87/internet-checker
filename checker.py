#!/usr/bin/env python3
"""Internet watchdog: power-cycle a Tuya plug when WAN is down."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import ui

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.env"
DEVICES_PATH = ROOT / "devices.json"
STATE_DIR = ROOT / "state"
LOG_DIR = ROOT / "logs"
LOCK_PATH = STATE_DIR / "run.lock"
BLOCK_UNTIL_PATH = STATE_DIR / "block_until"
FAILS_PATH = STATE_DIR / "fail_count"
LAST_PATH = STATE_DIR / "last"
STOP_PATH = STATE_DIR / "stop"
PLUG_OFFLINE_PATH = STATE_DIR / "plug_offline"
# After a cancelled unsafe countdown, wait before trying again.
CYCLE_REJECT_BACKOFF_SEC = 120

log = logging.getLogger("internet-checker")


def load_config(path: Path = CONFIG_PATH) -> dict[str, str]:
    cfg: dict[str, str] = {}
    if not path.exists():
        raise SystemExit(f"Missing config: {path}")
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        cfg[key.strip()] = value.strip()
    return cfg


def cfg_int(cfg: dict[str, str], key: str, default: int) -> int:
    try:
        return int(cfg.get(key, default))
    except ValueError:
        return default


def setup_logging(*, console: bool = False) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    fh = logging.FileHandler(LOG_DIR / "checker.log")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if console:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    trim_log(LOG_DIR / "checker.log")


def trim_log(path: Path, max_bytes: int = 1_000_000) -> None:
    try:
        if path.stat().st_size <= max_bytes:
            return
        data = path.read_bytes()[-max_bytes // 2 :]
        path.write_bytes(data)
    except OSError:
        pass


def now() -> float:
    return time.time()


def read_float(path: Path, default: float = 0.0) -> float:
    try:
        return float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return default


def write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


def block_remaining() -> float:
    return max(0.0, read_float(BLOCK_UNTIL_PATH) - now())


def set_block(seconds: float) -> None:
    until = now() + seconds
    write_text(BLOCK_UNTIL_PATH, f"{until:.3f}\n")


def clear_block() -> None:
    BLOCK_UNTIL_PATH.unlink(missing_ok=True)
    FAILS_PATH.unlink(missing_ok=True)
    PLUG_OFFLINE_PATH.unlink(missing_ok=True)


def internet_up(cfg: dict[str, str]) -> bool:
    timeout = cfg_int(cfg, "PROBE_TIMEOUT_SEC", 2)
    hosts = [h.strip() for h in cfg.get("PROBE_HOSTS", "1.1.1.1").split(",") if h.strip()]
    for host in hosts:
        if ping_host(host, timeout) or tcp_probe(host, 443, timeout):
            return True
    return False


def ping_host(host: str, timeout: int) -> bool:
    try:
        r = subprocess.run(
            ["ping", "-c", "1", "-W", str(timeout), host],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return r.returncode == 0
    except OSError:
        return False


def tcp_probe(host: str, port: int, timeout: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def plug_device(cfg: dict[str, str]):
    import tinytuya

    key = cfg.get("PLUG_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "PLUG_KEY is empty in config.env. Get the local key via "
            "`python -m tinytuya wizard` (Tuya IoT) or a Smart Life local-key tool, "
            "then paste it into config.env."
        )
    version = float(cfg.get("PLUG_VERSION", "3.3") or "3.3")
    d = tinytuya.OutletDevice(
        cfg["PLUG_ID"].strip(),
        cfg["PLUG_IP"].strip(),
        key,
        version=version,
    )
    d.set_socketTimeout(5)
    d.set_socketRetryLimit(2)
    return d


class PlugOffline(RuntimeError):
    """LAN status/command failed, so no power-cycle write was confirmed."""


class CycleRejected(RuntimeError):
    """Plug armed a turn-off countdown. It was cancelled; relay left on."""


def cycle_verdict(switch_on: bool | None, countdown: int | None) -> str:
    """Decide from a status read taken after an off+countdown command.

    countdown_1 is relative to the relay: on → turn off later, off → turn on later.
    A countdown while the relay is still on will cut the router and leave it off.
    """
    if switch_on is None:
        return "unknown"
    remaining = countdown or 0
    if not switch_on and remaining > 0:
        return "armed"
    if switch_on and remaining > 0:
        return "cancel"
    if not switch_on:
        return "arm"
    return "rejected"


def _command_error(result) -> str | None:
    if isinstance(result, dict) and result.get("Error"):
        return str(result.get("Error"))
    return None


def _as_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _switch_countdown(status, switch_dps: int, countdown_dps: int) -> tuple[bool | None, int | None]:
    dps = _dps_map(status)
    if not dps:
        return None, None
    raw_switch = dps.get(str(switch_dps), dps.get(switch_dps))
    raw_countdown = dps.get(str(countdown_dps), dps.get(countdown_dps))
    switch_on = None if raw_switch is None else bool(raw_switch)
    return switch_on, _as_int(raw_countdown)


def _read_plug(device, switch_dps: int, countdown_dps: int) -> tuple[bool | None, int | None]:
    try:
        status = device.status()
    except Exception as exc:  # noqa: BLE001
        raise PlugOffline(str(exc)) from exc
    err = _command_error(status)
    if err:
        raise PlugOffline(err)
    return _switch_countdown(status, switch_dps, countdown_dps)


def _cancel_turn_off(device, switch_dps: int, countdown_dps: int) -> None:
    """Clear a countdown that would turn the relay off, and hold the relay on."""
    cleared = device.set_value(countdown_dps, 0)
    log.info("Cancel countdown result: %s", cleared)
    held = device.set_status(True, switch_dps)
    log.info("Hold switch ON result: %s", held)
    switch_on, countdown = _read_plug(device, switch_dps, countdown_dps)
    if switch_on is not True or (countdown or 0) > 0:
        raise CycleRejected(
            f"turn-off countdown still armed after cancel (switch={switch_on}, countdown={countdown})"
        )


def _wait_off_window(seconds: float) -> None:
    deadline = now() + seconds
    while now() < deadline:
        if STOP_PATH.exists():
            log.warning("Stop requested while waiting for plug-off window")
            return
        time.sleep(min(2.0, max(0.0, deadline - now())))


def _best_effort_on(device, switch_dps: int) -> None:
    try:
        on = device.set_status(True, switch_dps)
        log.info("Best-effort plug ON result: %s", on)
    except Exception as exc:  # noqa: BLE001
        log.info("Could not send ON (expected if router/LAN is down): %s", exc)


def cycle_plug(cfg: dict[str, str]) -> str:
    """Power-cycle the router. Returns 'cycled' or 'turned-on'.

    The countdown is sent after the switch in the same command so the timer is
    'turn on', not 'turn off'. If the plug only accepts the countdown, that
    timer is cancelled before it can open the relay.
    """
    off_sec = cfg_int(cfg, "PLUG_OFF_SEC", 30)
    switch_dps = cfg_int(cfg, "PLUG_SWITCH_DPS", 1)
    countdown_dps = cfg_int(cfg, "PLUG_COUNTDOWN_DPS", 9)
    device = plug_device(cfg)
    device.set_socketTimeout(3)
    device.set_socketRetryLimit(1)
    switch_on, _countdown = _read_plug(device, switch_dps, countdown_dps)
    if switch_on is None:
        raise PlugOffline("switch DPS missing")
    if not switch_on:
        log.warning("Relay already off; turning it on and clearing countdown")
        turned_on = device.set_status(True, switch_dps)
        log.info("Relay ON result: %s", turned_on)
        if _command_error(turned_on):
            raise PlugOffline(_command_error(turned_on) or "relay on failed")
        cleared = device.set_value(countdown_dps, 0)
        log.info("Clear countdown result: %s", cleared)
        return "turned-on"

    # Switch first. Countdown is evaluated against the relay state, so it has
    # to follow the off — otherwise it schedules a turn-off and nothing turns
    # the router back on once the AP is dead.
    payload = {str(switch_dps): False, str(countdown_dps): int(off_sec)}
    log.info(
        "Cycling plug %s (%s): %s",
        cfg.get("PLUG_IP"),
        cfg.get("PLUG_ID"),
        payload,
    )
    result = device.set_multiple_values(payload)
    log.info("Plug off+countdown result: %s", result)
    err = _command_error(result)
    if err:
        if "Network" in err or "Unreachable" in err:
            raise PlugOffline(err)
        raise RuntimeError(f"plug command failed: {result}")

    ack_on, ack_countdown = _switch_countdown(result, switch_dps, countdown_dps)
    if cycle_verdict(ack_on, ack_countdown) == "armed":
        log.info("Plug accepted relay off with turn-on countdown %ss", ack_countdown)
        _wait_off_window(off_sec + 5)
        _best_effort_on(device, switch_dps)
        return "cycled"

    # A countdown-only ack leaves the relay on and turns it off later. Confirm
    # and cancel that before the timer fires.
    last_offline: PlugOffline | None = None
    for _ in range(4):
        try:
            switch_on, countdown = _read_plug(device, switch_dps, countdown_dps)
        except PlugOffline as exc:
            last_offline = exc
            time.sleep(0.25)
            continue
        verdict = cycle_verdict(switch_on, countdown)
        if verdict == "armed":
            log.info("Relay off with turn-on countdown %ss", countdown)
            _wait_off_window(off_sec + 5)
            _best_effort_on(device, switch_dps)
            return "cycled"
        if verdict == "cancel":
            log.error(
                "Plug left the relay on and armed a %ss turn-off countdown; cancelling",
                countdown,
            )
            _cancel_turn_off(device, switch_dps, countdown_dps)
            raise CycleRejected("countdown would turn the router off and leave it off; cancelled")
        if verdict == "arm":
            log.error("Relay is off with no turn-on countdown; arming %ss", off_sec)
            armed = device.set_value(countdown_dps, int(off_sec))
            log.info("Arm turn-on result: %s", armed)
            if _command_error(armed):
                _best_effort_on(device, switch_dps)
                raise RuntimeError(f"relay off without turn-on timer: {armed}")
            continue
        raise RuntimeError(f"plug ignored cycle command: {result}")
    log.error(
        "No status after cycle command (%s); clearing countdown and holding the relay on",
        last_offline,
    )
    try:
        device.set_value(countdown_dps, 0)
        device.set_status(True, switch_dps)
    except Exception as exc:  # noqa: BLE001
        log.info("Could not clear countdown after a lost status read: %s", exc)
    raise PlugOffline(str(last_offline) if last_offline else "no status after cycle command")


def acquire_lock():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def _plug_reachable(cfg: dict[str, str]) -> bool:
    try:
        device = plug_device(cfg)
        device.set_socketTimeout(3)
        device.set_socketRetryLimit(1)
        switch_on, _countdown = _read_plug(
            device,
            cfg_int(cfg, "PLUG_SWITCH_DPS", 1),
            cfg_int(cfg, "PLUG_COUNTDOWN_DPS", 9),
        )
    except Exception:  # noqa: BLE001
        return False
    return switch_on is not None


def lock_is_held() -> bool:
    fh = acquire_lock()
    if fh is None:
        return True
    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    fh.close()
    return False


def run_check(cfg: dict[str, str], force: bool = False) -> str:
    lock = acquire_lock()
    if lock is None:
        msg = "skip: another checker run holds the lock"
        log.info(msg)
        return msg
    try:
        remaining = block_remaining()
        if remaining > 0 and not force:
            msg = f"skip: cooldown {remaining:.0f}s left"
            log.info(msg)
            return msg

        if not force:
            up = internet_up(cfg)
            if up:
                write_text(FAILS_PATH, "0\n")
                write_text(LAST_PATH, f"{now():.3f} up\n")
                PLUG_OFFLINE_PATH.unlink(missing_ok=True)
                log.info("Internet up")
                return "up"
            fails = int(read_float(FAILS_PATH, 0)) + 1
            write_text(FAILS_PATH, f"{fails}\n")
            write_text(LAST_PATH, f"{now():.3f} down fail={fails}\n")
            needed = cfg_int(cfg, "FAILS_BEFORE_CYCLE", 2)
            if fails < needed:
                msg = f"Internet down ({fails}/{needed}); waiting before cycle"
                log.warning(msg)
                return msg
        else:
            log.warning("Forced plug cycle")

        off_sec = cfg_int(cfg, "PLUG_OFF_SEC", 30)
        cool = cfg_int(cfg, "COOLDOWN_SEC", 300)
        if PLUG_OFFLINE_PATH.exists() and not force:
            if not _plug_reachable(cfg):
                msg = "skip: plug offline, not sending a cycle"
                log.warning(msg)
                write_text(LAST_PATH, f"{now():.3f} plug-offline\n")
                return msg
            PLUG_OFFLINE_PATH.unlink(missing_ok=True)
            write_text(FAILS_PATH, "0\n")
            set_block(cool)
            msg = f"plug back on LAN; waiting {cool}s for the router to boot"
            log.warning(msg)
            write_text(LAST_PATH, f"{now():.3f} plug-recovered\n")
            return msg

        write_text(LAST_PATH, f"{now():.3f} cycling\n")
        try:
            outcome = cycle_plug(cfg)
        except PlugOffline as exc:
            log.warning("Plug unreachable (%s); not power-cycling", exc)
            write_text(PLUG_OFFLINE_PATH, f"{now():.3f}\n")
            write_text(LAST_PATH, f"{now():.3f} plug-offline\n")
            return "plug-offline"
        except CycleRejected as exc:
            log.error("Unsafe countdown cancelled: %s", exc)
            set_block(CYCLE_REJECT_BACKOFF_SEC)
            write_text(LAST_PATH, f"{now():.3f} cycle-rejected\n")
            return "cycle-rejected"
        except Exception:
            log.exception("Plug cycle failed")
            write_text(LAST_PATH, f"{now():.3f} cycle-failed\n")
            return "cycle-failed"
        write_text(FAILS_PATH, "0\n")
        if outcome == "turned-on":
            set_block(cool)
            log.info("Relay was off; turned on. Checks blocked for %ss", cool)
            write_text(LAST_PATH, f"{now():.3f} plug-recovered\n")
            return "plug-recovered"
        set_block(off_sec + cool)
        log.info("Cycle started; checks blocked for %ss", off_sec + cool)
        return "cycled"
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def cmd_loop(cfg: dict[str, str]) -> int:
    STOP_PATH.unlink(missing_ok=True)
    interval = cfg_int(cfg, "CHECK_INTERVAL_SEC", 30)
    log.info("Loop started, interval %ss", interval)
    while True:
        if STOP_PATH.exists():
            STOP_PATH.unlink(missing_ok=True)
            log.info("Stop file seen; exiting loop")
            return 0
        cfg = load_config()
        interval = cfg_int(cfg, "CHECK_INTERVAL_SEC", 30)
        run_check(cfg, force=False)
        for _ in range(interval):
            if STOP_PATH.exists():
                STOP_PATH.unlink(missing_ok=True)
                log.info("Stop file seen; exiting loop")
                return 0
            time.sleep(1)


def _format_last(raw: str) -> str:
    parts = raw.split(None, 1)
    try:
        ts = float(parts[0])
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        rest = parts[1] if len(parts) > 1 else ""
        return f"{when}  {rest}".rstrip()
    except ValueError:
        return raw


def cmd_status(cfg: dict[str, str]) -> int:
    remaining = block_remaining()
    last_raw = LAST_PATH.read_text(encoding="utf-8").strip() if LAST_PATH.exists() else ""
    fails = int(read_float(FAILS_PATH, 0))
    key_ok = bool(cfg.get("PLUG_KEY", "").strip())
    needed = cfg_int(cfg, "FAILS_BEFORE_CYCLE", 2)
    ui.header("internet-checker", "status")
    ui.section("Plug")
    ui.kv("name", cfg.get("PLUG_NAME") or "—")
    ui.kv("ip", cfg.get("PLUG_IP") or "—")
    ui.kv("id", cfg.get("PLUG_ID") or "—")
    ui.kv("version", cfg.get("PLUG_VERSION") or "—")
    ui.kv("local key", ui.ok("set") if key_ok else ui.fail("missing"))
    ui.section("Intervals")
    ui.kv("check", f"{cfg_int(cfg, 'CHECK_INTERVAL_SEC', 30)}s")
    ui.kv("plug off", f"{cfg_int(cfg, 'PLUG_OFF_SEC', 60)}s")
    ui.kv("cooldown", f"{cfg_int(cfg, 'COOLDOWN_SEC', 300)}s")
    ui.kv("fails need", str(needed))
    ui.section("State")
    ui.kv("fail count", f"{fails}/{needed}")
    if remaining > 0:
        ui.kv("cooldown", ui.warn(f"{remaining:.0f}s left"))
    else:
        ui.kv("cooldown", ui.ok("clear"))
    ui.kv("lock", ui.warn("held") if lock_is_held() else ui.dim("free"))
    ui.kv("stop flag", ui.warn("set") if STOP_PATH.exists() else ui.dim("no"))
    ui.kv("plug offline", ui.warn("yes") if PLUG_OFFLINE_PATH.exists() else ui.dim("no"))
    ui.kv("last", _format_last(last_raw) if last_raw else ui.dim("none"))
    ui.section("Internet")
    try:
        up = internet_up(cfg)
        ui.kv("now", ui.ok("UP") if up else ui.fail("DOWN"))
    except Exception as exc:  # noqa: BLE001
        ui.kv("now", ui.fail(f"error ({exc})"))
    print()
    return 0


def load_devices_file(path: Path = DEVICES_PATH) -> list[dict]:
    if not path.exists():
        raise SystemExit(f"Missing {path} — run: .venv/bin/python -m tinytuya wizard")
    import json

    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("devices", data.get("result", []))
    if not isinstance(data, list):
        raise SystemExit(f"Unexpected devices.json format in {path}")
    return [d for d in data if isinstance(d, dict)]


def cmd_devices(cfg: dict[str, str], show_keys: bool = False) -> int:
    devices = load_devices_file()
    target_id = (cfg.get("PLUG_ID") or "").strip()
    target_ip = (cfg.get("PLUG_IP") or "").strip()
    ui.header("Tuya devices", str(DEVICES_PATH))
    print(ui.dim(f"  {len(devices)} in cloud dump"))
    for dev in devices:
        name = dev.get("name") or "(unnamed)"
        did = str(dev.get("id") or "")
        ip = str(dev.get("ip") or "")
        is_target = did == target_id or (bool(ip) and ip == target_ip)
        print()
        title = ui.bold(name)
        if is_target:
            title += "  " + ui.magenta("watchdog")
        print(f"  {title}")
        ui.kv("id", did or ui.dim("—"))
        ui.kv("ip", ip or ui.dim("offline / no LAN IP"))
        ui.kv("version", str(dev.get("version") or ui.dim("—")))
        ui.kv("mac", str(dev.get("mac") or ui.dim("—")))
        product = " ".join(
            p for p in (dev.get("product_name"), dev.get("model"), f"({dev.get('category')})" if dev.get("category") else "") if p
        )
        ui.kv("product", product or ui.dim("—"))
        key = str(dev.get("key") or "")
        if show_keys:
            ui.kv("key", key or ui.fail("missing"))
        else:
            ui.kv("key", ui.ok("set") if key else ui.fail("missing"))
        mapping = dev.get("mapping") or {}
        if isinstance(mapping, dict) and mapping:
            bits = []
            for dps, meta in mapping.items():
                if isinstance(meta, dict):
                    bits.append(f"{dps}:{meta.get('code') or '?'}")
                else:
                    bits.append(str(dps))
            ui.kv("dps", ui.dim(", ".join(bits)))
    print()
    return 0


def cmd_probe_plug(cfg: dict[str, str]) -> int:
    ui.header("plug-status", f"{cfg.get('PLUG_NAME')}  {cfg.get('PLUG_IP')}")
    d = plug_device(cfg)
    status = d.status()
    if isinstance(status, dict) and status.get("Error"):
        ui.error(str(status))
        return 1
    _print_dps(status)
    print()
    ui.note(str(status))
    print()
    return 0


def _print_dps(status) -> None:
    dps = _dps_map(status)
    if not dps:
        ui.caution("no DPS in status")
        return
    labels = {
        "1": "switch",
        "9": "countdown",
        "17": "energy",
        "18": "current",
        "19": "power",
        "20": "voltage",
    }
    ui.section("Live DPS")
    for key in sorted(dps, key=lambda x: int(x) if str(x).isdigit() else 0):
        val = dps[key]
        sk = str(key)
        label = labels.get(sk, f"dps {sk}")
        shown = val
        if sk == "1":
            shown = ui.badge_on() if val else ui.badge_off()
        elif sk == "9":
            shown = f"{val}s"
        elif sk == "18":
            shown = f"{val} mA"
        elif sk == "19":
            shown = f"{float(val) / 10:.1f} W"
        elif sk == "20":
            shown = f"{float(val) / 10:.1f} V"
        ui.kv(f"{sk} {label}", str(shown))


def _dps_map(status) -> dict:
    if not isinstance(status, dict):
        return {}
    inner = status.get("dps")
    if isinstance(inner, dict) and "dps" in inner:
        inner = inner["dps"]
    return inner if isinstance(inner, dict) else {}


def cmd_simulate(cfg: dict[str, str]) -> int:
    """Reachability + control-plane check. Never turns the plug off or starts cooldown."""
    ok = True
    off_sec = cfg_int(cfg, "PLUG_OFF_SEC", 30)
    cool = cfg_int(cfg, "COOLDOWN_SEC", 300)
    switch_dps = str(cfg_int(cfg, "PLUG_SWITCH_DPS", 1))
    countdown_dps = str(cfg_int(cfg, "PLUG_COUNTDOWN_DPS", 9))
    needed = cfg_int(cfg, "FAILS_BEFORE_CYCLE", 2)

    ui.header("simulate", "dry run · no power cycle · no cooldown")
    ui.kv("plug", f"{cfg.get('PLUG_NAME')}  {cfg.get('PLUG_IP')}  v{cfg.get('PLUG_VERSION')}")
    ui.kv("id", cfg.get("PLUG_ID") or "—")
    ui.kv("timing", f"check {cfg_int(cfg, 'CHECK_INTERVAL_SEC', 30)}s · off {off_sec}s · cool {cool}s · fails {needed}")

    ui.section("Internet probes")
    timeout = cfg_int(cfg, "PROBE_TIMEOUT_SEC", 2)
    hosts = [h.strip() for h in cfg.get("PROBE_HOSTS", "1.1.1.1").split(",") if h.strip()]
    any_up = False
    for host in hosts:
        ping_ok = ping_host(host, timeout)
        tcp_ok = tcp_probe(host, 443, timeout)
        detail = f"ping {ui.ok() if ping_ok else ui.fail()}   tcp/443 {ui.ok() if tcp_ok else ui.fail()}"
        ui.row_ok(host, detail, ping_ok or tcp_ok)
        any_up = any_up or ping_ok or tcp_ok
    ui.kv("result", ui.ok("UP") if any_up else ui.fail("DOWN"))

    remaining = block_remaining()
    held = lock_is_held()
    ui.section("Watchdog (unchanged)")
    ui.kv("lock", ui.warn("held") if held else ui.dim("free"))
    ui.kv("cooldown", ui.warn(f"{remaining:.0f}s left") if remaining > 0 else ui.ok("clear"))
    ui.kv("fails", str(int(read_float(FAILS_PATH, 0))))
    if remaining > 0:
        ui.note("once → skip (cooldown)")
    elif held:
        ui.note("once → skip (lock)")
    elif any_up:
        ui.note("once → record UP, no cycle")
    else:
        ui.note(f"once → increment fails; cycle after {needed} downs")
    ui.note("force → cycle plug regardless of internet")

    ui.section("Would send (not sent)")
    ui.note(f"dps {switch_dps} = False     relay off first")
    ui.note(f"dps {countdown_dps} = {off_sec}   turn ON after {off_sec}s (relay is already off)")
    ui.note("if relay stays on with a countdown → cancel it, do not leave a turn-off timer")
    ui.note(f"wait {off_sec}s, best-effort dps {switch_dps} = True")
    ui.note(f"block checks for {off_sec + cool}s")

    ui.section("Plug control check")
    try:
        d = plug_device(cfg)
        status = d.status()
        if isinstance(status, dict) and status.get("Error"):
            ui.error(f"status error: {status}")
            return 1
        dps = _dps_map(status)
        switch_now = dps.get(switch_dps, dps.get(str(switch_dps)))
        _print_dps(status)
        if switch_now is None:
            ui.error("switch DPS missing from status")
            return 1
        ui.note(f"writing current switch {switch_now} (no state change intended)")
        write_result = d.set_status(bool(switch_now), int(switch_dps))
        if isinstance(write_result, dict) and write_result.get("Error"):
            ui.error(f"write rejected: {write_result}")
            return 1
        again = d.status()
        dps2 = _dps_map(again)
        switch_after = dps2.get(switch_dps, dps2.get(str(switch_dps)))
        if switch_after != switch_now:
            ui.caution(f"switch changed {switch_now} → {switch_after}; left as-is")
            ok = False
        else:
            ui.success("plug reachable, commands accepted, switch unchanged")
    except Exception as exc:  # noqa: BLE001
        ui.error(str(exc))
        return 1

    print()
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="WAN watchdog for Tuya plug")
    parser.add_argument(
        "command",
        nargs="?",
        default="once",
        choices=["once", "loop", "force", "status", "unlock", "stop", "plug-status", "simulate", "devices"],
    )
    parser.add_argument(
        "--keys",
        action="store_true",
        help="include local keys when listing devices.json",
    )
    args = parser.parse_args()
    setup_logging(console=(args.command == "loop"))
    cfg = load_config()

    if args.command == "once":
        return _print_check_result(run_check(cfg, force=False), forced=False)
    if args.command == "loop":
        return cmd_loop(cfg)
    if args.command == "force":
        ui.caution("this will power-cycle the ISP router")
        return _print_check_result(run_check(cfg, force=True), forced=True)
    if args.command == "status":
        return cmd_status(cfg)
    if args.command == "unlock":
        clear_block()
        STOP_PATH.unlink(missing_ok=True)
        log.info("Cleared cooldown and stop flag")
        ui.success("cooldown and stop flag cleared")
        return 0
    if args.command == "stop":
        write_text(STOP_PATH, "1\n")
        ui.note("stop requested")
        return 0
    if args.command == "plug-status":
        return cmd_probe_plug(cfg)
    if args.command == "simulate":
        return cmd_simulate(cfg)
    if args.command == "devices":
        return cmd_devices(cfg, show_keys=args.keys)
    return 1


def _print_check_result(result: str, *, forced: bool) -> int:
    title = "force" if forced else "once"
    ui.header(title, "internet check")
    if result == "up":
        ui.success("internet UP")
        return 0
    if result.startswith("skip:"):
        ui.caution(result)
        return 0
    if "waiting before cycle" in result:
        ui.caution(result)
        return 0
    if result == "cycled":
        ui.caution("plug cycle started · checks blocked for off + cooldown")
        return 0
    if result == "plug-offline" or result.startswith("skip: plug offline"):
        ui.caution("plug offline · no power command sent")
        return 0
    if result == "plug-recovered" or "waiting" in result and "boot" in result:
        ui.caution(result if result != "plug-recovered" else "plug back · waiting for router boot")
        return 0
    if result == "cycle-rejected":
        ui.error("turn-off countdown cancelled · plug left on")
        return 1
    if result == "cycle-failed":
        ui.error("plug cycle failed · see logs/checker.log")
        return 1
    ui.note(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
