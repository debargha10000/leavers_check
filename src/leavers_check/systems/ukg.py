"""UKG (Kronos Dimensions / WFD) employee search and termination client."""

from __future__ import annotations

import logging
import re
from typing import Any

from playwright.async_api import Frame, FrameLocator, Locator, Page

from leavers_check.browser.cdp_client import CDPClient, matches_keywords
from leavers_check.config import UKGConfig

logger = logging.getLogger(__name__)


class UKGClient:
    """Searches and updates UKG employee status records via the web UI."""

    def __init__(self, cdp: CDPClient, cfg: UKGConfig) -> None:
        self.cdp = cdp
        self.cfg = cfg

    async def _ensure_search_ready(self, page: Page) -> tuple[FrameLocator, Locator]:
        """
        Ensure the UKG Employee Search sidebar inside the configured iframe is open.

        Handles four states:
          1. Search input already visible inside the QuickFind iframe.
          2. Search results showing -> clicks the 'Show Search' toggle button.
          3. Currently on People Information (`/managePeople`) or another subpage where
             QuickFind's iframe drawer does not live -> navigates back to `home_url`.
          4. Drawer closed -> clicks the quick-find button and polls until ready.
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

        quick_find_btn = page.locator(self.cfg.ready_selector)
        on_people_editor = "managepeople" in page.url.lower()
        if on_people_editor or not await quick_find_btn.is_visible():
            logger.info(
                "Navigating back to %s home to open Employee Search sidebar...",
                self.cfg.name,
            )
            await page.goto(self.cfg.home_url, wait_until="domcontentloaded", timeout=30000)
            try:
                await page.wait_for_load_state("load", timeout=15000)
            except Exception:
                pass
            await quick_find_btn.wait_for(state="visible", timeout=15000)
            # Let AngularJS bind click handlers on the home workspace navbar before clicking.
            await page.wait_for_timeout(1500)

        logger.info(
            "Opening %s Employee Search sidebar (can take 10-20s on first load)...",
            self.cfg.name,
        )
        await quick_find_btn.click(force=True)

        retried_home = False
        for elapsed in range(self.cfg.drawer_ready_timeout_seconds):
            await page.wait_for_timeout(1000)
            if await search_input.is_visible():
                logger.info("%s sidebar search input is ready.", self.cfg.name)
                return frame, search_input
            if await show_search_btn.is_visible():
                await show_search_btn.click()
                await search_input.wait_for(state="visible", timeout=5000)
                logger.info("%s sidebar search input is ready.", self.cfg.name)
                return frame, search_input

            if await page.locator(self.cfg.iframe_selector).count() == 0:
                if elapsed in {4, 9, 14} and await quick_find_btn.is_visible():
                    if not retried_home and "home" not in page.url.lower():
                        retried_home = True
                        logger.info(
                            "QuickFind iframe not found on %s; navigating to %s home...",
                            page.url,
                            self.cfg.name,
                        )
                        await page.goto(self.cfg.home_url, wait_until="domcontentloaded", timeout=30000)
                        try:
                            await page.wait_for_load_state("load", timeout=15000)
                        except Exception:
                            pass
                        await quick_find_btn.wait_for(state="visible", timeout=15000)
                        await page.wait_for_timeout(1500)
                    else:
                        logger.debug(
                            "QuickFind iframe not attached after %ds; re-clicking search button...",
                            elapsed + 1,
                        )
                    await quick_find_btn.click(force=True)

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

        if matches_keywords(page.url, self.cfg.login_url_keywords):
            return {
                "active": False,
                "found_name": None,
                "found_id": None,
                "total_count": 0,
                "error": f"UKG session redirected to login ({page.url})",
            }

        try:
            frame, search_input = await self._ensure_search_ready(page)

            await search_input.click()
            await search_input.fill("")
            await search_input.fill(person_id)

            search_btn = frame.locator(self.cfg.search_button_selector).first
            btn_ready = False
            for attempt in range(15):
                if await search_btn.is_visible() and not await search_btn.is_disabled():
                    btn_ready = True
                    break
                # If AngularJS missed .fill() on a slow/managed browser, re-enter via keystrokes.
                if attempt == 4:
                    await search_input.fill("")
                    await search_input.press_sequentially(person_id, delay=25)
                await page.wait_for_timeout(200)

            if btn_ready:
                await search_btn.scroll_into_view_if_needed()
                await search_btn.click()
                await page.wait_for_timeout(500)
                # If the click only focused the button (e.g. corporate DPI/browser policy)
                # and no matching result or loading state appeared yet, also press Enter on the input.
                slats_check = frame.locator(self.cfg.slat_selector).filter(has_text=person_id)
                if await slats_check.count() == 0:
                    await search_input.click()
                    await search_input.press("Enter")
            else:
                logger.warning(
                    "UKG Search button remained disabled/hidden for Person ID %s; pressing Enter fallback.",
                    person_id,
                )
                await search_input.click()
                await search_input.press("Enter")

            slats = frame.locator(self.cfg.slat_selector)
            count_locator = frame.locator(self.cfg.totals_counter_selector).first
            max_wait_ms = max(self.cfg.search_wait_ms, 8000)
            elapsed_ms = 0
            min_wait_ms = min(1000, self.cfg.search_wait_ms)
            if min_wait_ms > 0:
                await page.wait_for_timeout(min_wait_ms)
                elapsed_ms += min_wait_ms

            while elapsed_ms < max_wait_ms:
                if await slats.filter(has_text=person_id).count() > 0:
                    break
                if elapsed_ms >= self.cfg.search_wait_ms:
                    if await count_locator.is_visible():
                        cnt_txt = await count_locator.inner_text()
                        if "[0]" in cnt_txt or await slats.count() == 0:
                            break
                    elif await slats.count() == 0:
                        break
                await page.wait_for_timeout(250)
                elapsed_ms += 250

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

    async def _locate_people_scope(self, page: Page, selector: str) -> Page | Frame:
        """Locate the active Page or Frame hosting the People Information editor."""
        timeout_sec = self.cfg.termination.page_load_timeout_seconds
        for _ in range(timeout_sec * 2):
            try:
                if await page.locator(selector).first.is_visible():
                    return page
            except Exception:
                pass
            for child_frame in page.frames:
                if child_frame == page.main_frame:
                    continue
                try:
                    if await child_frame.locator(selector).first.is_visible():
                        return child_frame
                except Exception:
                    continue
            await page.wait_for_timeout(500)
        raise TimeoutError(
            f"People Information section ('{selector}') did not load within {timeout_sec}s"
        )

    async def _open_people_information(self, page: Page, person_id: str) -> Page | Frame:
        """Select the employee slat in quick search, navigate via Go To -> People, and expand Information."""
        t_cfg = self.cfg.termination
        frame = page.frame_locator(self.cfg.iframe_selector)
        slats = frame.locator(self.cfg.slat_selector)
        matching_slats = slats.filter(has_text=person_id)

        if await matching_slats.count() == 0:
            check_res = await self.check_employee(person_id)
            if check_res.get("error"):
                raise RuntimeError(check_res["error"])
            if not check_res.get("active"):
                raise RuntimeError(f"Employee {person_id} not found in UKG search")
            matching_slats = slats.filter(has_text=person_id)

        target_slat = matching_slats.first if await matching_slats.count() > 0 else slats.first

        # Clear any previously checked slats if an "Unselect All" control is visible
        unselect_btn = frame.locator('button:has-text("Unselect All"), div:has-text("Unselect All")').first
        checkbox = target_slat.locator(t_cfg.slat_checkbox_selector).first
        if not await checkbox.is_checked():
            if await unselect_btn.is_visible():
                try:
                    await unselect_btn.click()
                    await page.wait_for_timeout(250)
                except Exception:
                    pass
            await checkbox.click(force=True)
            await page.wait_for_timeout(300)

        goto_btn = frame.locator(t_cfg.goto_button_selector).first
        await goto_btn.wait_for(state="visible", timeout=5000)
        await goto_btn.click()

        people_opt = frame.locator(t_cfg.goto_people_selector).first
        await people_opt.wait_for(state="visible", timeout=5000)
        await people_opt.click()

        scope = await self._locate_people_scope(page, t_cfg.people_info_panel_toggle_selector)

        # Expand Information panel if collapsed (wait for #gnrlInfoUserInfoGrid inside it)
        emp_grid = scope.locator(t_cfg.emp_status_grid_selector).first
        if not await emp_grid.is_visible():
            toggle = scope.locator(t_cfg.people_info_panel_toggle_selector).first
            await toggle.scroll_into_view_if_needed()
            await toggle.click()
            await emp_grid.wait_for(state="visible", timeout=15000)

        return scope

    async def _dismiss_confirm_dialog_if_present(self, page: Page, scope: Page | Frame) -> None:
        """Click confirm/OK if UKG displays a user-status confirmation dialog."""
        t_cfg = self.cfg.termination
        for container in (scope, page):
            dialog = container.locator(t_cfg.confirm_dialog_selector).first
            try:
                if await dialog.is_visible():
                    btn = dialog.locator(
                        'button:has-text("Yes"), button:has-text("OK"), button:has-text("Confirm")'
                    ).first
                    if await btn.is_visible():
                        await btn.click()
                        await page.wait_for_timeout(400)
                        return
            except Exception:
                continue

    async def _set_jqx_status_via_widget(
        self, grid: Locator, row_index: int, target_label: str
    ) -> bool:
        """Fallback to set the status cell value via jQWidgets `jqxGrid` + Angular digest."""
        return bool(
            await grid.evaluate(
                """
                (el, args) => {
                    const $ = window.jQuery || window.$;
                    if (!$) return false;
                    const gridEl = el.classList.contains('jqx-grid')
                        ? el
                        : el.querySelector('.jqx-grid, [role="grid"]');
                    if (!gridEl) return false;
                    const $grid = $(gridEl);

                    let colField = 'status';
                    try {
                        const cols = $grid.jqxGrid('columns');
                        const records = cols && cols.records ? cols.records : [];
                        if (records[2] && records[2].datafield) {
                            colField = records[2].datafield;
                        }
                    } catch (_) {}

                    try {
                        $grid.jqxGrid('endcelledit', args.rowIndex, colField, true);
                    } catch (_) {}

                    let ok = false;
                    try {
                        $grid.jqxGrid('setcellvalue', args.rowIndex, colField, args.label);
                        $grid.trigger('cellvaluechanged');
                        ok = true;
                    } catch (_) {}

                    try {
                        if (window.angular) {
                            const ngEl = window.angular.element(el);
                            const ngScope = ngEl.isolateScope ? (ngEl.isolateScope() || ngEl.scope()) : ngEl.scope();
                            if (ngScope && ngScope.$applyAsync) {
                                ngScope.$applyAsync();
                            }
                        }
                    } catch (_) {}

                    return ok;
                }
                """,
                {"rowIndex": row_index, "label": target_label},
            )
        )

    async def _set_jqx_status_cell(
        self,
        page: Page,
        scope: Page | Frame,
        grid: Locator,
        status_cell: Locator,
        target_label: str,
        *,
        grid_name: str = "grid",
        row_index: int = 0,
    ) -> None:
        """Select `target_label` (e.g. 'Terminated') from the jqxGrid dropdown editor."""
        await status_cell.scroll_into_view_if_needed()
        await status_cell.click()
        await page.wait_for_timeout(250)

        dd_editor_sel = 'div[id^="dropdownlisteditor"]:visible'
        dd_wrapper_sel = (
            'div[id^="dropdownlistArrowdropdownlisteditor"]:visible, '
            'div[id^="dropdownlistWrapperdropdownlisteditor"]:visible, '
            'div[id^="dropdownlisteditor"]:visible'
        )
        listbox_selector = (
            'div[id^="listBoxdropdownlisteditor"]:visible .jqx-listitem-element, '
            'div.jqx-listbox:visible .jqx-listitem-element'
        )
        option_regex = re.compile(rf"^\s*{re.escape(target_label)}\s*$", re.I)

        async def _find_option() -> Locator | None:
            # Prefer the exact popup referenced by the active combobox's aria-owns attribute.
            for ctx in (grid, page, scope):
                editor = ctx.locator(dd_editor_sel).first
                try:
                    if await editor.count() > 0 and await editor.is_visible():
                        owns_id = await editor.get_attribute("aria-owns")
                        if owns_id:
                            owned_opt = (
                                page.locator(f'[id="{owns_id}"] .jqx-listitem-element')
                                .filter(has_text=option_regex)
                                .first
                            )
                            if await owned_opt.count() > 0 and await owned_opt.is_visible():
                                return owned_opt
                except Exception:
                    continue

            for ctx in (page, scope, grid):
                opt = ctx.locator(listbox_selector).filter(has_text=option_regex).first
                try:
                    if await opt.count() > 0 and await opt.is_visible():
                        return opt
                except Exception:
                    continue
            return None

        async def _open_dropdown_if_mounted() -> bool:
            for ctx in (grid, page, scope):
                dd_wrap = ctx.locator(dd_wrapper_sel).first
                try:
                    if await dd_wrap.count() > 0 and await dd_wrap.is_visible():
                        await dd_wrap.click(force=True)
                        await page.wait_for_timeout(250)
                        return True
                except Exception:
                    continue
            return False

        opt = await _find_option()
        if opt is None:
            # If clicking the cell mounted the closed combobox widget on top of it,
            # click the combobox/arrow first (do NOT dblclick status_cell underneath it).
            if await _open_dropdown_if_mounted():
                opt = await _find_option()

        if opt is None:
            # Editor didn't mount on single click; force double-click on status_cell, then open.
            try:
                await status_cell.dblclick(force=True)
                await page.wait_for_timeout(250)
            except Exception:
                pass
            opt = await _find_option()
            if opt is None and await _open_dropdown_if_mounted():
                opt = await _find_option()

        if opt is not None:
            await opt.click()
            await page.wait_for_timeout(300)
            await self._dismiss_confirm_dialog_if_present(page, scope)

            # Commit cell edit by shifting focus out of dropdown editor to a safe read-only cell
            dd_editor = grid.locator(dd_editor_sel).first
            if await dd_editor.count() > 0 and await dd_editor.is_visible():
                try:
                    readonly_cell = (
                        grid.locator('div[role="row"][id^="row"]')
                        .first.locator('div[role="gridcell"]')
                        .nth(2)
                    )
                    await readonly_cell.click()
                    await page.wait_for_timeout(200)
                except Exception:
                    await page.keyboard.press("Tab")
                    await page.wait_for_timeout(200)
        else:
            logger.warning(
                "%s status listbox for %r did not open via UI; trying jqxGrid setcellvalue fallback...",
                grid_name,
                target_label,
            )
            await self._set_jqx_status_via_widget(grid, row_index, target_label)
            await page.wait_for_timeout(300)
            await self._dismiss_confirm_dialog_if_present(page, scope)

        actual_status = (
            (await status_cell.get_attribute("title")) or (await status_cell.inner_text()) or ""
        ).strip()
        if actual_status.lower() != target_label.lower():
            logger.warning(
                "%s status cell is %r after dropdown click (expected %r); trying jqxGrid setcellvalue fallback...",
                grid_name,
                actual_status,
                target_label,
            )
            await self._set_jqx_status_via_widget(grid, row_index, target_label)
            await page.wait_for_timeout(300)
            await self._dismiss_confirm_dialog_if_present(page, scope)
            actual_status = (
                (await status_cell.get_attribute("title")) or (await status_cell.inner_text()) or ""
            ).strip()

        logger.info("%s status committed: %r (expected %r)", grid_name, actual_status, target_label)
        if actual_status.lower() != target_label.lower():
            raise RuntimeError(
                f"Could not select '{target_label}' in {grid_name} status cell "
                f"(cell still displays '{actual_status}')"
            )

    async def _set_jqx_date_via_widget(
        self, scope: Page | Frame, grid: Locator, row_index: int, termination_date: str
    ) -> bool:
        """
        Fallback to set a date cell cleanly through jQWidgets (`jqxDateTimeInput` / `jqxGrid`)
        and notify AngularJS so the People Information toolbar `Save` button enables.
        """
        parts = termination_date.strip().split("/")
        if len(parts) != 3:
            return False
        try:
            day, month, year = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            return False

        return bool(
            await grid.evaluate(
                """
                (el, args) => {
                    const $ = window.jQuery || window.$;
                    if (!$) return false;

                    const dt = new Date(args.year, args.month - 1, args.day);
                    const gridEl = el.classList.contains('jqx-grid')
                        ? el
                        : el.querySelector('.jqx-grid, [role="grid"]');

                    // 1. Update open jqxDateTimeInput widget if present
                    const editors = el.querySelectorAll('div[id^="datetimeeditor"]');
                    for (const ed of editors) {
                        const style = window.getComputedStyle(ed);
                        if (style.display !== 'none' && style.visibility !== 'hidden') {
                            try {
                                $(ed).jqxDateTimeInput('setDate', dt);
                                $(ed).trigger('change');
                            } catch (_) {}
                        }
                    }

                    if (!gridEl) return false;
                    const $grid = $(gridEl);
                    let colField = 'effectiveDate';
                    try {
                        const cols = $grid.jqxGrid('columns');
                        const records = cols && cols.records ? cols.records : [];
                        if (records[3] && records[3].datafield) {
                            colField = records[3].datafield;
                        }
                    } catch (_) {}

                    try {
                        $grid.jqxGrid('endcelledit', args.rowIndex, colField, false);
                    } catch (_) {}

                    let cur = null;
                    try {
                        cur = $grid.jqxGrid('getcellvalue', args.rowIndex, colField);
                    } catch (_) {}

                    const targetVal = (cur instanceof Date) ? dt : args.dateStr;
                    let ok = false;
                    try {
                        $grid.jqxGrid('setcellvalue', args.rowIndex, colField, targetVal);
                        $grid.trigger('cellvaluechanged');
                        ok = true;
                    } catch (_) {}

                    try {
                        if (window.angular) {
                            const ngEl = window.angular.element(el);
                            const ngScope = ngEl.isolateScope ? (ngEl.isolateScope() || ngEl.scope()) : ngEl.scope();
                            if (ngScope && ngScope.$applyAsync) {
                                ngScope.$applyAsync();
                            }
                        }
                    } catch (_) {}

                    return ok;
                }
                """,
                {
                    "rowIndex": row_index,
                    "day": day,
                    "month": month,
                    "year": year,
                    "dateStr": termination_date,
                },
            )
        )

    async def _set_jqx_date_cell(
        self,
        page: Page,
        scope: Page | Frame,
        grid: Locator,
        date_cell: Locator,
        termination_date: str,
        *,
        grid_name: str = "grid",
        row_index: int = 0,
    ) -> None:
        """Enter `termination_date` (DD/MM/YYYY) into the jqxGrid Effective Date cell and verify it."""
        await date_cell.scroll_into_view_if_needed()
        await date_cell.click()
        await page.wait_for_timeout(250)

        input_sel = (
            'input[id^="inputdatetimeeditor"]:visible, '
            'input[type="textarea"]:visible, '
            'input[type="text"]:visible, '
            'input:not([type]):visible, '
            'textarea:visible'
        )
        grid_input = grid.locator(input_sel).first
        page_input = page.locator('input[id^="inputdatetimeeditor"]:visible').first
        if not await grid_input.is_visible():
            if await page_input.is_visible():
                grid_input = page_input
            else:
                try:
                    await date_cell.dblclick(force=True)
                    await page.wait_for_timeout(250)
                except Exception:
                    pass
                if not await grid_input.is_visible() and await page_input.is_visible():
                    grid_input = page_input

        # Digits only (DDMMYYYY) avoid '/' advancing twice in masked jqxDateTimeInput fields.
        digits_only = re.sub(r"\D", "", termination_date)

        if await grid_input.is_visible():
            # Click near the left edge of the cell input so the caret lands in the DD segment.
            try:
                await grid_input.click(position={"x": 8, "y": 15})
            except Exception:
                await grid_input.click()
            await grid_input.press("Home")
            await page.keyboard.type(digits_only or termination_date, delay=35)
            await page.wait_for_timeout(150)

            try:
                typed_val = (await grid_input.input_value()).strip()
            except Exception:
                typed_val = ""
            logger.info("%s date input value after typing: %r", grid_name, typed_val)

            if typed_val != termination_date:
                await self._set_jqx_date_via_widget(scope, grid, row_index, termination_date)
                await page.wait_for_timeout(150)
        else:
            await page.keyboard.press("Home")
            await page.keyboard.type(digits_only or termination_date, delay=35)

        await page.keyboard.press("Enter")
        await page.wait_for_timeout(250)

        if await grid_input.is_visible():
            await page.keyboard.press("Tab")
            await page.wait_for_timeout(250)

        if await grid_input.is_visible():
            # Focus a neutral read-only cell instead of a sortable column header to commit edit cleanly.
            try:
                readonly_cell = (
                    grid.locator('div[role="row"][id^="row"]').first.locator('div[role="gridcell"]').nth(2)
                )
                await readonly_cell.click()
                await page.wait_for_timeout(250)
            except Exception:
                pass

        await self._dismiss_confirm_dialog_if_present(page, scope)

        actual_date = (
            (await date_cell.get_attribute("title")) or (await date_cell.inner_text()) or ""
        ).strip()
        if actual_date != termination_date:
            logger.warning(
                "%s cell still shows %r after UI edit (expected %r); trying jqxGrid setcellvalue fallback...",
                grid_name,
                actual_date,
                termination_date,
            )
            await self._set_jqx_date_via_widget(scope, grid, row_index, termination_date)
            await page.wait_for_timeout(350)
            await self._dismiss_confirm_dialog_if_present(page, scope)
            actual_date = (
                (await date_cell.get_attribute("title")) or (await date_cell.inner_text()) or ""
            ).strip()

        logger.info("%s cell value committed: %r (expected %r)", grid_name, actual_date, termination_date)
        if actual_date != termination_date:
            raise RuntimeError(
                f"Failed to update {grid_name} Effective Date to '{termination_date}' "
                f"(cell still displays '{actual_date}')"
            )

    async def _read_grid_rows(self, grid: Locator) -> list[dict[str, Any]]:
        """Read status, date, and editability of rows inside a jqxGrid."""
        rows_loc = grid.locator('div[role="row"][id^="row"]')
        count = await rows_loc.count()
        parsed: list[dict[str, Any]] = []
        for idx in range(count):
            row = rows_loc.nth(idx)
            cells = row.locator('div[role="gridcell"]')
            if await cells.count() < 4:
                continue
            status_cell = cells.nth(2)
            date_cell = cells.nth(3)
            status_text = (
                (await status_cell.get_attribute("title"))
                or (await status_cell.inner_text())
                or ""
            ).strip()
            date_text = (
                (await date_cell.get_attribute("title"))
                or (await date_cell.inner_text())
                or ""
            ).strip()
            status_cls = await status_cell.get_attribute("class") or ""
            date_cls = await date_cell.get_attribute("class") or ""
            parsed.append(
                {
                    "index": idx,
                    "row": row,
                    "status_cell": status_cell,
                    "date_cell": date_cell,
                    "status": status_text,
                    "date": date_text,
                    "status_editable": "grid-cell-disabled" not in status_cls,
                    "date_editable": "grid-cell-disabled" not in date_cls,
                }
            )
        return parsed

    async def _update_status_grid(
        self,
        page: Page,
        scope: Page | Frame,
        grid_selector: str,
        grid_name: str,
        termination_date: str,
    ) -> dict[str, Any]:
        """Update either Employment Status or User Account Status grid to Terminated."""
        t_cfg = self.cfg.termination
        grid = scope.locator(grid_selector).first
        await grid.wait_for(state="visible", timeout=10000)
        await grid.scroll_into_view_if_needed()

        # Wait for jqxGrid to finish rendering its data rows after the Information panel expands
        first_row = grid.locator('div[role="row"][id^="row"]').first
        await first_row.wait_for(state="attached", timeout=15000)
        await page.wait_for_timeout(400)

        rows = await self._read_grid_rows(grid)
        logger.info(
            "%s rows detected: %s",
            grid_name,
            [(r["status"], r["date"], r["date_editable"]) for r in rows],
        )

        term_lower = t_cfg.terminated_status_label.lower()
        inact_lower = t_cfg.inactive_status_label.lower()

        # 1. Edit the LAST existing Terminated row (do not add a new row when one exists)
        for item in reversed(rows):
            if item["status"].lower() == term_lower:
                if not item["date_editable"]:
                    raise RuntimeError(
                        f"Last Terminated row in {grid_name} is locked/read-only (date={item['date']!r})"
                    )
                old_date = item["date"]
                if old_date == termination_date:
                    return {
                        "grid": grid_name,
                        "action": "ALREADY_TERMINATED",
                        "old_status": item["status"],
                        "old_date": old_date,
                    }
                await self._set_jqx_date_cell(
                    page,
                    scope,
                    grid,
                    item["date_cell"],
                    termination_date,
                    grid_name=grid_name,
                    row_index=item["index"],
                )
                return {
                    "grid": grid_name,
                    "action": "DATE_UPDATED",
                    "old_status": item["status"],
                    "old_date": old_date,
                }

        # 2. Existing editable Inactive row -> switch to Terminated and confirm/update date
        for item in reversed(rows):
            if item["status"].lower() == inact_lower and item["status_editable"]:
                old_date = item["date"]
                await self._set_jqx_status_cell(
                    page,
                    scope,
                    grid,
                    item["status_cell"],
                    t_cfg.terminated_status_label,
                    grid_name=grid_name,
                    row_index=item["index"],
                )
                refreshed = await self._read_grid_rows(grid)
                target = refreshed[item["index"]]
                await self._set_jqx_date_cell(
                    page,
                    scope,
                    grid,
                    target["date_cell"],
                    termination_date,
                    grid_name=grid_name,
                    row_index=target["index"],
                )
                return {
                    "grid": grid_name,
                    "action": "DATE_UPDATED" if old_date and old_date != termination_date else "TERMINATED",
                    "old_status": item["status"],
                    "old_date": old_date,
                }

        # 3. Empty editable row
        empty_row = next(
            (r for r in rows if r["status"] == "" and r["status_editable"]),
            None,
        )
        if empty_row is None:
            add_btn = grid.locator('div.iconBtn[title="Add Row"]').first
            if not await add_btn.is_visible():
                raise RuntimeError(f"No empty row or Add Row button found in {grid_name}")
            await add_btn.click()
            await page.wait_for_timeout(300)
            rows = await self._read_grid_rows(grid)
            empty_row = next(
                (r for r in reversed(rows) if r["status"] == "" and r["status_editable"]),
                None,
            )
            if empty_row is None:
                raise RuntimeError(f"Failed to create an editable row in {grid_name}")

        await self._set_jqx_status_cell(
            page,
            scope,
            grid,
            empty_row["status_cell"],
            t_cfg.terminated_status_label,
            grid_name=grid_name,
            row_index=empty_row["index"],
        )
        refreshed = await self._read_grid_rows(grid)
        target = refreshed[empty_row["index"]]
        await self._set_jqx_date_cell(
            page,
            scope,
            grid,
            target["date_cell"],
            termination_date,
            grid_name=grid_name,
            row_index=target["index"],
        )
        return {
            "grid": grid_name,
            "action": "TERMINATED",
            "old_status": "",
            "old_date": "",
        }

    async def terminate_employee(self, person_id: str, termination_date: str) -> dict[str, Any]:
        """
        Mark a Scenario 2 employee as Terminated in both Employment Status and User Account Status.

        Handles:
          - Adding/filling Terminated + Effective Date on empty rows.
          - Fixing future-dated / mismatched existing Terminated dates in UKG.
          - Converting an editable Inactive status row to Terminated and confirming the date.
        """
        t_cfg = self.cfg.termination
        page = await self.cdp.ensure_ukg_tab()

        try:
            scope = await self._open_people_information(page, person_id)
            emp_res = await self._update_status_grid(
                page, scope, t_cfg.emp_status_grid_selector, "Employment Status", termination_date
            )
            user_res = await self._update_status_grid(
                page, scope, t_cfg.user_status_grid_selector, "User Account Status", termination_date
            )

            actions = {emp_res["action"], user_res["action"]}
            if actions == {"ALREADY_TERMINATED"}:
                overall_action = "ALREADY_TERMINATED"
            else:
                save_btn = scope.locator(t_cfg.save_button_selector).first
                if not await save_btn.is_visible():
                    save_btn = page.locator(t_cfg.save_button_selector).first
                await save_btn.wait_for(state="visible", timeout=5000)
                for _ in range(10):
                    if not await save_btn.is_disabled():
                        break
                    await page.wait_for_timeout(500)
                if await save_btn.is_disabled():
                    raise RuntimeError(
                        "UKG Save button remained disabled after updating statuses (no pending changes detected)"
                    )
                await save_btn.click()
                await page.wait_for_timeout(1500)
                await self._dismiss_confirm_dialog_if_present(page, scope)
                await page.wait_for_timeout(1500)

                overall_action = "DATE_UPDATED" if "DATE_UPDATED" in actions else "TERMINATED"

            old_dates = sorted(
                {
                    str(r["old_date"])
                    for r in (emp_res, user_res)
                    if r.get("old_date") and r["old_date"] != termination_date
                }
            )
            old_statuses = sorted(
                {str(r["old_status"]) for r in (emp_res, user_res) if r.get("old_status")}
            )

            return {
                "ok": True,
                "action": overall_action,
                "emp_status_result": emp_res,
                "user_status_result": user_res,
                "old_dates": old_dates,
                "old_statuses": old_statuses,
                "new_date": termination_date,
                "error": None,
            }

        except Exception as exc:
            logger.exception("UKG termination failed for Person ID %s", person_id)
            return {
                "ok": False,
                "action": "FAILED",
                "emp_status_result": None,
                "user_status_result": None,
                "old_dates": [],
                "old_statuses": [],
                "new_date": termination_date,
                "error": str(exc),
            }
