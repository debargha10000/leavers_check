"""Unit tests for the reconciliation decision engine and error handling."""

from __future__ import annotations

import sys
import unittest
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")


def _run_sync(coro: Coroutine[Any, Any, T]) -> T:
    """Drive an async coroutine that does not suspend on network/socket I/O."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    finally:
        coro.close()
    raise AssertionError("Coroutine unexpectedly yielded")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from leavers_check.config import CheckerConfig
from leavers_check.core.checker import LeaversChecker


class StubClient:
    def __init__(
        self,
        responses: dict[str, dict[str, Any]],
        job_details: dict[str, dict[str, Any]] | None = None,
        termination_responses: dict[str, dict[str, Any]] | None = None,
    ):
        self.responses = responses
        self.job_details = job_details or {}
        self.termination_responses = termination_responses or {}
        self.calls: list[str] = []
        self.terminated_calls: list[tuple[str, str]] = []

    async def check_employee(self, person_id: str) -> dict[str, Any]:
        self.calls.append(person_id)
        return self.responses[person_id]

    async def get_job_details(self, person_id: str) -> dict[str, Any]:
        return self.job_details.get(person_id, {"ok": False, "error": "Not mocked"})

    async def terminate_employee(self, person_id: str, termination_date: str) -> dict[str, Any]:
        self.terminated_calls.append((person_id, termination_date))
        return self.termination_responses.get(
            person_id,
            {"ok": True, "action": "TERMINATED", "old_dates": [], "old_statuses": [], "error": None},
        )


class TestLeaversChecker(unittest.TestCase):
    def _record(self, pid: str) -> dict[str, Any]:
        return {
            "Person ID": pid,
            "First Name": "Jane",
            "Last Name": "Doe",
            "Termination Date": "20/11/2026",
            "Legal Entity (Label)": "Example Entity",
            "UPN": "jane.doe@example.com",
        }

    def test_four_scenarios_and_error_isolation(self) -> None:
        ukg = StubClient(
            {
                "1": {"active": False, "found_name": None, "error": None},
                "2": {"active": True, "found_name": "Jane Doe", "error": None},
                "3": {"active": True, "found_name": "Jane Doe", "error": None},
                "4": {"active": False, "found_name": None, "error": None},
                "5": {"active": False, "found_name": None, "error": "Timeout"},
                "6": {"active": True, "found_name": "Jane Doe", "error": None},
            }
        )
        sf = StubClient(
            {
                "1": {"active": False, "found_name": None, "error": None},
                "2": {"active": False, "found_name": None, "error": None},
                "3": {"active": True, "found_name": "Jane Doe", "error": None},
                "4": {"active": True, "found_name": "Jane Doe", "error": None},
                "6": {"active": False, "found_name": None, "error": "Session expired"},
            },
            job_details={
                "3": {
                    "ok": True,
                    "event_reason_code": "HIRNEW",
                    "event_reason_label": "New Hire",
                    "summary": "Event Reason: New Hire (HIRNEW)",
                }
            },
        )
        cfg = CheckerConfig(
            always_check_sf=False,
            deep_check_scenario3=False,
            batch_delay_seconds=0,
            max_retries=0,
        )
        checker = LeaversChecker(ukg, sf, cfg)

        async def run_all() -> list[dict[str, Any]]:
            return [
                await checker.evaluate_employee(self._record("1")),
                await checker.evaluate_employee(self._record("2")),
                await checker.evaluate_employee(self._record("3"), deep_check=True),
                await checker.evaluate_employee(self._record("4"), always_check_sf=True),
                await checker.evaluate_employee(self._record("5")),
                await checker.evaluate_employee(self._record("6")),
                await checker.evaluate_employee(self._record("1"), always_check_sf=True),
            ]

        results = _run_sync(run_all())
        self.assertEqual(results[0]["Scenario"], "Scenario 1")
        self.assertFalse(results[0]["SF Checked"])
        self.assertIn("SF not checked", results[0]["Scenario Description"])
        self.assertTrue(results[6]["SF Checked"])
        self.assertIn("Inactive in UKG & Inactive in SF", results[6]["Scenario Description"])
        self.assertEqual(results[1]["Scenario"], "Scenario 2")
        self.assertEqual(results[2]["Scenario"], "Scenario 3")
        self.assertIn("New Hire (HIRNEW)", results[2]["Scenario Description"])
        self.assertEqual(results[2]["SF Job Info"], "Event Reason: New Hire (HIRNEW)")
        self.assertEqual(results[3]["Scenario"], "Scenario 4")
        # UKG timeout must NOT be masked as Scenario 1
        self.assertEqual(results[4]["Scenario"], "Error")
        self.assertEqual(results[4]["Status Code"], "UKG_ERROR")
        # SF error must NOT be masked as Scenario 2
        self.assertEqual(results[5]["Scenario"], "Error")
        self.assertEqual(results[5]["Status Code"], "SF_ERROR")

    def test_scenario2_termination_date_update_and_blank_date(self) -> None:
        ukg = StubClient(
            {
                "10": {"active": True, "found_name": "Alice", "error": None},
                "11": {"active": True, "found_name": "Bob", "error": None},
                "12": {"active": True, "found_name": "Cara", "error": None},
                "13": {"active": True, "found_name": "Dan", "error": None},
            },
            termination_responses={
                "10": {
                    "ok": True,
                    "action": "TERMINATED",
                    "old_dates": [],
                    "old_statuses": [],
                    "error": None,
                },
                "11": {
                    "ok": True,
                    "action": "DATE_UPDATED",
                    "old_dates": ["30/11/2026"],
                    "old_statuses": ["Inactive"],
                    "error": None,
                },
                "13": {
                    "ok": False,
                    "action": "FAILED",
                    "old_dates": [],
                    "old_statuses": [],
                    "error": "Save disabled\nCall log:\n  - waiting for locator('#save')\n  - element not enabled",
                },
            },
        )
        sf = StubClient(
            {
                "10": {"active": False, "found_name": None, "error": None},
                "11": {"active": False, "found_name": None, "error": None},
                "12": {"active": False, "found_name": None, "error": None},
                "13": {"active": False, "found_name": None, "error": None},
            }
        )
        cfg = CheckerConfig(
            always_check_sf=False,
            deep_check_scenario3=False,
            batch_delay_seconds=0,
            max_retries=0,
            terminate_scenario2=True,
        )
        checker = LeaversChecker(ukg, sf, cfg)

        blank_rec = self._record("12")
        blank_rec["Termination Date"] = ""

        async def run_all() -> list[dict[str, Any]]:
            return [
                await checker.evaluate_employee(self._record("10")),
                await checker.evaluate_employee(self._record("11")),
                await checker.evaluate_employee(blank_rec),
                await checker.evaluate_employee(self._record("13")),
            ]

        results = _run_sync(run_all())
        self.assertEqual(results[0]["Status Code"], "TERMINATED_IN_UKG")
        self.assertEqual(results[1]["Status Code"], "TERM_DATE_UPDATED")
        self.assertEqual(results[1]["Previous UKG Term Date"], "30/11/2026")
        self.assertIn("Inactive -> Terminated", results[1]["Termination Result"])
        self.assertEqual(results[2]["Status Code"], "MISSING_TERM_DATE")
        self.assertEqual(results[3]["Status Code"], "TERMINATION_FAILED")
        self.assertNotIn("Call log:", results[3]["Action Required"])
        self.assertIn("Save disabled", results[3]["Action Required"])
        # Blank date record must NOT invoke UKG termination
        self.assertEqual([pid for pid, _ in ukg.terminated_calls], ["10", "11", "13"])


if __name__ == "__main__":
    unittest.main()
