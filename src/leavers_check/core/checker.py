"""Leavers reconciliation decision engine across UKG and SuccessFactors."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

import pandas as pd

from leavers_check.config import CheckerConfig

logger = logging.getLogger(__name__)


class SystemClient(Protocol):
    """Protocol implemented by UKGClient and SFClient."""

    async def check_employee(self, person_id: str) -> dict[str, Any]:
        """Look up a single employee by Person ID."""
        ...


def _safe_str(value: object) -> str:
    """Convert record fields to clean strings without 'nan' or 'None'."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    return "" if text.lower() == "nan" else text


def _short_error(error: object) -> str:
    """Return a concise single-line summary without multi-line Playwright Call logs."""
    text = _safe_str(error)
    if not text:
        return ""
    first_line = text.split("\nCall log:", 1)[0].strip()
    return first_line.splitlines()[0].strip() if first_line else text


class LeaversChecker:
    """Evaluates employee records against UKG and SuccessFactors status."""

    def __init__(self, ukg_client: SystemClient, sf_client: SystemClient, cfg: CheckerConfig):
        self.ukg_client = ukg_client
        self.sf_client = sf_client
        self.cfg = cfg

    async def _check_with_retry(self, client: SystemClient, person_id: str) -> dict[str, Any]:
        """Run a system lookup with configurable retries on error."""
        attempts = max(1, self.cfg.max_retries + 1)
        last_res: dict[str, Any] = {}
        for attempt in range(1, attempts + 1):
            last_res = await client.check_employee(person_id)
            if not last_res.get("error"):
                return last_res
            if attempt < attempts:
                logger.debug(
                    "Retrying lookup for %s (attempt %d/%d) after error: %s",
                    person_id,
                    attempt + 1,
                    attempts,
                    last_res.get("error"),
                )
                await asyncio.sleep(0.5)
        return last_res

    async def _handle_scenario2_termination(
        self,
        person_id: str,
        expected_name: str,
        term_date: str,
        do_terminate: bool,
    ) -> tuple[str, str, str, str, dict[str, Any]]:
        """
        Handle Scenario 2 status, blank Termination Date detection, and optional UKG termination.

        Returns:
            (action_required, status_code, termination_result, previous_ukg_date, term_details)
        """
        if not term_date or term_date.upper() == "N/A":
            return (
                "Manual Review (Termination Date blank in source sheet)",
                "MISSING_TERM_DATE",
                "Skipped (Blank Termination Date)",
                "",
                {"ok": False, "action": "SKIPPED_BLANK_DATE", "old_dates": [], "error": None},
            )

        if not do_terminate:
            return (
                f"Terminate in UKG (Effective Date: {term_date})",
                "ACTION_REQUIRED",
                "Not Executed (Dry Run)",
                "",
                {"ok": False, "action": "NOT_ENABLED", "old_dates": [], "error": None},
            )

        terminate_fn = getattr(self.ukg_client, "terminate_employee", None)
        if not callable(terminate_fn):
            return (
                f"Terminate in UKG (Effective Date: {term_date})",
                "ACTION_REQUIRED",
                "Not Supported by UKG Client",
                "",
                {"ok": False, "action": "UNSUPPORTED", "old_dates": [], "error": None},
            )

        if self.cfg.confirm_each_termination:
            reply = input(
                f"\nConfirm terminating {person_id} ({expected_name}) in UKG effective {term_date}? [y/N]: "
            )
            if reply.strip().lower() not in {"y", "yes"}:
                return (
                    f"Terminate in UKG (Effective Date: {term_date})",
                    "ACTION_REQUIRED",
                    "Skipped by User",
                    "",
                    {"ok": False, "action": "SKIPPED_BY_USER", "old_dates": [], "error": None},
                )

        term_raw: Any = await terminate_fn(person_id, term_date)
        term_res: dict[str, Any] = term_raw if isinstance(term_raw, dict) else {}

        if term_res.get("error") or not term_res.get("ok"):
            err = _short_error(term_res.get("error")) or "Unknown UKG termination error"
            return (
                f"Manual Termination Required (Auto-termination failed: {err})",
                "TERMINATION_FAILED",
                f"Failed: {err}",
                "",
                term_res,
            )

        action = _safe_str(term_res.get("action"))
        old_dates = [str(d) for d in (term_res.get("old_dates") or []) if d]
        old_dates_str = ", ".join(old_dates)
        old_statuses = [str(s) for s in (term_res.get("old_statuses") or []) if s]
        inactive_note = (
            " (changed Inactive -> Terminated)"
            if any(s.lower() == "inactive" for s in old_statuses)
            else ""
        )

        if action == "DATE_UPDATED":
            return (
                f"Updated UKG termination date from {old_dates_str} to {term_date}{inactive_note}",
                "TERM_DATE_UPDATED",
                f"Date Updated ({old_dates_str} -> {term_date}){inactive_note}",
                old_dates_str,
                term_res,
            )

        if action == "ALREADY_TERMINATED":
            return (
                f"Already marked Terminated in UKG effective {term_date}",
                "TERMINATED_IN_UKG",
                f"Already Terminated ({term_date})",
                "",
                term_res,
            )

        return (
            f"Marked Terminated in UKG (Effective Date: {term_date}){inactive_note}",
            "TERMINATED_IN_UKG",
            f"Terminated in UKG ({term_date}){inactive_note}",
            "",
            term_res,
        )

    async def evaluate_employee(
        self,
        record: dict[str, Any],
        always_check_sf: bool | None = None,
        deep_check: bool | None = None,
        terminate: bool | None = None,
    ) -> dict[str, Any]:
        """
        Evaluate a single employee according to the 4 business scenarios (plus Error).

        Scenarios:
          Scenario 1: UKG Inactive (SF Inactive or Skipped) -> Clean (No action)
          Scenario 2: UKG Active,   SF Inactive             -> Discrepancy (Terminate in UKG)
          Scenario 3: UKG Active,   SF Active               -> Active in both (Verify reason)
          Scenario 4: UKG Inactive, SF Active               -> Anomaly (Manual review)
          Error     : UKG or SF lookup failed               -> Do NOT treat as Scenario 1
        """
        check_sf_always = self.cfg.always_check_sf if always_check_sf is None else always_check_sf
        do_deep_check = self.cfg.deep_check_scenario3 if deep_check is None else deep_check
        do_terminate = self.cfg.terminate_scenario2 if terminate is None else terminate

        person_id = _safe_str(record.get("Person ID"))
        first_name = _safe_str(record.get("First Name"))
        last_name = _safe_str(record.get("Last Name"))
        expected_name = f"{first_name} {last_name}".strip()
        term_date = _safe_str(record.get("Termination Date"))
        legal_entity = _safe_str(record.get("Legal Entity (Label)"))
        upn = _safe_str(record.get("UPN"))

        # 1. Check UKG
        ukg_res = await self._check_with_retry(self.ukg_client, person_id)
        ukg_error = ukg_res.get("error")
        ukg_active = bool(ukg_res.get("active"))
        ukg_name = _safe_str(ukg_res.get("found_name"))

        # 2. Check SF (mandatory if UKG is active, or when always_check_sf is enabled)
        sf_res: dict[str, Any] = {
            "active": False,
            "found_name": None,
            "method": "SKIPPED",
            "error": None,
        }
        if not ukg_error and (ukg_active or check_sf_always):
            sf_res = await self._check_with_retry(self.sf_client, person_id)

        sf_checked = sf_res.get("method") != "SKIPPED"
        sf_error = sf_res.get("error")
        sf_active = bool(sf_res.get("active"))
        sf_name = _safe_str(sf_res.get("found_name"))
        sf_job_info = ""
        termination_result = ""
        previous_ukg_date = ""
        term_details: dict[str, Any] = {}

        # 3. Classify scenario (explicit error checks prevent silent false negatives)
        if ukg_error:
            scenario = "Error"
            scenario_desc = f"UKG Lookup Failed ({ukg_error})"
            action_required = "Retry check / verify UKG session"
            status_code = "UKG_ERROR"
        elif sf_error:
            scenario = "Error"
            scenario_desc = f"SF Lookup Failed ({sf_error})"
            action_required = "Retry check / verify SF session"
            status_code = "SF_ERROR"
        elif not ukg_active and not sf_active:
            scenario = "Scenario 1"
            if sf_checked:
                scenario_desc = "Clean (Inactive in UKG & Inactive in SF)"
            else:
                scenario_desc = "Clean (Inactive in UKG; SF not checked)"
            action_required = "None"
            status_code = "OK_INACTIVE"
        elif ukg_active and not sf_active:
            scenario = "Scenario 2"
            scenario_desc = "Discrepancy (Active in UKG, Inactive in SF)"
            (
                action_required,
                status_code,
                termination_result,
                previous_ukg_date,
                term_details,
            ) = await self._handle_scenario2_termination(
                person_id, expected_name, term_date, do_terminate
            )
        elif ukg_active and sf_active:
            scenario = "Scenario 3"
            scenario_desc = "Active in Both (UKG & SF - Potential Rehire / New Hire / Verify)"
            action_required = "Verify reason (Rehire / New Hire / Erroneous inclusion)"
            status_code = "OK_ACTIVE_BOTH"

            get_details = getattr(self.sf_client, "get_job_details", None)
            if do_deep_check and callable(get_details):
                job_res_raw: Any = await get_details(person_id)
                job_res: dict[str, Any] = job_res_raw if isinstance(job_res_raw, dict) else {}
                sf_res = {**sf_res, "job_details": job_res}
                if job_res.get("ok"):
                    sf_job_info = _safe_str(job_res.get("summary"))
                    ev_label = _safe_str(job_res.get("event_reason_label"))
                    ev_code = _safe_str(job_res.get("event_reason_code"))
                    if ev_label or ev_code:
                        ev_str = (
                            f"{ev_label} ({ev_code})"
                            if (ev_label and ev_code)
                            else (ev_label or ev_code)
                        )
                        scenario_desc = f"Active in Both (Event Reason: {ev_str})"
                        action_required = (
                            f"Verified in SF ({ev_str}) - Confirm no UKG termination needed"
                        )
                else:
                    sf_job_info = f"Deep-check failed: {job_res.get('error', 'Unknown error')}"
        else:
            scenario = "Scenario 4"
            scenario_desc = "Anomaly (Inactive in UKG, Active in SF)"
            action_required = "Manual Review (User active in SF but not UKG)"
            status_code = "REVIEW_ANOMALY"

        return {
            "Person ID": person_id,
            "Employee Name": expected_name,
            "Termination Date": term_date,
            "Legal Entity": legal_entity,
            "UPN": upn,
            "UKG Active": ukg_active,
            "UKG Found Name": ukg_name,
            "SF Checked": sf_checked,
            "SF Active": sf_active,
            "SF Found Name": sf_name,
            "SF Job Info": sf_job_info,
            "Termination Result": termination_result,
            "Previous UKG Term Date": previous_ukg_date,
            "Scenario": scenario,
            "Scenario Description": scenario_desc,
            "Action Required": action_required,
            "Status Code": status_code,
            "UKG Details": ukg_res,
            "SF Details": sf_res,
            "Termination Details": term_details,
            "Checked At": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    async def run_batch(
        self,
        df: pd.DataFrame,
        progress_callback: Callable[[int, int, dict[str, Any]], None] | None = None,
        limit: int | None = None,
        always_check_sf: bool | None = None,
        deep_check: bool | None = None,
        terminate: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate all records in the DataFrame sequentially."""
        records = df.to_dict(orient="records")
        if limit is not None and limit > 0:
            records = records[:limit]

        total = len(records)
        results: list[dict[str, Any]] = []

        logger.info("Starting evaluation for %d leaver(s)...", total)
        for idx, rec in enumerate(records, start=1):
            pid = _safe_str(rec.get("Person ID"))
            name = f"{_safe_str(rec.get('First Name'))} {_safe_str(rec.get('Last Name'))}".strip()
            print(f"[{idx}/{total}] Checking ID: {pid} ({name}) ...", end="", flush=True)

            result = await self.evaluate_employee(
                rec,
                always_check_sf=always_check_sf,
                deep_check=deep_check,
                terminate=terminate,
            )
            results.append(result)

            print(f" -> {result['Scenario']} [{result['Status Code']}]")
            logger.info(
                "[%d/%d] ID=%s (%s) -> %s [%s]",
                idx,
                total,
                pid,
                name,
                result["Scenario"],
                result["Status Code"],
            )

            if progress_callback:
                progress_callback(idx, total, result)

            if self.cfg.batch_delay_seconds > 0 and idx < total:
                await asyncio.sleep(self.cfg.batch_delay_seconds)

        return results
