"""Console, styled Excel workbook, and ticket resolution note reporting."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from leavers_check.config import ReportConfig

logger = logging.getLogger(__name__)


def _format_duration(seconds: float | None) -> str:
    """Format elapsed seconds into a readable duration string."""
    if seconds is None:
        return "N/A"
    if seconds < 60:
        return f"{seconds:.1f}s"
    mins, rem = divmod(seconds, 60)
    return f"{int(mins)}m {rem:.1f}s"


class LeaversReporter:
    """Formats reconciliation results into console summaries, Excel files, and ticket notes."""

    def __init__(
        self,
        results: list[dict[str, Any]],
        cfg: ReportConfig,
        audit_metadata: dict[str, Any] | None = None,
    ):
        self.results = results
        self.cfg = cfg
        self.meta = audit_metadata or {}

    def _by_scenario(self, scenario: str) -> list[dict[str, Any]]:
        return [r for r in self.results if r.get("Scenario") == scenario]

    def _by_status(self, status_code: str) -> list[dict[str, Any]]:
        return [r for r in self.results if r.get("Status Code") == status_code]

    def _sf_checked_for_all(self) -> bool:
        if "always_check_sf" in self.meta:
            return bool(self.meta["always_check_sf"])
        s1 = self._by_scenario("Scenario 1")
        return bool(s1) and all(r.get("SF Checked", True) for r in s1)

    def print_console_summary(self) -> None:
        """Print a human-readable summary breakdown to stdout."""
        total = len(self.results)
        s1 = self._by_scenario("Scenario 1")
        s2 = self._by_scenario("Scenario 2")
        s3 = self._by_scenario("Scenario 3")
        s4 = self._by_scenario("Scenario 4")
        errs = self._by_scenario("Error")

        terminated = self._by_status("TERMINATED_IN_UKG")
        date_updated = self._by_status("TERM_DATE_UPDATED")
        missing_date = self._by_status("MISSING_TERM_DATE")
        term_failed = self._by_status("TERMINATION_FAILED")
        pending_s2 = self._by_status("ACTION_REQUIRED")

        s1_pct = (len(s1) / total * 100.0) if total > 0 else 0.0
        s1_label = (
            "Inactive in both (Clean)"
            if self._sf_checked_for_all()
            else "Inactive in UKG (Clean; SF skipped)"
        )

        print("\n" + "=" * 70)
        print("                  LEAVERS CHECK AUDIT SUMMARY")
        print("=" * 70)
        if self.meta:
            if self.meta.get("environment"):
                print(f" Environment             : {str(self.meta['environment']).upper()}")
            if self.meta.get("source_file"):
                print(f" Source File             : {self.meta['source_file']}")
            if self.meta.get("duration_seconds") is not None:
                print(
                    f" Execution Time          : {_format_duration(self.meta.get('duration_seconds'))}"
                )
        print(f" Total Leavers Evaluated : {total}")
        print(f" [Scenario 1] {s1_label:<36}: {len(s1)} ({s1_pct:.1f}%)")
        print(f" [Scenario 2] Active in UKG, Inactive SF        : {len(s2)}")
        if terminated or date_updated or term_failed or missing_date:
            print(f"     - Terminated in UKG                        : {len(terminated)}")
            print(f"     - Termination Date Updated                 : {len(date_updated)}")
            print(f"     - Missing Termination Date                 : {len(missing_date)}")
            print(f"     - Termination Failed                       : {len(term_failed)}")
        print(f" [Scenario 3] Active in both (Verify reason)    : {len(s3)}")
        print(f" [Scenario 4] Inactive UKG, Active SF           : {len(s4)}")
        if errs:
            print(f" [Error]      Lookup Failed / Needs Retry       : {len(errs)}")
        print("=" * 70)

        if terminated:
            print("\n [OK] TERMINATED IN UKG:")
            for item in terminated:
                print(
                    f"   -> ID: {item['Person ID']:<10} "
                    f"Name: {item['Employee Name']:<25} "
                    f"{item.get('Termination Result', '')}"
                )

        if date_updated:
            print("\n [OK] TERMINATION DATE UPDATED IN UKG:")
            for item in date_updated:
                print(
                    f"   -> ID: {item['Person ID']:<10} "
                    f"Name: {item['Employee Name']:<25} "
                    f"Old: {item.get('Previous UKG Term Date', '')} -> New: {item['Termination Date']}"
                )

        if missing_date:
            print("\n [!] BLANK TERMINATION DATE IN SHEET:")
            for item in missing_date:
                print(f"   -> ID: {item['Person ID']:<10} Name: {item['Employee Name']:<25}")

        if pending_s2 or term_failed:
            print("\n [!] ACTION REQUIRED - EMPLOYEES TO TERMINATE IN UKG:")
            for item in [*pending_s2, *term_failed]:
                print(
                    f"   -> ID: {item['Person ID']:<10} "
                    f"Name: {item['Employee Name']:<25} "
                    f"Term Date: {item['Termination Date']} "
                    f"({item.get('Termination Result', '')})"
                )

        if s4:
            print("\n [!] MANUAL REVIEW - ACTIVE IN SF BUT INACTIVE IN UKG (SCENARIO 4):")
            for item in s4:
                print(
                    f"   -> ID: {item['Person ID']:<10} "
                    f"Name: {item['Employee Name']:<25} "
                    f"SF Name: {item.get('SF Found Name', '')}"
                )

        if s3:
            print("\n [i] ACTIVE IN BOTH UKG & SF (SCENARIO 3 - VERIFY REASON):")
            for item in s3:
                extra = f" | {item['SF Job Info']}" if item.get("SF Job Info") else ""
                print(
                    f"   -> ID: {item['Person ID']:<10} "
                    f"Name: {item['Employee Name']:<25}{extra}"
                )

        if errs:
            print("\n [!] LOOKUP ERRORS - RE-CHECK REQUIRED:")
            for item in errs:
                print(
                    f"   -> ID: {item['Person ID']:<10} "
                    f"Name: {item['Employee Name']:<25} "
                    f"Detail: {item['Scenario Description']}"
                )

        if not pending_s2 and not term_failed and not missing_date and not s4 and not errs and total > 0:
            print("\n [OK] No pending UKG terminations or SF anomalies remain.")
        print("=" * 70 + "\n")

    def generate_ticket_note(self) -> str:
        """Generate a ready-to-paste resolution note covering Scenarios 2, 3, 4, and Errors."""
        s1 = self._by_scenario("Scenario 1")
        s3 = self._by_scenario("Scenario 3")
        s4 = self._by_scenario("Scenario 4")
        errs = self._by_scenario("Error")

        terminated = self._by_status("TERMINATED_IN_UKG")
        date_updated = self._by_status("TERM_DATE_UPDATED")
        missing_date = self._by_status("MISSING_TERM_DATE")
        term_failed = self._by_status("TERMINATION_FAILED")
        pending_s2 = self._by_status("ACTION_REQUIRED")

        total = len(self.results)
        lines = [f"Weekly Leavers audit completed for {total} record(s)."]
        if self.meta.get("source_file"):
            lines.append(f"Source file: {Path(str(self.meta['source_file'])).name}")
        if self.meta.get("environment"):
            lines.append(f"Environment: {str(self.meta['environment']).upper()}")
        if self.meta.get("duration_seconds") is not None:
            lines.append(f"Execution time: {_format_duration(self.meta.get('duration_seconds'))}")

        if s1:
            if self._sf_checked_for_all():
                lines.append(
                    f"\nClean Records (Scenario 1): {len(s1)} employee(s) confirmed inactive in both UKG and SuccessFactors."
                )
            else:
                lines.append(
                    f"\nClean Records (Scenario 1): {len(s1)} employee(s) confirmed inactive in UKG (SuccessFactors lookup skipped per configuration)."
                )

        if terminated:
            lines.append(
                f"\nTerminated in UKG (Scenario 2 - {len(terminated)} employee(s)):"
            )
            for item in terminated:
                lines.append(
                    f"- {item['Person ID']} ({item['Employee Name']}) was active in UKG and inactive in SF; "
                    f"marked as Terminated in UKG effective {item['Termination Date']}."
                )

        if date_updated:
            lines.append(
                f"\nTermination Date Updated in UKG (Scenario 2 - {len(date_updated)} employee(s)):"
            )
            for item in date_updated:
                old_date = item.get("Previous UKG Term Date") or "an earlier/future date"
                old_statuses = (item.get("Termination Details") or {}).get("old_statuses") or []
                inactive_txt = (
                    " (status also updated from Inactive to Terminated)"
                    if any(str(s).lower() == "inactive" for s in old_statuses)
                    else ""
                )
                lines.append(
                    f"- {item['Person ID']} ({item['Employee Name']}): User was marked as terminated in UKG on "
                    f"{old_date}; edited to {item['Termination Date']} as per the leavers report{inactive_txt}."
                )

        if missing_date:
            lines.append(
                f"\nBlank Termination Date (Manual Review Required - {len(missing_date)} employee(s)):"
            )
            for item in missing_date:
                lines.append(
                    f"- {item['Person ID']} ({item['Employee Name']}) is active in UKG and inactive in SF, "
                    "but Termination Date is blank in the source sheet. Please confirm date and update manually."
                )

        if pending_s2 or term_failed:
            pending_all = [*pending_s2, *term_failed]
            lines.append(
                f"\nAction Required - Active in UKG / Inactive in SF (Scenario 2 - {len(pending_all)} employee(s)):"
            )
            for item in pending_all:
                reason = (
                    f" ({item['Termination Result']})"
                    if item.get("Status Code") == "TERMINATION_FAILED"
                    else ""
                )
                lines.append(
                    f"- {item['Person ID']} ({item['Employee Name']}) remains active in UKG. "
                    f"Please terminate in UKG with effective Termination Date: {item['Termination Date']}.{reason}"
                )

        if s4:
            lines.append(
                f"\nManual Review Required - Inactive in UKG / Active in SF (Scenario 4 - {len(s4)} employee(s)):"
            )
            for item in s4:
                sf_name = f" [SF record: {item['SF Found Name']}]" if item.get("SF Found Name") else ""
                lines.append(
                    f"- {item['Person ID']} ({item['Employee Name']}) appears on the leavers report and is "
                    f"inactive in UKG, but is still active in SuccessFactors{sf_name}. Please review with HR/SF team."
                )

        if s3:
            lines.append(
                f"\nFor Information / Verification - Active in Both UKG & SF (Scenario 3 - {len(s3)} employee(s)):"
            )
            lines.append(
                "Note: These employees are active in both UKG and SuccessFactors (e.g., potential rehire, new hire, or erroneous inclusion in the leavers report). Please confirm before making any changes:"
            )
            for item in s3:
                job_detail = f" | {item['SF Job Info']}" if item.get("SF Job Info") else ""
                lines.append(
                    f"- {item['Person ID']} ({item['Employee Name']}) is active in both UKG and SF{job_detail}."
                )

        if errs:
            lines.append(
                f"\nWarning - Lookup Errors ({len(errs)} record(s) could not be verified):"
            )
            for item in errs:
                lines.append(
                    f"- {item['Person ID']} ({item['Employee Name']}): {item['Scenario Description']}."
                )

        if not pending_s2 and not term_failed and not missing_date and not s4 and not errs:
            if terminated or date_updated:
                lines.append("\nAll required UKG terminations have been completed. Okay to close.")
            else:
                lines.append("\nAll required checks passed with no pending UKG terminations. Okay to close.")
        else:
            lines.append("\nPlease review the items above before closing the ticket.")

        lines.append(f"\nAudit generated automatically by {self.cfg.assistant_name}.")
        return "\n".join(lines)

    def export_excel(self, output_dir: Path, timestamp: str | None = None) -> Path:
        """Create a styled Excel workbook with an Audit sheet and Summary sheet."""
        output_dir.mkdir(parents=True, exist_ok=True)
        ts = timestamp or datetime.now().strftime("%Y%m%d_%H%M%S")
        filepath = output_dir / f"{self.cfg.excel_filename_prefix}_{ts}.xlsx"

        wb = Workbook()

        # Sheet 1: Detailed Audit
        ws = wb.active
        if ws is None:
            ws = wb.create_sheet(title=self.cfg.audit_sheet_name)
        else:
            ws.title = self.cfg.audit_sheet_name

        headers = [
            "Person ID",
            "Employee Name",
            "Termination Date",
            "Legal Entity",
            "UKG Active",
            "UKG Name",
            "SF Active",
            "SF Name",
            "SF Event Reason",
            "Scenario",
            "Scenario Description",
            "Action Required",
            "Termination Result",
            "Previous UKG Term Date",
            "Status Code",
            "UPN",
        ]
        ws.append(headers)

        header_fill = PatternFill(start_color="1F497D", end_color="1F497D", fill_type="solid")
        header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        thin_border = Border(
            left=Side(style="thin", color="DDDDDD"),
            right=Side(style="thin", color="DDDDDD"),
            top=Side(style="thin", color="DDDDDD"),
            bottom=Side(style="thin", color="DDDDDD"),
        )

        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        fills = {
            "Scenario 1": PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid"),
            "Scenario 2": PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid"),
            "Scenario 3": PatternFill(start_color="DDEBF7", end_color="DDEBF7", fill_type="solid"),
            "Scenario 4": PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid"),
            "Error": PatternFill(start_color="F8CBAD", end_color="F8CBAD", fill_type="solid"),
        }
        scenario_fonts = {
            "Scenario 1": Font(color="375623"),
            "Scenario 2": Font(color="C65911", bold=True),
            "Scenario 3": Font(color="1F497D"),
            "Scenario 4": Font(color="833C0C", bold=True),
            "Error": Font(color="9C0006", bold=True),
        }

        for row_idx, r in enumerate(self.results, start=2):
            scenario = r.get("Scenario", "")
            status_code = r.get("Status Code", "")
            sf_checked = r.get("SF Checked", True)
            ukg_cell = "ERROR" if status_code == "UKG_ERROR" else ("YES" if r.get("UKG Active") else "NO")
            if status_code == "SF_ERROR":
                sf_cell = "ERROR"
            elif not sf_checked:
                sf_cell = "SKIPPED"
            else:
                sf_cell = "YES" if r.get("SF Active") else "NO"

            ws.append(
                [
                    r.get("Person ID", ""),
                    r.get("Employee Name", ""),
                    r.get("Termination Date", ""),
                    r.get("Legal Entity", ""),
                    ukg_cell,
                    r.get("UKG Found Name", ""),
                    sf_cell,
                    r.get("SF Found Name", ""),
                    r.get("SF Job Info", ""),
                    scenario,
                    r.get("Scenario Description", ""),
                    r.get("Action Required", ""),
                    r.get("Termination Result", ""),
                    r.get("Previous UKG Term Date", ""),
                    status_code,
                    r.get("UPN", ""),
                ]
            )

            fill = fills.get(scenario)
            s_font = scenario_fonts.get(scenario, Font())
            if status_code in {"TERMINATED_IN_UKG", "TERM_DATE_UPDATED"}:
                fill = PatternFill(start_color="D9EAD3", end_color="D9EAD3", fill_type="solid")
                s_font = Font(color="274E13", bold=True)

            for col_idx in range(1, len(headers) + 1):
                c = ws.cell(row=row_idx, column=col_idx)
                c.border = thin_border
                c.alignment = Alignment(vertical="center")
                if col_idx in (10, 11, 12, 13):
                    if fill:
                        c.fill = fill
                    c.font = s_font

        for col in ws.columns:
            max_len = max((len(str(cell.value or "")) for cell in col), default=0)
            col_letter = get_column_letter(col[0].column)
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 65)

        # Sheet 2: Summary Dashboard
        ws_sum = wb.create_sheet(title=self.cfg.summary_sheet_name)
        ws_sum.column_dimensions["A"].width = 48
        ws_sum.column_dimensions["B"].width = 60

        ws_sum["A1"] = self.cfg.summary_title
        ws_sum["A1"].font = Font(name="Calibri", size=14, bold=True, color="1F497D")

        s1_summary_label = (
            "Scenario 1: Clean (Inactive in UKG & SF)"
            if self._sf_checked_for_all()
            else "Scenario 1: Clean (Inactive in UKG; SF not checked)"
        )

        summary_rows: list[tuple[str, Any, Font | None]] = [
            ("Generated At:", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), None),
            ("Environment:", str(self.meta.get("environment", "N/A")).upper(), None),
            ("Source File:", str(self.meta.get("source_file", "N/A")), None),
            ("Total Records in File:", self.meta.get("total_in_file", len(self.results)), None),
            ("Records Evaluated:", len(self.results), Font(bold=True)),
            ("Always Check SF:", "Yes" if self._sf_checked_for_all() else "No", None),
            ("Deep Check (Scenario 3):", "Yes" if self.meta.get("deep_check") else "No", None),
            ("Auto-Terminate Scenario 2:", "Yes" if self.meta.get("terminate_scenario2") else "No", None),
            ("Started At:", str(self.meta.get("started_at", "N/A")), None),
            ("Completed At:", str(self.meta.get("completed_at", "N/A")), None),
            ("Execution Duration:", _format_duration(self.meta.get("duration_seconds")), Font(bold=True)),
            ("Log File:", str(self.meta.get("log_file", "N/A")), None),
            ("", "", None),
            (s1_summary_label, len(self._by_scenario("Scenario 1")), None),
            ("Scenario 2: Discrepancy (Active in UKG, Inactive SF)", len(self._by_scenario("Scenario 2")), Font(bold=True, color="C65911")),
            ("  - Terminated in UKG:", len(self._by_status("TERMINATED_IN_UKG")), Font(color="274E13")),
            ("  - UKG Term Date Updated:", len(self._by_status("TERM_DATE_UPDATED")), Font(color="274E13")),
            ("  - Missing Termination Date:", len(self._by_status("MISSING_TERM_DATE")), Font(color="C65911")),
            ("  - Termination Failed:", len(self._by_status("TERMINATION_FAILED")), Font(color="9C0006")),
            ("Scenario 3: Active in Both (Verify Reason)", len(self._by_scenario("Scenario 3")), None),
            ("Scenario 4: Anomaly (Active in SF, Not in UKG)", len(self._by_scenario("Scenario 4")), Font(bold=True, color="833C0C")),
            ("Errors: Lookup Failed / Needs Retry", len(self._by_scenario("Error")), Font(bold=True, color="9C0006")),
        ]

        for idx, (label, val, font) in enumerate(summary_rows, start=3):
            ws_sum[f"A{idx}"] = label
            ws_sum[f"B{idx}"] = val
            if font:
                ws_sum[f"B{idx}"].font = font

        wb.save(filepath)
        logger.info("Excel audit report saved to %s", filepath)
        return filepath

    def export_ticket_note(self, output_dir: Path, timestamp: str | None = None) -> Path:
        """Write the ticket resolution note to a text file."""
        output_dir.mkdir(parents=True, exist_ok=True)
        ts = timestamp or datetime.now().strftime("%Y%m%d_%H%M%S")
        filepath = output_dir / f"{self.cfg.ticket_note_filename_prefix}_{ts}.txt"
        filepath.write_text(self.generate_ticket_note() + "\n", encoding="utf-8")
        logger.info("Ticket resolution note saved to %s", filepath)
        return filepath
