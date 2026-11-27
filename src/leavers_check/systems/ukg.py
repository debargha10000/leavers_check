"""UKG (Kronos Dimensions / WFD) employee search client."""

from __future__ import annotations

import logging
import re
from typing import Any

from playwright.async_api import FrameLocator, Locator, Page

from leavers_check.browser.cdp_client import CDPClient, _matches_keywords
from leavers_check.config import UKGConfig

logger = logging.getLogger(__name__)


class UKGClient:
    """Searches UKG employee records via the quick-find sidebar."""

    def __init__(self, cdp: CDPClient, cfg: UKGConfig):
        self.cdp = cdp
        self.cfg = cfg

    async def _ensure_search_ready(self, page: Page) -> tuple[FrameLocator, Locator]:
        """
        Ensure the UKG Employee Search sidebar inside the configured iframe is open.

        Handles three states:
          1. Search input already visible.
          2. Search results showing -> clicks the 'Show Search' toggle button.
          3. Drawer closed -> clicks the quick-find button and polls until ready.
        """
        await page.bring_to_front()
        frame = page.frame_locator(self.cfg.iframe_selector)
        search_input = frame.locator(self.cfg.search_input_selector)
        show_search_btn = frame.locator(self.cfg.show_search_button_selector)

        if await search_input.is_visible():
            return frame, search_input

        if await show_search_btn.is_visible():
            await show_search_btn.click()
            await search_input.wait_for(state="visible", timeout=5000)
            return frame, search_input

        logger.info(
            "Opening %s Employee Search sidebar (can take 10-20s on first load)...",
            self.cfg.name,
        )
        quick_find_btn = page.locator(self.cfg.ready_selector)
        await quick_find_btn.click(force=True)

        for _ in range(self.cfg.drawer_ready_timeout_seconds):
            await page.wait_for_timeout(1000)
            if await search_input.is_visible():
                logger.info("%s sidebar search input is ready.", self.cfg.name)
                return frame, search_input
            if await show_search_btn.is_visible():
                await show_search_btn.click()
                await search_input.wait_for(state="visible", timeout=5000)
                logger.info("%s sidebar search input is ready.", self.cfg.name)
                return frame, search_input

        raise TimeoutError(
            f"{self.cfg.name} Employee Search sidebar did not become ready after "
            f"{self.cfg.drawer_ready_timeout_seconds}s"
        )

    async def check_employee(self, person_id: str) -> dict[str, Any]:
        """
        Search UKG for a Person ID and return structured status details.

        Returns:
            Dict with keys: active, found_name, found_id, total_count, error.
        """
        page = await self.cdp.ensure_ukg_tab()

        if _matches_keywords(page.url, self.cfg.login_url_keywords):
            return {
                "active": False,
                "found_name": None,
                "found_id": None,
                "total_count": 0,
                "error": f"UKG session redirected to login ({page.url})",
            }

        try:
            frame, search_input = await self._ensure_search_ready(page)

            await search_input.fill("")
            await search_input.fill(person_id)

            search_btn = frame.locator(self.cfg.search_button_selector)
            if await search_btn.is_visible() and not await search_btn.is_disabled():
                await search_btn.click()
            else:
                await search_input.press("Enter")

            await page.wait_for_timeout(self.cfg.search_wait_ms)

            total_count = 0
            count_locator = frame.locator(self.cfg.totals_counter_selector).first
            if await count_locator.is_visible():
                count_text = await count_locator.inner_text()
                match = re.search(r"\[(\d+)\]", count_text)
                if match:
                    total_count = int(match.group(1))

            slats = frame.locator(self.cfg.slat_selector)
            slat_count = await slats.count()
            is_active = (total_count > 0) or (slat_count > 0)

            found_name = None
            found_id = None
            if is_active and slat_count > 0:
                matching_slats = slats.filter(has_text=person_id)
                target_slat = (
                    matching_slats.first if await matching_slats.count() > 0 else slats.first
                )
                name_elem = target_slat.locator(self.cfg.slat_name_selector)
                if await name_elem.count() > 0 and await name_elem.first.is_visible():
                    found_name = (await name_elem.first.inner_text()).strip()

                id_elem = target_slat.locator("[title]").filter(has_text=person_id)
                if await id_elem.count() > 0 or await matching_slats.count() > 0:
                    found_id = person_id

            return {
                "active": is_active,
                "found_name": found_name,
                "found_id": found_id,
                "total_count": max(total_count, slat_count),
                "error": None,
            }

        except Exception as exc:
            logger.exception("UKG check failed for Person ID %s", person_id)
            return {
                "active": False,
                "found_name": None,
                "found_id": None,
                "total_count": 0,
                "error": str(exc),
            }
