"""SuccessFactors (SF) OData action-search client."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from leavers_check.browser.cdp_client import CDPClient, _matches_keywords
from leavers_check.config import SFConfig

logger = logging.getLogger(__name__)


class SFClient:
    """Queries SuccessFactors people status using the authenticated browser session."""

    def __init__(self, cdp: CDPClient, cfg: SFConfig):
        self.cdp = cdp
        self.cfg = cfg

    async def check_employee(self, person_id: str) -> dict[str, Any]:
        """
        Query SuccessFactors `queryActionSearch` for a Person ID.

        Always returns a structured dict (never None) with an explicit `error` field
        so session expiry or HTTP failures are surfaced rather than masked as inactive.
        """
        page = await self.cdp.ensure_sf_tab()

        if _matches_keywords(page.url, self.cfg.login_url_keywords):
            return {
                "active": False,
                "found_name": None,
                "found_id": None,
                "total_count": 0,
                "title": None,
                "method": "FAILED",
                "error": f"SuccessFactors session redirected to login ({page.url})",
            }

        try:
            res = await page.evaluate(
                """async ({ personId, endpoint, crbParam }) => {
                    const params = new URLSearchParams(window.location.search);
                    const crb = params.get(crbParam) || '';

                    let url = endpoint;
                    if (crb) {
                        url += '?' + encodeURIComponent(crbParam) + '=' + encodeURIComponent(crb);
                    }

                    const payload = {
                        requireDeeplinks: false,
                        actionStartNum: 0,
                        peopleStartNum: 0,
                        actionPageSize: 10,
                        peoplePageSize: 10,
                        queryType: 'people',
                        keys: ['TITLE'],
                        keywords: personId + ' '
                    };

                    try {
                        const response = await fetch(url, {
                            method: 'POST',
                            headers: {
                                'Content-Type': 'application/json',
                                'Accept': 'application/json',
                                'X-Requested-With': 'XMLHttpRequest'
                            },
                            body: JSON.stringify(payload)
                        });

                        const contentType = response.headers.get('content-type') || '';
                        if (!response.ok) {
                            return { ok: false, error: `HTTP ${response.status} ${response.statusText}` };
                        }
                        if (!contentType.toLowerCase().includes('json')) {
                            return { ok: false, error: 'Non-JSON response (session expired or login redirect)' };
                        }

                        const data = await response.json();
                        if (data && data.error) {
                            const msg = data.error.message?.value || JSON.stringify(data.error);
                            return { ok: false, error: `SF OData error: ${msg}` };
                        }
                        if (!data || !data.d) {
                            return { ok: false, error: 'Missing OData root key "d" in SF response' };
                        }
                        return { ok: true, data };
                    } catch (err) {
                        return { ok: false, error: String(err) };
                    }
                }""",
                {
                    "personId": person_id,
                    "endpoint": self.cfg.api_endpoint,
                    "crbParam": self.cfg.crb_param,
                },
            )

            if not res or not res.get("ok"):
                err_msg = res.get("error", "Empty response from SF evaluate") if res else "No response"
                logger.warning("SF API error for %s: %s", person_id, err_msg)
                return {
                    "active": False,
                    "found_name": None,
                    "found_id": None,
                    "total_count": 0,
                    "title": None,
                    "method": "FAILED",
                    "error": err_msg,
                }

            peoples = res["data"].get("d", {}).get("GlobalSearchResultVO", {}).get("peoples")
            if peoples:
                total_count = int(peoples.get("totalCount", 0))
                items = peoples.get("items", {}).get("results", [])
                for item in items:
                    is_act = str(item.get("isActive", "")).lower() == "true"
                    name = item.get("name") or item.get("generalDisplayName")
                    pid_ext = str(item.get("personIdExternal", "")).strip()

                    title_val = None
                    for kv in item.get("keyValues", {}).get("results", []):
                        if kv.get("key") == "TITLE":
                            title_val = kv.get("value")
                            break

                    if is_act:
                        return {
                            "active": True,
                            "found_name": name,
                            "found_id": pid_ext,
                            "total_count": total_count,
                            "title": title_val,
                            "method": "API (queryActionSearch)",
                            "error": None,
                        }

            return {
                "active": False,
                "found_name": None,
                "found_id": None,
                "total_count": 0,
                "title": None,
                "method": "API (queryActionSearch)",
                "error": None,
            }

        except Exception as exc:
            logger.exception("SF check failed for Person ID %s", person_id)
            return {
                "active": False,
                "found_name": None,
                "found_id": None,
                "total_count": 0,
                "title": None,
                "method": "FAILED",
                "error": str(exc),
            }

    async def get_job_details(self, person_id: str) -> dict[str, Any]:
        """
        Fetch extended SuccessFactors assignment & job details for Scenario 3 verification.

        Step 1: Resolve `assignmentUUID` via `/rest/foundation/search/v1/persons/$query`.
        Step 2: Fetch latest `jobDetails` (including `eventReasonDetail` such as New Hire / Rehire)
                and `pendingApprovals` via `/rest/workforce/uiconfig/v1/configs/PPXJobInfoJobFields`.
        """
        page = await self.cdp.ensure_sf_tab()
        today_str = datetime.now().strftime("%Y-%m-%d")

        try:
            res = await page.evaluate(
                """async ({ personId, searchEndpoint, jobInfoEndpoint, asOfDate }) => {
                    const headers = {
                        'Accept': 'application/json',
                        'X-Requested-With': 'XMLHttpRequest'
                    };

                    try {
                        const rawBody =
                            `$search=${encodeURIComponent(personId)}` +
                            `&$filter=isActive in (true,false)` +
                            `&$select=name,loginName,title,assignmentUUID,assignmentId,personUUID,photoViewable,isActive,isContingentWorker,hasMultipleEmployment,hasGlobalAssignment`;

                        let searchResp = await fetch(searchEndpoint, {
                            method: 'POST',
                            headers: {
                                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                                'Accept': 'application/json',
                                'X-Requested-With': 'XMLHttpRequest'
                            },
                            body: rawBody
                        });
                        if (searchResp.status === 415 || searchResp.status === 500) {
                            searchResp = await fetch(searchEndpoint, {
                                method: 'POST',
                                headers: {
                                    'Content-Type': 'text/plain; charset=UTF-8',
                                    'Accept': 'application/json',
                                    'X-Requested-With': 'XMLHttpRequest'
                                },
                                body: rawBody
                            });
                        }
                        if (!searchResp.ok) {
                            const errBody = (await searchResp.text()).slice(0, 200);
                            return {
                                ok: false,
                                error: `Person search HTTP ${searchResp.status}${errBody ? ': ' + errBody : ''}`
                            };
                        }
                        const searchCT = searchResp.headers.get('content-type') || '';
                        if (!searchCT.toLowerCase().includes('json')) {
                            return { ok: false, error: 'Non-JSON person search response' };
                        }
                        const searchJson = await searchResp.json();
                        const persons = searchJson?.value || [];
                        if (!persons.length) {
                            return { ok: false, error: 'No matching person record found in foundation search' };
                        }

                        // Prefer active record matching searched ID, then any active assignment
                        const match =
                            persons.find(p => String(p.assignmentId || '') === String(personId) && p.isActive) ||
                            persons.find(p => p.isActive) ||
                            persons.find(p => String(p.assignmentId || '') === String(personId)) ||
                            persons[0];

                        const assignmentUUID = match.assignmentUUID;
                        if (!assignmentUUID) {
                            return { ok: false, error: 'Missing assignmentUUID in person search response' };
                        }

                        const jobUrl =
                            `${jobInfoEndpoint}?assignmentId=${encodeURIComponent(assignmentUUID)}` +
                            `&$at=${encodeURIComponent(asOfDate)}` +
                            `&$expand=jobDetails($select=*;selectWhen=notNull($top=7)),pendingApprovals($expand=jobDetails($select=*;$count=true))`;
                        const jobResp = await fetch(jobUrl, {
                            method: 'GET',
                            headers
                        });
                        if (!jobResp.ok) {
                            return { ok: false, error: `Job info HTTP ${jobResp.status}` };
                        }
                        const jobCT = jobResp.headers.get('content-type') || '';
                        if (!jobCT.toLowerCase().includes('json')) {
                            return { ok: false, error: 'Non-JSON job info response' };
                        }
                        const jobJson = await jobResp.json();
                        let jobData = jobJson?.['$data'] || jobJson?.d || jobJson || {};
                        if (!(jobData.jobDetails && jobData.jobDetails.length)) {
                            // Fallback to WorkforceAssignment endpoint if UI config returned no jobDetails
                            try {
                                const assignUrl = `/rest/workforce/v1/assignments/${encodeURIComponent(assignmentUUID)}?$at=${encodeURIComponent(asOfDate)}&$expand=jobDetails($select=*)`;
                                const assignResp = await fetch(assignUrl, { method: 'GET', headers });
                                if (assignResp.ok && (assignResp.headers.get('content-type') || '').toLowerCase().includes('json')) {
                                    const assignJson = await assignResp.json();
                                    const assignData = assignJson?.['$data'] || assignJson?.d || assignJson || {};
                                    if (assignData.jobDetails && assignData.jobDetails.length) {
                                        jobData = assignData;
                                    }
                                }
                            } catch (_) {}
                        }
                        return {
                            ok: true,
                            person: match,
                            totalAssignments: persons.length,
                            jobData,
                            rawJobKeys: Object.keys(jobJson || {})
                        };
                    } catch (err) {
                        return { ok: false, error: String(err) };
                    }
                }""",
                {
                    "personId": person_id,
                    "searchEndpoint": self.cfg.person_search_endpoint,
                    "jobInfoEndpoint": self.cfg.job_info_endpoint,
                    "asOfDate": today_str,
                },
            )

            if not res or not res.get("ok"):
                err = res.get("error", "Unknown deep-check failure") if res else "No response"
                return {"ok": False, "summary": "", "error": err}

            person = res.get("person", {})
            job_data = res.get("jobData", {})
            job_details_list = job_data.get("jobDetails") or []
            if not job_details_list:
                logger.debug(
                    "SF jobDetails empty for %s (assignmentUUID=%s, rawJobKeys=%s, jobDataKeys=%s)",
                    person_id,
                    person.get("assignmentUUID"),
                    res.get("rawJobKeys"),
                    list(job_data.keys()),
                )
            latest_job = job_details_list[0] if job_details_list else {}

            assignment_id = str(person.get("assignmentId") or "").strip()
            event_detail = latest_job.get("eventReasonDetail") or {}
            event_code = event_detail.get("code") or ""
            event_label = event_detail.get("label") or ""
            job_title = latest_job.get("jobTitle") or (latest_job.get("jobCodeDetail") or {}).get("label") or ""
            job_family = (latest_job.get("customString3Detail") or {}).get("label") or ""
            manager_name = (latest_job.get("managerIdDetail") or {}).get("displayName") or ""
            country = (latest_job.get("countryOfCompanyDetail") or {}).get("label") or latest_job.get("countryCode") or ""
            pay_grade = (latest_job.get("payGradeDetail") or {}).get("code") or ""

            pending_obj = job_data.get("pendingApprovals") or {}
            pending_items = pending_obj.get("jobDetails") or []
            pending_count = int(pending_obj.get("jobDetails@count", len(pending_items)) or 0)

            parts: list[str] = []
            if event_label or event_code:
                ev = f"{event_label} ({event_code})" if (event_label and event_code) else (event_label or event_code)
                parts.append(f"Event Reason: {ev}")
            if assignment_id and assignment_id != str(person_id).strip():
                parts.append(f"Active Assignment ID: {assignment_id} (searched {person_id})")
            if job_title:
                parts.append(f"Title: {job_title}")
            if job_family:
                parts.append(f"Job Family: {job_family}")
            if manager_name:
                parts.append(f"Manager: {manager_name}")
            if country:
                parts.append(f"Country: {country}")
            if pay_grade:
                parts.append(f"Grade: {pay_grade}")
            if person.get("isContingentWorker"):
                parts.append("Contingent Worker")
            if person.get("hasMultipleEmployment"):
                parts.append("Multiple Employment")
            if person.get("hasGlobalAssignment"):
                parts.append("Global Assignment")
            if pending_count > 0:
                pending_labels = [str(p.get("label") or "Pending") for p in pending_items[:2]]
                parts.append(f"Pending Approvals ({pending_count}): {', '.join(pending_labels)}")

            return {
                "ok": True,
                "assignment_id": assignment_id or None,
                "assignment_uuid": person.get("assignmentUUID"),
                "person_id_internal": person.get("personId"),
                "total_assignments": res.get("totalAssignments", 1),
                "event_reason_code": event_code,
                "event_reason_label": event_label,
                "job_title": job_title,
                "job_family": job_family,
                "manager_name": manager_name,
                "country": country,
                "pay_grade": pay_grade,
                "is_contingent_worker": bool(person.get("isContingentWorker")),
                "has_multiple_employment": bool(person.get("hasMultipleEmployment")),
                "has_global_assignment": bool(person.get("hasGlobalAssignment")),
                "pending_approvals_count": pending_count,
                "job_details_count": len(job_details_list),
                "raw_job_keys": res.get("rawJobKeys", []),
                "summary": " | ".join(parts) if parts else "Active assignment found (no job event details)",
                "error": None,
            }
        except Exception as exc:
            logger.exception("SF deep-check failed for Person ID %s", person_id)
            return {"ok": False, "summary": "", "error": str(exc)}
