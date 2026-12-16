"""Log files that reappear after they are deleted."""

from __future__ import annotations

import logging
import os
from logging.handlers import WatchedFileHandler
from pathlib import Path


def trim_log(path: Path, max_bytes: int = 1_000_000) -> None:
    """Keep the tail of a log. Replace the file so an open handler notices."""
    try:
        if not path.exists() or path.stat().st_size <= max_bytes:
            return
        data = path.read_bytes()[-max_bytes // 2 :]
        tmp = path.with_name(path.name + ".trim")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError:
        pass


def file_logger(name: str, path: Path) -> logging.Logger:
    path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    handler = WatchedFileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    trim_log(path)
    return logger


def watched_handler(path: Path) -> WatchedFileHandler:
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = WatchedFileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    return handler
