#!/usr/bin/env python3
"""Read live power/voltage telemetry from Tuya smart plugs."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import ui

ROOT = Path(__file__).resolve().parent
DEVICES_PATH = ROOT / "devices.json"
CONFIG_PATH = ROOT / "config.env"
DISCOVER_COOLDOWN_SEC = 45

POWER_CODES = ("cur_power",)
VOLT_CODES = ("cur_voltage",)
CURR_CODES = ("cur_current",)
ENERGY_CODES = ("add_ele", "cur_energy")
SWITCH_CODES = ("switch_1", "switch")
COUNT_CODES = ("countdown_1", "countdown")


def load_devices() -> list[dict]:
    if not DEVICES_PATH.exists():
        raise SystemExit(f"Missing {DEVICES_PATH} — run tinytuya wizard first")
    data = json.loads(DEVICES_PATH.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("devices", data.get("result", []))
    if not isinstance(data, list):
        raise SystemExit("Unexpected devices.json format")
    plugs = []
    for dev in data:
        if not isinstance(dev, dict):
            continue
        mapping = dev.get("mapping") or {}
        if not isinstance(mapping, dict):
            continue
        if find_dps(mapping, POWER_CODES) and find_dps(mapping, VOLT_CODES):
            plugs.append(dev)
        elif dev.get("category") == "cz":
            plugs.append(dev)
    return plugs


def load_config_optional() -> dict[str, str]:
    cfg: dict[str, str] = {}
    if not CONFIG_PATH.exists():
        return cfg
    for raw in CONFIG_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        cfg[key.strip()] = value.strip()
    return cfg


def fixed_ips(cfg: dict[str, str]) -> set[str]:
    ips: set[str] = set()
    plug = (cfg.get("PLUG_IP") or "").strip()
    if plug and plug not in ("someIp",):
        ips.add(plug)
    extra = cfg.get("VOLTA_FIXED_IPS") or ""
    for part in extra.split(","):
        p = part.strip()
        if p:
            ips.add(p)
    return ips


def is_fixed_device(dev: dict, reserved: set[str], cfg: dict[str, str]) -> bool:
    did = str(dev.get("id") or "").strip()
    plug_id = (cfg.get("PLUG_ID") or "").strip()
    if plug_id and did == plug_id:
        return True
    ip = str(dev.get("ip") or "").strip()
    return bool(ip) and ip in reserved


def load_devices_file_raw():
    data = json.loads(DEVICES_PATH.read_text(encoding="utf-8"))
    return data


def persist_device_ips(updates: dict[str, dict]) -> None:
    """updates: device_id -> {ip, version?}"""
    if not updates:
        return
    data = load_devices_file_raw()
    wrapped = isinstance(data, dict)
    devices = data.get("devices", data.get("result", [])) if wrapped else data
    if not isinstance(devices, list):
        return
    for dev in devices:
        if not isinstance(dev, dict):
            continue
        did = str(dev.get("id") or "")
        if did not in updates:
            continue
        info = updates[did]
        if info.get("ip"):
            dev["ip"] = info["ip"]
        if info.get("version"):
            dev["version"] = info["version"]
    text = json.dumps(data, indent=4, ensure_ascii=False) + "\n"
    DEVICES_PATH.write_text(text, encoding="utf-8")


def lan_index(*, scantime: int = 8) -> dict[str, dict]:
    import tinytuya

    raw = tinytuya.deviceScan(
        verbose=False,
        poll=False,
        color=False,
        byID=True,
        maxretry=scantime,
    )
    found: dict[str, dict] = {}
    if not isinstance(raw, dict):
        return found
    for key, info in raw.items():
        if not isinstance(info, dict):
            continue
        did = str(info.get("gwId") or info.get("id") or key)
        ip = str(info.get("ip") or "").strip()
        ver = info.get("version") or info.get("ver")
        if did and ip:
            found[did] = {"ip": ip, "version": str(ver) if ver else None}
    return found


def rediscover(
    plugs: list[dict],
    reserved: set[str],
    cfg: dict[str, str],
    *,
    only_ids: set[str] | None = None,
    quiet: bool = False,
) -> list[str]:
    """Update DHCP plugs from LAN broadcast. Returns human notes."""
    targets = []
    for dev in plugs:
        did = str(dev.get("id") or "")
        if only_ids is not None and did not in only_ids:
            continue
        if is_fixed_device(dev, reserved, cfg):
            continue
        targets.append(dev)
    if not targets:
        return []
    if not quiet:
        ui.note("scanning LAN for DHCP plugs…")
        sys.stdout.flush()
    found = lan_index()
    updates: dict[str, dict] = {}
    notes: list[str] = []
    for dev in targets:
        did = str(dev.get("id") or "")
        hit = found.get(did)
        if not hit:
            notes.append(f"{dev.get('name')}: not seen on LAN")
            continue
        old = str(dev.get("ip") or "")
        new = hit["ip"]
        if old != new:
            notes.append(f"{dev.get('name')}: {old or '—'} → {new}")
        else:
            notes.append(f"{dev.get('name')}: still {new}")
        dev["ip"] = new
        if hit.get("version"):
            dev["version"] = hit["version"]
        updates[did] = hit
    persist_device_ips(updates)
    return notes


def find_dps(mapping: dict, codes: tuple[str, ...]) -> tuple[str, dict] | None:
    for dps, meta in mapping.items():
        if not isinstance(meta, dict):
            continue
        if meta.get("code") in codes:
            return str(dps), meta
    return None


def scale_of(meta: dict | None) -> int:
    if not meta:
        return 0
    values = meta.get("values") or {}
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except json.JSONDecodeError:
            return 0
    try:
        return int(values.get("scale", 0) or 0)
    except (TypeError, ValueError):
        return 0


def unit_of(meta: dict | None, default: str) -> str:
    if not meta:
        return default
    values = meta.get("values") or {}
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except json.JSONDecodeError:
            return default
    return str(values.get("unit") or default)


def scaled(raw, meta: dict | None) -> float | None:
    if raw is None:
        return None
    try:
        n = float(raw)
    except (TypeError, ValueError):
        return None
    return n / (10 ** scale_of(meta))


def dps_map(status) -> dict:
    if not isinstance(status, dict):
        return {}
    inner = status.get("dps")
    if isinstance(inner, dict) and "dps" in inner:
        inner = inner["dps"]
    return {str(k): v for k, v in inner.items()} if isinstance(inner, dict) else {}


def connect(dev: dict):
    import tinytuya

    key = str(dev.get("key") or "").strip()
    ip = str(dev.get("ip") or "").strip()
    did = str(dev.get("id") or "").strip()
    if not key or not ip or not did:
        raise RuntimeError("missing id, ip, or local key")
    version = float(dev.get("version") or 3.3)
    d = tinytuya.OutletDevice(did, ip, key, version=version)
    d.set_socketTimeout(4)
    d.set_socketRetryLimit(1)
    return d


def poll(dev: dict) -> dict:
    name = dev.get("name") or "(unnamed)"
    mapping = dev.get("mapping") or {}
    out = {
        "name": name,
        "ip": str(dev.get("ip") or ""),
        "id": str(dev.get("id") or ""),
        "version": str(dev.get("version") or ""),
        "ok": False,
        "error": None,
        "switch": None,
        "watts": None,
        "volts": None,
        "amps": None,
        "kwh": None,
        "countdown": None,
        "raw": None,
    }
    try:
        d = connect(dev)
        status = d.status()
        if isinstance(status, dict) and status.get("Error"):
            out["error"] = str(status.get("Error") or status)
            return out
        dps = dps_map(status)
        out["raw"] = dps
        out["ok"] = True

        sw = find_dps(mapping, SWITCH_CODES)
        if sw:
            out["switch"] = bool(dps.get(sw[0]))

        pw = find_dps(mapping, POWER_CODES)
        if pw:
            out["watts"] = scaled(dps.get(pw[0]), pw[1])

        vt = find_dps(mapping, VOLT_CODES)
        if vt:
            out["volts"] = scaled(dps.get(vt[0]), vt[1])

        cu = find_dps(mapping, CURR_CODES)
        if cu:
            milliamps = scaled(dps.get(cu[0]), cu[1])
            unit = unit_of(cu[1], "mA")
            if milliamps is not None:
                out["amps"] = milliamps / 1000.0 if unit.lower() == "ma" else milliamps

        en = find_dps(mapping, ENERGY_CODES)
        if en:
            out["kwh"] = scaled(dps.get(en[0]), en[1])

        cd = find_dps(mapping, COUNT_CODES)
        if cd and dps.get(cd[0]) is not None:
            out["countdown"] = int(dps.get(cd[0]))
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
    return out


def fmt_w(w: float | None) -> str:
    if w is None:
        return ui.dim("—")
    text = f"{w:6.1f} W"
    if w <= 0.05:
        return ui.dim(text)
    if w >= 1500:
        return ui.yellow(text)
    return ui.cyan(text)


def fmt_v(v: float | None) -> str:
    if v is None:
        return ui.dim("—")
    text = f"{v:6.1f} V"
    if 207 <= v <= 253:
        return ui.green(text)
    if v < 50:
        return ui.dim(text)
    return ui.yellow(text)


def fmt_a(a: float | None) -> str:
    if a is None:
        return ui.dim("—")
    text = f"{a:5.3f} A"
    return ui.dim(text) if a < 0.02 else text


def fmt_kwh(k: float | None) -> str:
    if k is None:
        return ui.dim("—")
    return f"{k:.3f} kWh"


def switch_badge(val) -> str:
    if val is True:
        return ui.badge_on()
    if val is False:
        return ui.badge_off()
    return ui.dim("—")


def bar(watts: float | None, cap: float = 2000.0) -> str:
    if watts is None:
        return ""
    n = 12
    filled = max(0, min(n, int(round((watts / cap) * n))))
    if watts > 0.5 and filled == 0:
        filled = 1
    body = "█" * filled + "░" * (n - filled)
    if watts >= 1500:
        return ui.yellow(body)
    if watts > 0.05:
        return ui.cyan(body)
    return ui.dim(body)


def print_row(r: dict) -> None:
    if not r["ok"]:
        name = f"{r['name']:<22}"
        print(f"  {ui.red('●')}  {ui.bold(name)} {ui.fail('unreachable')}  {ui.dim(r['error'] or '')}")
        return
    name = f"{r['name']:<22}"
    print(
        f"  {ui.green('●')}  {ui.bold(name)} {switch_badge(r['switch'])}  "
        f"{fmt_w(r['watts'])}  {fmt_v(r['volts'])}  {fmt_a(r['amps'])}  {bar(r['watts'])}"
    )


SPARK = "▁▂▃▄▅▆▇█"
CHART_COLORS = (ui.cyan, ui.magenta, ui.yellow)
HISTORY_LEN = 48
CHART_HEIGHT = 9
CHART_WIDTH = 48


def sparkline(values: list[float | None]) -> str:
    nums = [v for v in values if v is not None]
    if not nums:
        return ui.dim("·" * min(12, max(1, len(values))))
    lo, hi = min(nums), max(nums)
    span = hi - lo if hi - lo > 0.2 else 1.0
    out = []
    for v in values:
        if v is None:
            out.append(ui.dim("·"))
            continue
        idx = int(round((v - lo) / span * (len(SPARK) - 1)))
        idx = max(0, min(len(SPARK) - 1, idx))
        out.append(ui.cyan(SPARK[idx]))
    return "".join(out)


def draw_voltage_chart(
    series: list[tuple[str, list[tuple[float, float | None]], object]],
    *,
    height: int = CHART_HEIGHT,
    width: int = CHART_WIDTH,
) -> None:
    """series: (name, [(unix_ts, volts|None), ...], color_fn)"""
    aligned: list[list[float | None]] = []
    times: list[float] = []
    names = []
    colors = []
    for name, samples, color in series:
        names.append(name)
        colors.append(color)
        if not samples:
            aligned.append([])
            continue
        take = samples[-width:]
        aligned.append([v for _, v in take])
        if not times:
            times = [t for t, _ in take]

    cols = max((len(a) for a in aligned), default=0)
    if cols == 0:
        ui.note("voltage chart: waiting for samples")
        return

    volts = [v for row in aligned for v in row if v is not None]
    if not volts:
        ui.note("voltage chart: no voltage yet")
        return
    lo, hi = min(volts), max(volts)
    pad = max(0.5, (hi - lo) * 0.15) if hi > lo else 1.0
    vmin, vmax = lo - pad, hi + pad
    if vmax - vmin < 2:
        mid = (vmin + vmax) / 2
        vmin, vmax = mid - 1, mid + 1

    def row_of(v: float) -> int:
        t = (v - vmin) / (vmax - vmin)
        return max(0, min(height - 1, int(round(t * (height - 1)))))

    n = max(1, len(aligned))
    # One sub-column per device so equal voltages sit side by side, not stacked.
    slot = n + 1
    max_ticks = max(8, width // slot)
    aligned = [row[-max_ticks:] for row in aligned]
    times = times[-max_ticks:]
    cols = max((len(a) for a in aligned), default=0)
    plot_w = cols * slot

    grid: list[list[str]] = [[" " for _ in range(plot_w)] for _ in range(height)]
    for s_i, row_vals in enumerate(aligned):
        color = colors[s_i]
        last_r = None
        for t_i, v in enumerate(row_vals):
            x = t_i * slot + s_i
            if v is None:
                last_r = None
                continue
            r = row_of(v)
            ch = "●" if t_i == cols - 1 else "•"
            grid[r][x] = color(ch)
            if last_r is not None:
                step = 1 if r > last_r else -1
                for y in range(last_r, r, step):
                    if grid[y][x] == " ":
                        grid[y][x] = color("│")
            last_r = r

    ui.section("Voltage over time")
    legend = "   ".join(colors[i]("● " + names[i]) for i in range(len(names)))
    print("  " + legend)
    for y in range(height - 1, -1, -1):
        vlabel = vmin + (vmax - vmin) * y / (height - 1)
        axis = f"{vlabel:6.1f}"
        line = "".join(grid[y])
        print(f"  {ui.dim(axis)} {ui.dim('┤')}{line}")
    print(f"  {ui.dim('      ')} {ui.dim('└')}{ui.dim('─' * plot_w)}")
    if times:
        left = time.strftime("%H:%M:%S", time.localtime(times[0]))
        right = time.strftime("%H:%M:%S", time.localtime(times[-1]))
        gap = max(1, plot_w - len(left) - len(right))
        print(f"  {ui.dim('       ')} {ui.dim(left)}{' ' * gap}{ui.dim(right)}")
    ui.note("Y = volts  ·  X = time  ·  same voltage → dots side by side")


_ANSI = re.compile(r"\033\[[0-9;]*m")


def vis_len(text: str) -> int:
    return len(_ANSI.sub("", text))


def pad_vis(text: str, width: int) -> str:
    extra = width - vis_len(text)
    if extra > 0:
        return text + (" " * extra)
    if extra < 0:
        raw = _ANSI.sub("", text)
        return raw[: max(0, width)]
    return text


def card_lines(r: dict, spark: str = "") -> list[str]:
    lines = [
        ui.bold(r["name"]),
        ui.dim(f"{r['ip'] or '—'}  v{r['version'] or '?'}"),
    ]
    if not r["ok"]:
        lines.append(ui.fail("unreachable"))
        lines.append(ui.dim((r["error"] or "")[:28]))
        return lines
    lines.append(switch_badge(r["switch"]))
    lines.append(fmt_w(r["watts"]))
    lines.append(bar(r["watts"]))
    lines.append(fmt_v(r["volts"]))
    lines.append(fmt_a(r["amps"]))
    lines.append(fmt_kwh(r["kwh"]))
    if spark:
        lines.append(spark)
    return lines


def print_cards_horizontal(results: list[dict], history: dict[str, list[tuple[float, float | None]]]) -> None:
    cols = []
    for r in results:
        volts = [v for _, v in history.get(r["id"], [])]
        cols.append(card_lines(r, spark=sparkline(volts)))
    if not cols:
        return
    term = shutil.get_terminal_size((120, 24)).columns
    n = len(cols)
    gap = 3
    col_w = max(22, min(28, (term - 2 - gap * (n - 1)) // n))
    height = max(len(c) for c in cols)
    print()
    for row in range(height):
        parts = []
        for c in cols:
            cell = c[row] if row < len(c) else ""
            parts.append(pad_vis(cell, col_w))
        print("  " + (" " * gap).join(parts))


def poll_all(plugs: list[dict]) -> list[dict]:
    with ThreadPoolExecutor(max_workers=min(8, len(plugs))) as pool:
        futs = {pool.submit(poll, d): d for d in plugs}
        by_id = {}
        for fut in as_completed(futs):
            by_id[id(futs[fut])] = fut.result()
        return [by_id[id(d)] for d in plugs]


def clear_screen() -> None:
    sys.stdout.write("\033[H\033[2J")
    sys.stdout.flush()


def hide_cursor() -> None:
    if sys.stdout.isatty():
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()


def show_cursor() -> None:
    if sys.stdout.isatty():
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


def render(
    plugs: list[dict],
    results: list[dict],
    history: dict[str, list[tuple[float, float | None]]],
    *,
    interval: int,
    tick: int,
    discover_notes: list[str] | None = None,
) -> None:
    now = time.strftime("%H:%M:%S")
    span = tick * interval
    ui.header(
        "volta",
        f"{len(plugs)} smart plug(s) · every {interval}s · {now} · window ~{span}s",
    )
    print_cards_horizontal(results, history)

    ok = [r for r in results if r["ok"]]
    total_w = sum(r["watts"] or 0 for r in ok)
    print()
    print(f"  {ui.dim('total')}  {fmt_w(total_w)}   {ui.dim(f'{len(ok)}/{len(results)} online')}   {ui.dim(f'#{tick}')}")

    chart_series = []
    for i, r in enumerate(results):
        color = CHART_COLORS[i % len(CHART_COLORS)]
        chart_series.append((r["name"], history.get(r["id"], []), color))
    draw_voltage_chart(chart_series)
    if discover_notes:
        ui.section("Discovery")
        for line in discover_notes[-6:]:
            ui.note(line)
    print()
    ui.note("Ctrl-C to stop")
    sys.stdout.flush()


def sleep_interruptible(seconds: float) -> bool:
    """Sleep; return False if interrupted."""
    end = time.time() + seconds
    try:
        while time.time() < end:
            time.sleep(min(0.2, end - time.time()))
    except KeyboardInterrupt:
        return False
    return True


def _fmt_measure(value: float | None, spec: str, unit: str) -> str:
    if value is None:
        return f"— {unit}"
    return f"{format(value, spec)} {unit}"


def format_sample(row: dict) -> str:
    name = row["name"]
    if not row["ok"]:
        return f"{name}  unreachable  {row['error'] or ''}".rstrip()
    switch = {True: "on", False: "off"}.get(row["switch"], "?")
    return (
        f"{name}  {_fmt_measure(row['volts'], '.1f', 'V')}  "
        f"{_fmt_measure(row['watts'], '.1f', 'W')}  "
        f"{_fmt_measure(row['amps'], '.3f', 'A')}  switch={switch}"
    )


def log_interval(explicit: int | None, cfg: dict[str, str]) -> int:
    if explicit is not None:
        return max(1, explicit)
    try:
        return max(1, int(cfg.get("VOLTA_LOG_INTERVAL_SEC") or 120))
    except ValueError:
        return 30


def run_log(interval: int | None) -> int:
    """Append voltage, power, and current for every plug to logs/volta-checker.log."""
    from logfiles import file_logger, trim_log

    log_path = ROOT / "logs" / "volta-checker.log"
    logger = file_logger("volta-checker", log_path)
    last_discover = 0.0
    started = False
    while True:
        cfg = load_config_optional()
        step = log_interval(interval, cfg)
        if not started:
            logger.info("volta-checker started, interval %ss", step)
            started = True
        trim_log(log_path)
        try:
            plugs = load_devices()
        except SystemExit as exc:
            logger.error("%s", exc)
            if not sleep_interruptible(step):
                break
            continue
        if not plugs:
            logger.error("no plugs with power/voltage DPS in devices.json")
            if not sleep_interruptible(step):
                break
            continue
        reserved = fixed_ips(cfg)
        results = poll_all(plugs)
        failed = {
            row["id"]
            for row in results
            if not row["ok"]
            and row["id"]
            and not is_fixed_device({"ip": row["ip"], "id": row["id"]}, reserved, cfg)
        }
        missing_ip = any(not str(dev.get("ip") or "").strip() for dev in plugs)
        due = (time.time() - last_discover) >= DISCOVER_COOLDOWN_SEC
        if (failed or missing_ip) and (last_discover == 0.0 or due):
            notes = rediscover(plugs, reserved, cfg, only_ids=failed or None, quiet=True)
            last_discover = time.time()
            for note in notes:
                logger.info("discover %s", note)
            results = poll_all(plugs)
        line = " | ".join(format_sample(row) for row in results)
        if all(row["ok"] for row in results):
            logger.info("%s", line)
        else:
            logger.warning("%s", line)
        if not sleep_interruptible(step):
            logger.info("volta-checker stopped")
            break
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Tuya plug power/voltage")
    parser.add_argument("-n", "--interval", type=int, default=None, help="refresh seconds (dashboard default 10, log default 120)")
    parser.add_argument("--once", action="store_true", help="single snapshot, then exit")
    parser.add_argument("--no-discover", action="store_true", help="do not LAN-scan for DHCP IP changes")
    parser.add_argument("--log", action="store_true", help="append voltage/power/current to logs/volta-checker.log")
    args = parser.parse_args()
    if args.log:
        return run_log(args.interval)
    interval = max(1, args.interval or 10)

    plugs = load_devices()
    if not plugs:
        ui.error("no plugs with power/voltage DPS in devices.json")
        return 1

    cfg = load_config_optional()
    reserved = fixed_ips(cfg)
    discover_notes: list[str] = []
    last_discover = 0.0

    def maybe_discover(force: bool, only_ids: set[str] | None = None) -> None:
        nonlocal last_discover, discover_notes
        if args.no_discover:
            return
        if not force and (time.time() - last_discover) < DISCOVER_COOLDOWN_SEC:
            return
        notes = rediscover(plugs, reserved, cfg, only_ids=only_ids)
        last_discover = time.time()
        if notes:
            discover_notes = notes

    tick = 0
    history: dict[str, list[tuple[float, float | None]]] = {}
    hide_cursor()
    try:
        while True:
            tick += 1
            results = poll_all(plugs)
            if tick == 1:
                failed_dhcp = {
                    r["id"]
                    for r in results
                    if not r["ok"]
                    and r["id"]
                    and not is_fixed_device({"ip": r["ip"], "id": r["id"]}, reserved, cfg)
                }
                if failed_dhcp or any(not str(d.get("ip") or "").strip() for d in plugs):
                    maybe_discover(force=True, only_ids=failed_dhcp or None)
                    results = poll_all(plugs)
            else:
                failed_dhcp = {
                    r["id"]
                    for r in results
                    if not r["ok"]
                    and not is_fixed_device({"ip": r["ip"], "id": r["id"]}, reserved, cfg)
                }
                if failed_dhcp:
                    maybe_discover(force=False, only_ids=failed_dhcp)
                    results = poll_all(plugs)
            ts = time.time()
            for r in results:
                hist = history.setdefault(r["id"], [])
                hist.append((ts, r["volts"] if r["ok"] else None))
                del hist[:-HISTORY_LEN]
            if sys.stdout.isatty() and not args.once:
                clear_screen()
            render(
                plugs,
                results,
                history,
                interval=interval,
                tick=tick,
                discover_notes=discover_notes,
            )
            if args.once:
                failed = [r for r in results if not r["ok"]]
                return 1 if failed else 0
            if not sleep_interruptible(interval):
                break
    except KeyboardInterrupt:
        pass
    finally:
        show_cursor()
        if not args.once:
            print()
            ui.note("volta stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
