"""Logging configuration with console output and date-wise log files."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from leavers_check.config import LoggingConfig


def setup_logging(log_dir: Path, cfg: LoggingConfig) -> Path:
    """
    Configure root logger for the package with both console and date-wise file output.

    Args:
        log_dir: Directory where daily log files are stored.
        cfg: LoggingConfig containing level, prefix, and date format.

    Returns:
        Path to today's log file.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    today_str = datetime.now().strftime(cfg.date_format)
    log_file = log_dir / f"{cfg.file_prefix}_{today_str}.log"

    level = getattr(logging, cfg.level.upper(), logging.INFO)
    package_logger = logging.getLogger("leavers_check")
    package_logger.setLevel(level)
    package_logger.propagate = False

    # Clear existing handlers if setup_logging is called more than once (e.g., tests)
    for handler in list(package_logger.handlers):
        package_logger.removeHandler(handler)
        handler.close()

    file_formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(level)
    file_handler.setFormatter(file_formatter)

    console_formatter = logging.Formatter(fmt="%(levelname)-7s | %(message)s")
    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(console_formatter)

    package_logger.addHandler(file_handler)
    package_logger.addHandler(console_handler)
    return log_file
