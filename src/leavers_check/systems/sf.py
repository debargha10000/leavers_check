"""SuccessFactors (SF) OData action-search and job-reason client."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from leavers_check.browser.cdp_client import CDPClient, matches_keywords
from leavers_check.config import SFConfig

logger = logging.getLogger(__name__)


def _parse_action_search_payload(res: dict[str, Any] | None) -> dict[str, Any]:
    """Extract active user status from a `queryActionSearch` response payload."""
    if not res or not res.get("ok"):
        err_msg = str(res.get("error", "Empty response from SF evaluate")) if res else "No response"
        return {
            "active": False,
            "found_name": None,
            "found_id": None,
            "total_count": 0,
            "title": None,
            "method": "FAILED",
            "error": err_msg,
        }

    data = res.get("data")
    if not isinstance(data, dict):
        return {
            "active": False,
            "found_name": None,
            "found_id": None,
            "total_count": 0,
            "title": None,
            "method": "API (queryActionSearch)",
            "error": None,
        }

    d_obj = data.get("d")
    search_vo = d_obj.get("GlobalSearchResultVO") if isinstance(d_obj, dict) else None
    peoples = search_vo.get("peoples") if isinstance(search_vo, dict) else None

    if isinstance(peoples, dict):
        total_count = int(peoples.get("totalCount", 0) or 0)
        items_obj = peoples.get("items")
        items = items_obj.get("results", []) if isinstance(items_obj, dict) else []

        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("isActive", "")).lower() != "true":
                continue

            name = item.get("name") or item.get("generalDisplayName")
            pid_ext = str(item.get("personIdExternal", "")).strip()
            kv_obj = item.get("keyValues")
            kv_list = kv_obj.get("results", []) if isinstance(kv_obj, dict) else []
            title_val = next(
                (kv.get("value") for kv in kv_list if isinstance(kv, dict) and kv.get("key") == "TITLE"),
                None,
            )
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


def _parse_job_details_payload(res: dict[str, Any] | None, person_id: str) -> dict[str, Any]:
    """Extract only the SF Event Reason from the assignment & jobDetails payload."""
    if not res or not res.get("ok"):
        err = str(res.get("error", "Unknown deep-check failure")) if res else "No response"
        return {"ok": False, "summary": "", "error": err}

    person_raw = res.get("person")
    person: dict[str, Any] = person_raw if isinstance(person_raw, dict) else {}

    job_data_raw = res.get("jobData")
    job_data: dict[str, Any] = job_data_raw if isinstance(job_data_raw, dict) else {}

    details_raw = job_data.get("jobDetails")
    job_details_list: list[Any] = details_raw if isinstance(details_raw, list) else []

    if not job_details_list:
        logger.debug(
            "SF jobDetails empty for %s (assignmentUUID=%s, rawJobKeys=%s, jobDataKeys=%s)",
            person_id,
            person.get("assignmentUUID"),
            res.get("rawJobKeys"),
            list(job_data.keys()),
        )

    first_slice = job_details_list[0] if job_details_list else {}
    latest_job: dict[str, Any] = first_slice if isinstance(first_slice, dict) else {}

    event_raw = latest_job.get("eventReasonDetail")
    event_detail: dict[str, Any] = event_raw if isinstance(event_raw, dict) else {}
    event_code = str(event_detail.get("code") or "").strip()
    event_label = str(event_detail.get("label") or "").strip()

    if event_label and event_code:
        summary = f"Event Reason: {event_label} ({event_code})"
    elif event_label or event_code:
        summary = f"Event Reason: {event_label or event_code}"
    else:
        summary = ""

    return {
        "ok": True,
        "assignment_id": str(person.get("assignmentId") or "").strip() or None,
        "assignment_uuid": person.get("assignmentUUID"),
        "event_reason_code": event_code,
        "event_reason_label": event_label,
        "job_details_count": len(job_details_list),
        "raw_job_keys": res.get("rawJobKeys", []),
        "summary": summary,
        "error": None,
    }


class SFClient:
    """Queries SuccessFactors people status and event reason using the browser session."""

    def __init__(self, cdp: CDPClient, cfg: SFConfig) -> None:
        self.cdp = cdp
        self.cfg = cfg

    async def check_employee(self, person_id: str) -> dict[str, Any]:
        """
        Query SuccessFactors `queryActionSearch` for a Person ID.

        Always returns a structured dict with an explicit `error` field so session
        expiry or HTTP failures are surfaced rather than masked as inactive.
        """
        page = await self.cdp.ensure_sf_tab()

        if matches_keywords(page.url, self.cfg.login_url_keywords):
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
            res: dict[str, Any] | None = await page.evaluate(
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
            parsed = _parse_action_search_payload(res)
            if parsed.get("error"):
                logger.warning("SF API error for %s: %s", person_id, parsed["error"])
            return parsed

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
        Fetch the SuccessFactors Event Reason for a Scenario 3 employee.

        Step 1: Resolve `assignmentUUID` via `/rest/foundation/search/v1/persons/$query`.
        Step 2: Fetch `jobDetails` (specifically `eventReasonDetail`) via `PPXJobInfoJobFields`
                (with fallback to `/rest/workforce/v1/assignments/{assignmentUUID}`).
        """
        page = await self.cdp.ensure_sf_tab()
        today_str = datetime.now().strftime("%Y-%m-%d")

        try:
            res: dict[str, Any] | None = await page.evaluate(
                """async ({ personId, searchEndpoint, jobInfoEndpoint, asOfDate }) => {
                    const headers = {
                        'Accept': 'application/json',
                        'X-Requested-With': 'XMLHttpRequest'
                    };

                    try {
                        const selectCols = [
                            'name', 'loginName', 'title', 'assignmentUUID', 'assignmentId',
                            'personUUID', 'photoViewable', 'isActive', 'isContingentWorker',
                            'hasMultipleEmployment', 'hasGlobalAssignment'
                        ].join(',');
                        const rawBody =
                            `$search=${encodeURIComponent(personId)}` +
                            `&$filter=isActive in (true,false)` +
                            `&$select=${selectCols}`;

                        let searchResp = await fetch(searchEndpoint, {
                            method: 'POST',
                            headers: {
                                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                                ...headers
                            },
                            body: rawBody
                        });
                        if (searchResp.status === 415 || searchResp.status === 500) {
                            searchResp = await fetch(searchEndpoint, {
                                method: 'POST',
                                headers: {
                                    'Content-Type': 'text/plain; charset=UTF-8',
                                    ...headers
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

                        const match =
                            persons.find(p => String(p.assignmentId || '') === String(personId) && p.isActive) ||
                            persons.find(p => p.isActive) ||
                            persons.find(p => String(p.assignmentId || '') === String(personId)) ||
                            persons[0];

                        const assignmentUUID = match.assignmentUUID;
                        if (!assignmentUUID) {
                            return { ok: false, error: 'Missing assignmentUUID in person search response' };
                        }

                        const expand = [
                            'jobDetails($select=*;selectWhen=notNull($top=7))',
                            'pendingApprovals($expand=jobDetails($select=*;$count=true))'
                        ].join(',');
                        const jobUrl =
                            `${jobInfoEndpoint}?assignmentId=${encodeURIComponent(assignmentUUID)}` +
                            `&$at=${encodeURIComponent(asOfDate)}&$expand=${expand}`;
                        const jobResp = await fetch(jobUrl, { method: 'GET', headers });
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
                            try {
                                const assignUrl =
                                    `/rest/workforce/v1/assignments/${encodeURIComponent(assignmentUUID)}` +
                                    `?$at=${encodeURIComponent(asOfDate)}&$expand=jobDetails($select=*)`;
                                const assignResp = await fetch(assignUrl, { method: 'GET', headers });
                                const assignCT = assignResp.headers.get('content-type') || '';
                                if (assignResp.ok && assignCT.toLowerCase().includes('json')) {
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
            return _parse_job_details_payload(res, person_id)
        except Exception as exc:
            logger.exception("SF deep-check failed for Person ID %s", person_id)
            return {"ok": False, "summary": "", "error": str(exc)}
