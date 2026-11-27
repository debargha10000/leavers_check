"""Root entry point for the Weekly Leavers Check all-in-one command."""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running `python main.py` directly without installing the package first
SRC_DIR = Path(__file__).resolve().parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from leavers_check.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
