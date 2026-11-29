"""All-in-one CLI orchestrator for Weekly Leavers Check."""

from __future__ import annotations

import argparse
import asyncio
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from leavers_check.browser.cdp_client import CDPClient
from leavers_check.browser.launcher import (
    BrowserSessionInfo,
    ensure_browser_session,
    terminate_browser_process,
)
from leavers_check.config import AppConfig, load_config
from leavers_check.core.checker import LeaversChecker
from leavers_check.io.excel_parser import (
    ExcelFormatError,
    load_leavers_report,
    resolve_input_file,
)
from leavers_check.io.reporter import LeaversReporter
from leavers_check.logging_setup import setup_logging
from leavers_check.systems.sf import SFClient
from leavers_check.systems.ukg import UKGClient

logger = logging.getLogger(__name__)


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Weekly Leavers Check Automation (All-in-One CLI)"
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Path to config.toml (default: ./config.toml)",
    )
    parser.add_argument(
        "--env",
        "-e",
        default=None,
        help="Environment profile from config.toml (e.g. prd, uat)",
    )
    parser.add_argument(
        "--file",
        "-f",
        default=None,
        help="Explicit path to WeeklyLeaversReport Excel file (.xls / .xlsx)",
    )
    parser.add_argument(
        "--test",
        "-t",
        default=None,
        help="Test a single Person ID directly (bypasses Excel report)",
    )
    parser.add_argument(
        "--limit",
        "-l",
        type=int,
        default=None,
        help="Limit number of rows evaluated from the Excel report",
    )
    parser.add_argument(
        "--always-check-sf",
        action="store_true",
        default=None,
        help="Always query SF even when UKG is inactive (detects Scenario 4)",
    )
    parser.add_argument(
        "--deep-check",
        action="store_true",
        default=None,
        help="Fetch SF job/event-reason details for Scenario 3 (Active in Both)",
    )
    term_group = parser.add_mutually_exclusive_group()
    term_group.add_argument(
        "--terminate",
        action="store_true",
        default=None,
        help="Automatically mark Scenario 2 employees as Terminated in UKG",
    )
    term_group.add_argument(
        "--no-terminate",
        action="store_true",
        default=None,
        help="Dry run: do not modify UKG records for Scenario 2 employees",
    )
    parser.add_argument(
        "--term-date",
        default=None,
        help="Termination date (DD/MM/YYYY) when combining --test with --terminate",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=None,
        help="Override CDP debugging port from config.toml",
    )
    parser.add_argument(
        "--no-launch",
        action="store_true",
        help="Do not auto-launch Chrome/Edge if CDP port is not already open",
    )
    parser.add_argument(
        "--incognito",
        action="store_true",
        default=None,
        help="Launch browser in Incognito/InPrivate mode (useful on corporate SSO laptops)",
    )
    close_group = parser.add_mutually_exclusive_group()
    close_group.add_argument(
        "--close-browser",
        action="store_true",
        default=None,
        help="Close opened browser tabs/windows on exit or abort",
    )
    close_group.add_argument(
        "--keep-browser",
        action="store_true",
        default=None,
        help="Keep opened browser tabs/windows open after exit or abort",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Fail instead of prompting for login or missing input file",
    )
    return parser.parse_args(argv)


def _acquire_valid_dataframe(
    cfg: AppConfig,
    explicit_file: str | None,
    interactive: bool,
) -> tuple[Path, pd.DataFrame]:
    """Locate the input Excel file and validate its format, prompting if needed."""
    next_file: str | Path | None = explicit_file
    while True:
        source_path = resolve_input_file(
            cfg.paths,
            explicit_file=next_file,
            interactive=interactive,
        )
        try:
            df = load_leavers_report(source_path, cfg.excel)
            return source_path, df
        except ExcelFormatError as exc:
            logger.error("Excel format validation failed for %s: %s", source_path, exc)
            print(f"\n[FORMAT ERROR] {exc}")
            if not interactive or explicit_file is not None:
                raise
            next_file = input(
                "Enter path to a valid leavers Excel file (or 'q' to quit): "
            ).strip()
            if next_file.lower() in {"q", "quit", "exit"}:
                raise


async def run_workflow(
    args: argparse.Namespace,
    cleanup_state: dict[str, Any] | None = None,
) -> int:
    """Execute the full end-to-end leavers check workflow."""
    cfg = load_config(args.config, env=args.env)
    if args.cdp_port is not None:
        cfg.browser.cdp_port = args.cdp_port
    if args.always_check_sf is not None:
        cfg.checker.always_check_sf = args.always_check_sf
    if args.deep_check is not None:
        cfg.checker.deep_check_scenario3 = args.deep_check
    if getattr(args, "terminate", None):
        cfg.checker.terminate_scenario2 = True
    elif getattr(args, "no_terminate", None):
        cfg.checker.terminate_scenario2 = False
    if args.incognito is not None:
        cfg.browser.incognito = args.incognito
    if getattr(args, "close_browser", None):
        cfg.browser.close_browser_on_exit = True
    elif getattr(args, "keep_browser", None):
        cfg.browser.close_browser_on_exit = False

    log_file = setup_logging(cfg.paths.log_dir, cfg.logging)
    interactive = not args.non_interactive

    print("=" * 70)
    print("             WEEKLY LEAVERS CHECK AUTOMATION (UKG & SF)")
    print("=" * 70)
    print(f" Env    : {cfg.active_env.upper()}")
    print(f" UKG    : {cfg.systems.ukg.home_url}")
    print(f" SF     : {cfg.systems.sf.home_url}")
    print(f" Config : {cfg.base_dir / 'config.toml' if not args.config else args.config}")
    print(f" Log    : {log_file}")
    logger.info(
        "Starting Leavers Check session (env=%s, incognito=%s, close_on_exit=%s).",
        cfg.active_env,
        cfg.browser.incognito,
        cfg.browser.close_browser_on_exit,
    )

    # 1. Ensure preferred browser is running with CDP enabled
    try:
        session_info: BrowserSessionInfo = ensure_browser_session(
            cfg.browser, auto_launch=not args.no_launch
        )
    except Exception as exc:
        logger.error("Browser launch/connection failed: %s", exc)
        print(f"\n[ERROR] {exc}")
        return 1

    if cleanup_state is not None:
        cleanup_state["close_on_exit"] = cfg.browser.close_browser_on_exit
        cleanup_state["launched_pid"] = session_info.pid
        cleanup_state["browser_closed"] = False

    cdp = CDPClient(cfg.browser, cfg.systems, credentials_cfg=cfg.credentials)
    results: list[dict[str, Any]] | None = None
    source_path: Path | None = None
    total_records = 0
    started_dt: datetime | None = None
    completed_dt: datetime | None = None
    duration_seconds = 0.0

    try:
        # 2. Connect via CDP, open required tabs, and verify login
        try:
            await cdp.connect()
            if interactive:
                await cdp.ensure_authenticated(require_ukg=True, require_sf=True)
            else:
                await cdp.ensure_required_tabs(open_ukg=True, open_sf=True)
                ukg_ok, ukg_msg = await cdp.is_ukg_authenticated()
                sf_ok, sf_msg = await cdp.is_sf_authenticated()
                if not ukg_ok or not sf_ok:
                    raise RuntimeError(
                        f"Authentication required in non-interactive mode. "
                        f"UKG: {ukg_msg} | SF: {sf_msg}"
                    )
        except Exception as exc:
            logger.error("Browser/authentication setup failed: %s", exc)
            print(f"\n[ERROR] {exc}")
            return 1

        ukg_client = UKGClient(cdp, cfg.systems.ukg)
        sf_client = SFClient(cdp, cfg.systems.sf)
        checker = LeaversChecker(ukg_client, sf_client, cfg.checker)

        # Mode A: Single Person ID test
        if args.test:
            test_id = args.test.strip()
            print(f"\n[Test Mode] Evaluating single Person ID: {test_id} ...")
            dummy_record = {
                "Person ID": test_id,
                "First Name": "Test",
                "Last Name": "User",
                "Termination Date": args.term_date or "",
                "Legal Entity (Label)": "Test Entity",
                "UPN": "test@example.com",
            }
            res = await checker.evaluate_employee(
                dummy_record,
                always_check_sf=True,
                terminate=cfg.checker.terminate_scenario2,
            )

            print("\n--- Test Result ---")
            for key, value in res.items():
                if key not in ("UKG Details", "SF Details", "Termination Details"):
                    print(f" {key:<24}: {value}")
            print("\nUKG Raw Details:", res["UKG Details"])
            print("SF Raw Details: ", res["SF Details"])
            if res.get("Termination Details"):
                print("Termination Raw:", res["Termination Details"])
            return 0

        # Mode B: Batch Excel reconciliation
        try:
            source_path, df = _acquire_valid_dataframe(cfg, args.file, interactive=interactive)
        except Exception as exc:
            logger.error("Failed to load source Excel file: %s", exc)
            print(f"\n[ERROR] {exc}")
            return 1

        total_records = len(df)
        eval_count = min(args.limit, total_records) if args.limit else total_records
        logger.info(
            "Using source file: %s (%d total, evaluating %d)",
            source_path,
            total_records,
            eval_count,
        )
        print(f"\nSource file : {source_path}")
        print(f"Records     : {total_records} total | evaluating {eval_count}")

        started_dt = datetime.now()
        start_perf = time.perf_counter()
        results = await checker.run_batch(df, limit=args.limit)
        duration_seconds = time.perf_counter() - start_perf
        completed_dt = datetime.now()

    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.warning("Execution interrupted by user.")
        print("\n[INTERRUPTED] Execution stopped by user.")
        return 130
    finally:
        await cdp.cleanup(
            close_opened=cfg.browser.close_browser_on_exit,
            close_browser_process=cfg.browser.close_browser_on_exit and session_info.launched,
        )
        if cleanup_state is not None:
            cleanup_state["browser_closed"] = cdp.browser_closed

    if results is None or source_path is None or started_dt is None or completed_dt is None:
        return 1

    audit_metadata = {
        "environment": cfg.active_env,
        "source_file": str(source_path),
        "total_in_file": total_records,
        "always_check_sf": cfg.checker.always_check_sf,
        "deep_check": cfg.checker.deep_check_scenario3,
        "terminate_scenario2": cfg.checker.terminate_scenario2,
        "started_at": started_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "completed_at": completed_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "duration_seconds": duration_seconds,
        "log_file": str(log_file),
    }

    # 3. Export reports to configured output folder
    reporter = LeaversReporter(results, cfg.report, audit_metadata=audit_metadata)
    reporter.print_console_summary()

    timestamp = completed_dt.strftime("%Y%m%d_%H%M%S")
    excel_path = reporter.export_excel(cfg.paths.output_dir, timestamp=timestamp)
    print(f"[Export] Excel audit report saved to : {excel_path}")

    note_text = reporter.generate_ticket_note()
    if cfg.report.save_ticket_note_file:
        note_path = reporter.export_ticket_note(cfg.paths.output_dir, timestamp=timestamp)
        print(f"[Export] Ticket note saved to        : {note_path}")

    print("\n" + "-" * 70)
    print("READY-TO-PASTE TICKET RESOLUTION NOTE:")
    print("-" * 70)
    print(note_text)
    print("-" * 70)
    logger.info("Leavers Check completed in %.2fs.", duration_seconds)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Synchronous entry point for CLI scripts with hard-stop browser cleanup."""
    args = parse_arguments(argv)
    cleanup_state: dict[str, Any] = {
        "close_on_exit": False,
        "launched_pid": None,
        "browser_closed": False,
    }
    try:
        return asyncio.run(run_workflow(args, cleanup_state=cleanup_state))
    except KeyboardInterrupt:
        print("\n[INTERRUPTED] Execution stopped by user.")
        return 130
    finally:
        if (
            cleanup_state.get("close_on_exit")
            and cleanup_state.get("launched_pid")
            and not cleanup_state.get("browser_closed")
        ):
            terminate_browser_process(cleanup_state["launched_pid"])
