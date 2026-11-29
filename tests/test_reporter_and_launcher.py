"""Unit tests for Excel/ticket report output and browser launcher fallback."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from leavers_check.browser.cdp_client import CDPClient, _is_blank_url
from leavers_check.browser.launcher import discover_browser, ensure_browser_running
from leavers_check.config import BrowserConfig, CredentialsConfig, ReportConfig, SystemsConfig, SFConfig, UKGConfig
from leavers_check.io.reporter import LeaversReporter


class TestReporterAndLauncher(unittest.TestCase):
    def test_export_excel_and_ticket_note(self) -> None:
        results = [
            {
                "Person ID": "1001",
                "Employee Name": "Alice Smith",
                "Termination Date": "20/11/2026",
                "Legal Entity": "Example UK",
                "UKG Active": False,
                "UKG Found Name": "",
                "SF Checked": False,
                "SF Active": False,
                "SF Found Name": "",
                "SF Job Info": "",
                "Scenario": "Scenario 1",
                "Scenario Description": "Clean (Inactive in UKG; SF not checked)",
                "Action Required": "None",
                "Status Code": "OK_INACTIVE",
                "UPN": "alice@example.com",
            },
            {
                "Person ID": "1002",
                "Employee Name": "Bob Jones",
                "Termination Date": "21/11/2026",
                "Legal Entity": "Example UK",
                "UKG Active": True,
                "UKG Found Name": "Bob Jones",
                "SF Checked": True,
                "SF Active": False,
                "SF Found Name": "",
                "SF Job Info": "",
                "Termination Result": "Date Updated (30/11/2026 -> 21/11/2026)",
                "Previous UKG Term Date": "30/11/2026",
                "Termination Details": {"old_statuses": ["Inactive"]},
                "Scenario": "Scenario 2",
                "Scenario Description": "Discrepancy",
                "Action Required": "Updated UKG termination date",
                "Status Code": "TERM_DATE_UPDATED",
                "UPN": "bob@example.com",
            },
            {
                "Person ID": "1005",
                "Employee Name": "Eve White",
                "Termination Date": "",
                "Legal Entity": "Example UK",
                "UKG Active": True,
                "UKG Found Name": "Eve White",
                "SF Checked": True,
                "SF Active": False,
                "SF Found Name": "",
                "SF Job Info": "",
                "Termination Result": "Skipped (Blank Termination Date)",
                "Previous UKG Term Date": "",
                "Scenario": "Scenario 2",
                "Scenario Description": "Discrepancy",
                "Action Required": "Manual Review",
                "Status Code": "MISSING_TERM_DATE",
                "UPN": "eve@example.com",
            },
            {
                "Person ID": "1003",
                "Employee Name": "Carol Lee",
                "Termination Date": "22/11/2026",
                "Legal Entity": "Example UK",
                "UKG Active": True,
                "UKG Found Name": "Carol Lee",
                "SF Checked": True,
                "SF Active": True,
                "SF Found Name": "Carol Lee",
                "SF Job Info": "Event Reason: New Hire (HIRNEW)",
                "Scenario": "Scenario 3",
                "Scenario Description": "Active in Both",
                "Action Required": "Verify reason",
                "Status Code": "OK_ACTIVE_BOTH",
                "UPN": "carol@example.com",
            },
            {
                "Person ID": "1004",
                "Employee Name": "Dan Brown",
                "Termination Date": "23/11/2026",
                "Legal Entity": "Example UK",
                "UKG Active": False,
                "UKG Found Name": "",
                "SF Checked": True,
                "SF Active": True,
                "SF Found Name": "Dan Brown",
                "SF Job Info": "",
                "Scenario": "Scenario 4",
                "Scenario Description": "Anomaly",
                "Action Required": "Manual Review",
                "Status Code": "REVIEW_ANOMALY",
                "UPN": "dan@example.com",
            },
        ]
        cfg = ReportConfig(
            excel_filename_prefix="Leavers_Check_Report",
            ticket_note_filename_prefix="Ticket_Resolution_Note",
            save_ticket_note_file=True,
            audit_sheet_name="Leavers Audit",
            summary_sheet_name="Summary",
            summary_title="Weekly Leavers Audit Summary",
        )
        reporter = LeaversReporter(
            results,
            cfg,
            audit_metadata={
                "environment": "uat",
                "source_file": "C:/temp/WeeklyLeavers.xls",
                "total_in_file": 4,
                "always_check_sf": False,
                "deep_check": True,
                "started_at": "2026-11-27 16:00:00",
                "completed_at": "2026-11-27 16:00:12",
                "duration_seconds": 12.0,
                "log_file": "C:/temp/leavers.log",
            },
        )

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "reports"
            xlsx_path = reporter.export_excel(out_dir, timestamp="20261127_120000")
            note_path = reporter.export_ticket_note(out_dir, timestamp="20261127_120000")

            self.assertTrue(xlsx_path.is_file())
            self.assertTrue(note_path.is_file())
            note_content = note_path.read_text(encoding="utf-8")
            self.assertIn("1002", note_content)
            self.assertIn("30/11/2026", note_content)
            self.assertIn("Inactive to Terminated", note_content)
            self.assertIn("1005", note_content)
            self.assertIn("Termination Date is blank", note_content)
            self.assertIn("1003", note_content)
            self.assertIn("HIRNEW", note_content)
            self.assertIn("1004", note_content)
            self.assertIn("12.0s", note_content)

            wb = load_workbook(xlsx_path)
            self.assertEqual(wb.sheetnames, ["Leavers Audit", "Summary"])
            self.assertEqual(wb["Leavers Audit"]["G2"].value, "SKIPPED")
            self.assertEqual(wb["Summary"]["B4"].value, "UAT")
            self.assertEqual(wb["Summary"]["B7"].value, 5)

    def test_empty_summary_does_not_divide_by_zero(self) -> None:
        cfg = ReportConfig("Leavers", "Note", True, "Audit", "Summary", "Title")
        reporter = LeaversReporter([], cfg)
        reporter.print_console_summary()

    def test_browser_fallback_to_edge_when_chrome_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_edge = Path(tmp) / "msedge.exe"
            fake_edge.write_text("", encoding="utf-8")
            b_cfg = BrowserConfig(
                preferred_order=["chrome", "edge"],
                cdp_host="127.0.0.1",
                cdp_port=9222,
                profile_dir_chrome=Path(tmp) / "chrome_prof",
                profile_dir_edge=Path(tmp) / "edge_prof",
                incognito=False,
                launch_timeout_seconds=5,
                connect_timeout_ms=5000,
                extra_args=[],
                chrome_paths=[str(Path(tmp) / "missing_chrome.exe")],
                edge_paths=[str(fake_edge)],
            )
            with patch("leavers_check.browser.launcher.shutil.which", return_value=None):
                candidate = discover_browser(b_cfg)
                self.assertEqual(candidate.kind, "edge")
                self.assertEqual(candidate.executable, str(fake_edge))

    def test_switches_port_when_existing_browser_mismatches_preference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_edge = Path(tmp) / "msedge.exe"
            fake_edge.write_text("", encoding="utf-8")
            b_cfg = BrowserConfig(
                preferred_order=["edge", "chrome"],
                cdp_host="127.0.0.1",
                cdp_port=9222,
                profile_dir_chrome=Path(tmp) / "chrome_prof",
                profile_dir_edge=Path(tmp) / "edge_prof",
                incognito=False,
                launch_timeout_seconds=5,
                connect_timeout_ms=5000,
                extra_args=[],
                chrome_paths=[],
                edge_paths=[str(fake_edge)],
            )
            # Simulate Chrome already open on 9222 and Edge already open on 9223
            with (
                patch("leavers_check.browser.launcher.shutil.which", return_value=None),
                patch(
                    "leavers_check.browser.launcher.is_cdp_port_open",
                    side_effect=lambda h, p, timeout=1.0: p in {9222, 9223},
                ),
                patch(
                    "leavers_check.browser.launcher.get_running_cdp_browser_kind",
                    side_effect=lambda h, p: "chrome" if p == 9222 else "edge",
                ),
            ):
                launched = ensure_browser_running(b_cfg, auto_launch=True)
                self.assertFalse(launched)
                self.assertEqual(b_cfg.cdp_port, 9223)

    def test_blank_url_detection(self) -> None:
        self.assertTrue(_is_blank_url(""))
        self.assertTrue(_is_blank_url("about:blank"))
        self.assertTrue(_is_blank_url("chrome://newtab/"))
        self.assertFalse(_is_blank_url("https://ukg-uat.example.com/"))

    def test_cleanup_closes_opened_pages_when_configured(self) -> None:
        class FakePage:
            def __init__(self) -> None:
                self.closed = False

            def is_closed(self) -> bool:
                return self.closed

            async def close(self) -> None:
                self.closed = True

        class FakeContext:
            def __init__(self) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        b_cfg = BrowserConfig(
            preferred_order=["edge"],
            cdp_host="127.0.0.1",
            cdp_port=9222,
            profile_dir_chrome=Path("."),
            profile_dir_edge=Path("."),
            incognito=False,
            launch_timeout_seconds=5,
            connect_timeout_ms=5000,
            extra_args=[],
            chrome_paths=[],
            edge_paths=[],
            close_browser_on_exit=True,
        )
        s_cfg = SystemsConfig(
            ukg=UKGConfig("UKG", "https://ukg.example.com", [], [], [], "", "", "", "", "", "", "", "", 5, 500),
            sf=SFConfig("SF", "https://sf.example.com", [], [], [], "", "", "", ""),
        )
        cdp = CDPClient(b_cfg, s_cfg, CredentialsConfig(email="user@example.com"))
        fake_page = FakePage()
        fake_ctx = FakeContext()
        cdp.opened_pages.append(cast(Any, fake_page))
        cdp.created_context = cast(Any, fake_ctx)

        coro = cdp.cleanup(close_opened=True, close_browser_process=False)
        try:
            coro.send(None)
        except StopIteration:
            pass
        finally:
            coro.close()

        self.assertTrue(fake_page.closed)
        self.assertTrue(fake_ctx.closed)
        self.assertEqual(cdp.opened_pages, [])


if __name__ == "__main__":
    unittest.main()
