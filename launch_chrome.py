"""Standalone browser CDP launcher using config.toml (Chrome with Edge fallback)."""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from leavers_check.browser.launcher import discover_browser, ensure_browser_running  # noqa: E402
from leavers_check.config import load_config  # noqa: E402
from leavers_check.logging_setup import setup_logging  # noqa: E402


def main() -> int:
    cfg = load_config()
    setup_logging(cfg.paths.log_dir, cfg.logging)

    candidate = discover_browser(cfg.browser)
    print("=" * 65)
    print("    Leavers Check - Browser Remote Debugging Launcher")
    print("=" * 65)
    print(f" Browser     : {candidate.kind.title()} ({candidate.executable})")
    print(f" Debug Port  : {cfg.browser.cdp_port}")
    print(f" Profile Dir : {candidate.profile_dir}")

    launched = ensure_browser_running(cfg.browser, auto_launch=True)
    if launched:
        print("\n[SUCCESS] Browser launched with remote debugging enabled.")
    else:
        print(f"\n[OK] Browser is already listening on port {cfg.browser.cdp_port}.")

    print("You can now run the all-in-one audit with: python main.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
