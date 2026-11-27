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

    async def evaluate_employee(
        self,
        record: dict[str, Any],
        always_check_sf: bool | None = None,
        deep_check: bool | None = None,
    ) -> dict[str, Any]:
        """
        Evaluate a single employee according to the 4 business scenarios (plus Error).

        Scenarios:
          Scenario 1: UKG Inactive (SF Inactive or Skipped) -> Clean (No action)
          Scenario 2: UKG Active,   SF Inactive             -> Discrepancy (Terminate in UKG)
          Scenario 3: UKG Active,   SF Active               -> Active in both (Rehire/New Hire/Verify)
          Scenario 4: UKG Inactive, SF Active               -> Anomaly (Manual review)
          Error     : UKG or SF lookup failed               -> Do NOT treat as Scenario 1
        """
        check_sf_always = self.cfg.always_check_sf if always_check_sf is None else always_check_sf
        do_deep_check = self.cfg.deep_check_scenario3 if deep_check is None else deep_check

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
        sf_res: dict[str, Any] = {"active": False, "found_name": None, "method": "SKIPPED", "error": None}
        if not ukg_error and (ukg_active or check_sf_always):
            sf_res = await self._check_with_retry(self.sf_client, person_id)

        sf_checked = sf_res.get("method") != "SKIPPED"
        sf_error = sf_res.get("error")
        sf_active = bool(sf_res.get("active"))
        sf_name = _safe_str(sf_res.get("found_name"))
        sf_job_info = ""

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
            action_required = f"Terminate in UKG (Effective Date: {term_date})"
            status_code = "ACTION_REQUIRED"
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
                        ev_str = f"{ev_label} ({ev_code})" if (ev_label and ev_code) else (ev_label or ev_code)
                        scenario_desc = f"Active in Both (Event Reason: {ev_str})"
                        action_required = f"Verified in SF ({ev_str}) - Confirm no UKG termination needed"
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
            "Scenario": scenario,
            "Scenario Description": scenario_desc,
            "Action Required": action_required,
            "Status Code": status_code,
            "UKG Details": ukg_res,
            "SF Details": sf_res,
            "Checked At": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    async def run_batch(
        self,
        df: pd.DataFrame,
        progress_callback: Callable[[int, int, dict[str, Any]], None] | None = None,
        limit: int | None = None,
        always_check_sf: bool | None = None,
        deep_check: bool | None = None,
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
