"""Terminal styling for internet-checker CLI. Honors NO_COLOR and non-TTY."""

from __future__ import annotations

import os
import sys

_USE = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None and os.environ.get("TERM") != "dumb"


def _s(code: str, text: str) -> str:
    if not _USE:
        return str(text)
    return f"\033[{code}m{text}\033[0m"


def bold(t: str) -> str:
    return _s("1", t)


def dim(t: str) -> str:
    return _s("2", t)


def cyan(t: str) -> str:
    return _s("1;36", t)


def green(t: str) -> str:
    return _s("1;32", t)


def red(t: str) -> str:
    return _s("1;31", t)


def yellow(t: str) -> str:
    return _s("1;33", t)


def magenta(t: str) -> str:
    return _s("1;35", t)


def ok(t: str = "ok") -> str:
    return green(t)


def fail(t: str = "fail") -> str:
    return red(t)


def warn(t: str) -> str:
    return yellow(t)


def badge_on() -> str:
    return green("ON")


def badge_off() -> str:
    return red("OFF")


def header(title: str, subtitle: str = "") -> None:
    line = "─" * min(56, max(24, len(title) + 8))
    print(dim(line))
    print(cyan(title))
    if subtitle:
        print(dim(subtitle))
    print(dim(line))


def section(title: str) -> None:
    print()
    print(bold(title))


def kv(key: str, value: str, width: int = 16) -> None:
    print(f"  {dim(key.ljust(width))} {value}")


def row_ok(host: str, detail: str, good: bool) -> None:
    mark = green("●") if good else red("●")
    print(f"  {mark}  {host:<16} {detail}")


def note(text: str) -> None:
    print(f"  {dim(text)}")


def success(text: str) -> None:
    print(green("  ✓  ") + text)


def error(text: str) -> None:
    print(red("  ✗  ") + text)


def caution(text: str) -> None:
    print(yellow("  !  ") + text)
