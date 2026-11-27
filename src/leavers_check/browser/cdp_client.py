"""CDP session manager: connects to browser, opens/matches tabs, assists login, and cleans up."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from urllib.parse import urlparse

from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from leavers_check.config import (
    BrowserConfig,
    CredentialsConfig,
    SFConfig,
    SystemsConfig,
    UKGConfig,
)

logger = logging.getLogger(__name__)


def matches_keywords(text: str, keywords: Iterable[str]) -> bool:
    """Return True if any non-empty keyword appears case-insensitively in `text`."""
    lowered = text.lower()
    return any(kw.lower() in lowered for kw in keywords if kw)


def _is_blank_url(url: str | None) -> bool:
    """Return True if a tab has not navigated away from a blank/new-tab URL."""
    if not url:
        return True
    cleaned = url.strip().lower()
    return cleaned in {"about:blank", "chrome://newtab/", "edge://newtab/"} or cleaned.startswith(
        "about:blank#"
    )


def _url_host(url: str | None) -> str:
    if not url:
        return ""
    return (urlparse(url).hostname or "").strip().lower()


class CDPClient:
    """Manages a Playwright CDP connection and the target application tabs."""

    def __init__(
        self,
        browser_cfg: BrowserConfig,
        systems_cfg: SystemsConfig,
        credentials_cfg: CredentialsConfig | None = None,
    ):
        self.browser_cfg = browser_cfg
        self.systems_cfg = systems_cfg
        self.credentials_cfg = credentials_cfg or CredentialsConfig()
        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.created_context: BrowserContext | None = None
        self.opened_pages: list[Page] = []
        self.ukg_page: Page | None = None
        self.sf_page: Page | None = None
        self._submitted_prompts: set[tuple[int, str]] = set()
        self._browser_closed: bool = False

    @property
    def browser_closed(self) -> bool:
        """Return True if cleanup sent CDP Browser.close during this session."""
        return self._browser_closed

    async def connect(self) -> None:
        """Connect over CDP to the running browser and locate any already-open tabs."""
        self.playwright = await async_playwright().start()
        try:
            self.browser = await self.playwright.chromium.connect_over_cdp(
                self.browser_cfg.cdp_url,
                timeout=self.browser_cfg.connect_timeout_ms,
            )
        except Exception as exc:
            await self.close()
            raise ConnectionError(
                f"Could not connect to browser CDP at {self.browser_cfg.cdp_url}: {exc}"
            ) from exc

        if not self.browser.contexts:
            await self.close()
            raise RuntimeError("Connected to browser, but no browser context is available.")

        if self.browser_cfg.incognito:
            # Over CDP, contexts[0] is Chromium's default non-incognito profile.
            # Prefer an existing secondary/OTR context if present; otherwise create a fresh
            # isolated Incognito context via Target.createBrowserContext.
            if len(self.browser.contexts) > 1:
                self.context = self.browser.contexts[-1]
            elif self.browser.contexts[0].pages and any(
                not _is_blank_url(p.url) for p in self.browser.contexts[0].pages
            ):
                self.context = self.browser.contexts[0]
            else:
                self.created_context = await self.browser.new_context()
                self.context = self.created_context
        else:
            self.context = self.browser.contexts[0]

        await self._discover_existing_tabs(log_summary=True)

    async def _page_matches(
        self,
        page: Page,
        home_url: str,
        url_keywords: list[str],
        title_keywords: list[str],
        excluded_hosts: list[str],
    ) -> bool:
        """
        Match an existing tab to a system while respecting environment boundaries.

        Prevents a UAT run from attaching to an already-open PRD tab (and vice versa).
        """
        if page.is_closed() or _is_blank_url(page.url):
            return False

        page_host = _url_host(page.url)
        if page_host and page_host in excluded_hosts:
            return False

        expected_host = _url_host(home_url)
        if expected_host and not expected_host.endswith(".example.com"):
            if page_host == expected_host:
                return True
            if matches_keywords(page.url, url_keywords):
                return False
            return False

        if matches_keywords(page.url, url_keywords):
            return True
        try:
            title = await page.title()
        except Exception:
            title = ""
        return matches_keywords(title, title_keywords)

    def _is_better_tab(
        self,
        current: Page | None,
        candidate: Page,
        login_keywords: list[str],
    ) -> bool:
        """Prefer non-blank, non-login tabs over blank or SSO-redirect tabs."""
        if current is None or current.is_closed() or _is_blank_url(current.url):
            return True
        current_is_login = matches_keywords(current.url, login_keywords)
        candidate_is_login = matches_keywords(candidate.url, login_keywords)
        return current_is_login and not candidate_is_login

    async def _discover_existing_tabs(self, log_summary: bool = False) -> None:
        """Scan open pages in the active context (and all contexts if non-incognito)."""
        if not self.browser:
            return

        if self.ukg_page and (
            self.ukg_page.is_closed()
            or _url_host(self.ukg_page.url) in self.systems_cfg.other_env_ukg_hosts
        ):
            self.ukg_page = None
        if self.sf_page and (
            self.sf_page.is_closed()
            or _url_host(self.sf_page.url) in self.systems_cfg.other_env_sf_hosts
        ):
            self.sf_page = None

        contexts_to_scan = (
            [self.context] if (self.browser_cfg.incognito and self.context) else self.browser.contexts
        )

        total_tabs = 0
        for ctx in contexts_to_scan:
            for page in ctx.pages:
                total_tabs += 1
                if await self._page_matches(
                    page,
                    self.systems_cfg.ukg.home_url,
                    self.systems_cfg.ukg.url_match_keywords,
                    self.systems_cfg.ukg.title_match_keywords,
                    self.systems_cfg.other_env_ukg_hosts,
                ):
                    if self._is_better_tab(
                        self.ukg_page, page, self.systems_cfg.ukg.login_url_keywords
                    ):
                        self.ukg_page = page
                elif await self._page_matches(
                    page,
                    self.systems_cfg.sf.home_url,
                    self.systems_cfg.sf.url_match_keywords,
                    self.systems_cfg.sf.title_match_keywords,
                    self.systems_cfg.other_env_sf_hosts,
                ):
                    if self._is_better_tab(
                        self.sf_page, page, self.systems_cfg.sf.login_url_keywords
                    ):
                        self.sf_page = page

        if log_summary:
            logger.info(
                "CDP connected (%d open tabs). UKG tab: %s | SF tab: %s",
                total_tabs,
                "FOUND" if self.ukg_page else "NOT FOUND",
                "FOUND" if self.sf_page else "NOT FOUND",
            )

    def _track_opened_page(self, page: Page) -> None:
        if page not in self.opened_pages:
            self.opened_pages.append(page)

    async def _navigate_tab(self, page: Page, name: str, url: str) -> Page:
        """Navigate an existing or newly opened tab, retrying once if stuck on about:blank."""
        for attempt in range(2):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception as exc:
                logger.warning(
                    "Initial navigation for %s (attempt %d) returned warning: %s",
                    name,
                    attempt + 1,
                    exc,
                )
            if not _is_blank_url(page.url):
                return page
            await asyncio.sleep(1.5)
        return page

    async def _open_tab(self, name: str, url: str) -> Page:
        if not self.context:
            raise RuntimeError("Browser context is not initialized.")
        logger.info("Opening %s tab: %s", name, url)
        reusable = next(
            (
                p
                for p in self.context.pages
                if not p.is_closed()
                and _is_blank_url(p.url)
                and p is not self.ukg_page
                and p is not self.sf_page
            ),
            None,
        )
        page = reusable if reusable is not None else await self.context.new_page()
        self._track_opened_page(page)
        return await self._navigate_tab(page, name, url)

    async def _ensure_system_tab(self, attr_name: str, name: str, home_url: str) -> Page:
        """Return a system tab, re-discovering or navigating if missing, closed, or blank."""
        page: Page | None = getattr(self, attr_name)
        if page and not page.is_closed() and not _is_blank_url(page.url):
            return page

        stale_blank = page if (page and not page.is_closed()) else None
        await self._discover_existing_tabs()
        page = getattr(self, attr_name)
        if page and not page.is_closed() and not _is_blank_url(page.url):
            return page

        if stale_blank is not None:
            logger.info("Re-navigating blank %s tab to %s", name, home_url)
            self._track_opened_page(stale_blank)
            navigated = await self._navigate_tab(stale_blank, name, home_url)
            setattr(self, attr_name, navigated)
            return navigated

        opened = await self._open_tab(name, home_url)
        setattr(self, attr_name, opened)
        return opened

    async def ensure_ukg_tab(self) -> Page:
        """Return the UKG tab, re-discovering or opening it if missing, closed, or blank."""
        return await self._ensure_system_tab(
            "ukg_page", self.systems_cfg.ukg.name, self.systems_cfg.ukg.home_url
        )

    async def ensure_sf_tab(self) -> Page:
        """Return the SuccessFactors tab, re-discovering or opening it if missing, closed, or blank."""
        return await self._ensure_system_tab(
            "sf_page", self.systems_cfg.sf.name, self.systems_cfg.sf.home_url
        )

    async def ensure_required_tabs(self, open_ukg: bool = True, open_sf: bool = True) -> None:
        """Ensure required application tabs are open in the browser."""
        if open_ukg:
            await self.ensure_ukg_tab()
        if open_sf:
            await self.ensure_sf_tab()

    async def _try_sf_company_id(self, page: Page) -> bool:
        """Fill and submit the SuccessFactors Company ID prompt if configured and visible."""
        company_id = self.systems_cfg.sf.company_id.strip()
        if not company_id or page.is_closed():
            return False

        key = (id(page), f"company:{page.url}")
        if key in self._submitted_prompts:
            return False

        selectors = list(self.systems_cfg.sf.company_id_selectors)
        target_input = None
        for sel in selectors:
            loc = page.locator(sel).first
            try:
                if await loc.is_visible():
                    target_input = loc
                    break
            except Exception:
                continue

        # Fallback: page text asks for "Company ID" and shows a single empty text input
        if target_input is None:
            try:
                body_text = (await page.locator("body").inner_text(timeout=1500)).lower()
                if "company id" in body_text:
                    text_inputs = page.locator('input[type="text"], input:not([type])')
                    if await text_inputs.count() == 1 and await text_inputs.first.is_visible():
                        target_input = text_inputs.first
            except Exception:
                pass

        if target_input is None:
            return False

        try:
            current_val = (await target_input.input_value()).strip()
            if current_val and current_val.lower() != company_id.lower():
                await target_input.fill("")
            if not current_val or current_val.lower() != company_id.lower():
                await target_input.fill(company_id)

            logger.info("Auto-filling SuccessFactors Company ID '%s'...", company_id)
            self._submitted_prompts.add(key)

            submit_btn = page.locator(
                'button[type="submit"], input[type="submit"], button:has-text("Submit"), button:has-text("Continue")'
            ).first
            if await submit_btn.is_visible():
                await submit_btn.click()
            else:
                await target_input.press("Enter")

            await asyncio.sleep(2.0)
            return True
        except Exception as exc:
            logger.debug("SF Company ID auto-fill skipped/failed: %s", exc)
            return False

    async def _try_sso_email_prefill(self, page: Page, login_keywords: list[str]) -> bool:
        """
        Optionally select the matching account tile or fill email on SSO login screens.

        Never submits passwords or MFA codes; pauses for the user to complete those.
        """
        email = self.credentials_cfg.email.strip()
        if not self.credentials_cfg.auto_fill_sso or not email or page.is_closed():
            return False

        if not matches_keywords(page.url, login_keywords):
            return False

        # 1. Microsoft / SSO account picker tile matching configured email
        parsed_login = urlparse(page.url or "")
        login_scope = f"{parsed_login.netloc}{parsed_login.path}".lower()
        tile_key = (id(page), f"tile:{login_scope}")
        if tile_key not in self._submitted_prompts:
            tile_selectors = [
                f'[data-test-id="{email}"]',
                f'[data-test-id="{email.lower()}"]',
                f'div.tile[role="button"]:has-text("{email}")',
                f'[role="button"]:has-text("{email}")',
            ]
            for sel in tile_selectors:
                try:
                    tile = page.locator(sel).first
                    if await tile.is_visible():
                        logger.info("Selecting SSO account tile for %s...", email)
                        self._submitted_prompts.add(tile_key)
                        await tile.click()
                        await asyncio.sleep(1.5)
                        return True
                except Exception:
                    continue

        # 2. Email / username input field
        email_key = (id(page), f"email:{login_scope}")
        if email_key in self._submitted_prompts:
            return False

        # Do not auto-resubmit if an error banner is already shown
        try:
            err_loc = page.locator('#usernameError, .alert-error, [role="alert"]').first
            if await err_loc.is_visible():
                return False
        except Exception:
            pass

        email_selectors = [
            'input[name="loginfmt"]',
            "#i0116",
            'input[type="email"]',
            'input[name="j_username"]',
            'input[name="username"]',
            'input[placeholder*="Email" i]',
        ]
        for sel in email_selectors:
            try:
                inp = page.locator(sel).first
                if await inp.is_visible():
                    existing = (await inp.input_value()).strip()
                    if not existing:
                        await inp.fill(email)
                    elif existing.lower() != email.lower():
                        await inp.fill(email)
                    else:
                        # Already populated; do not spam Enter if user is editing
                        return False

                    logger.info("Auto-filling SSO email '%s'...", email)
                    self._submitted_prompts.add(email_key)
                    next_btn = page.locator(
                        '#idSIButton9, input[type="submit"], button[type="submit"], button:has-text("Next")'
                    ).first
                    if await next_btn.is_visible():
                        await next_btn.click()
                    else:
                        await inp.press("Enter")
                    await asyncio.sleep(1.5)
                    return True
            except Exception:
                continue

        return False

    async def _assist_login_prompts(self, require_ukg: bool, require_sf: bool) -> None:
        """Attempt configured SF Company ID and SSO email prefill on pending auth pages."""
        if require_sf and self.sf_page and not self.sf_page.is_closed():
            acted = await self._try_sf_company_id(self.sf_page)
            if acted:
                await asyncio.sleep(1.0)
            await self._try_sso_email_prefill(self.sf_page, self.systems_cfg.sf.login_url_keywords)

        if require_ukg and self.ukg_page and not self.ukg_page.is_closed():
            await self._try_sso_email_prefill(
                self.ukg_page, self.systems_cfg.ukg.login_url_keywords
            )

    async def is_ukg_authenticated(self) -> tuple[bool, str]:
        """Check whether the UKG tab is past SSO/login and displays the workspace UI."""
        ukg_cfg: UKGConfig = self.systems_cfg.ukg
        page = await self.ensure_ukg_tab()
        url = page.url or ""

        if matches_keywords(url, ukg_cfg.login_url_keywords):
            return False, f"UKG tab is on a login/SSO page ({url})."

        if not matches_keywords(url, ukg_cfg.url_match_keywords):
            return False, f"UKG tab is not on a UKG URL ({url})."

        try:
            ready = await page.locator(ukg_cfg.ready_selector).first.is_visible()
            if ready:
                return True, "Ready"
            frame = page.frame_locator(ukg_cfg.iframe_selector)
            if await frame.locator(ukg_cfg.search_input_selector).is_visible():
                return True, "Ready"
            if await frame.locator(ukg_cfg.show_search_button_selector).is_visible():
                return True, "Ready"
        except Exception as exc:
            logger.debug("UKG readiness check exception: %s", exc)

        return False, f"UKG workspace element '{ukg_cfg.ready_selector}' is not visible yet."

    async def is_sf_authenticated(self) -> tuple[bool, str]:
        """Check whether the SuccessFactors tab is authenticated and API-accessible."""
        sf_cfg: SFConfig = self.systems_cfg.sf
        page = await self.ensure_sf_tab()
        url = page.url or ""

        if matches_keywords(url, sf_cfg.login_url_keywords):
            return False, f"SuccessFactors tab is on a login/SSO page ({url})."

        if not matches_keywords(url, sf_cfg.url_match_keywords):
            return False, f"SuccessFactors tab is not on a SuccessFactors URL ({url})."

        try:
            probe = await page.evaluate(
                """async ({ endpoint, crbParam }) => {
                    const params = new URLSearchParams(window.location.search);
                    const crb = params.get(crbParam) || '';
                    let url = endpoint;
                    if (crb) url += '?' + encodeURIComponent(crbParam) + '=' + encodeURIComponent(crb);

                    try {
                        const resp = await fetch(url, {
                            method: 'POST',
                            headers: {
                                'Content-Type': 'application/json',
                                'Accept': 'application/json',
                                'X-Requested-With': 'XMLHttpRequest'
                            },
                            body: JSON.stringify({
                                requireDeeplinks: false,
                                actionStartNum: 0,
                                peopleStartNum: 0,
                                actionPageSize: 1,
                                peoplePageSize: 1,
                                queryType: 'people',
                                keys: ['TITLE'],
                                keywords: '0 '
                            })
                        });
                        const contentType = resp.headers.get('content-type') || '';
                        if (!resp.ok) {
                            return { ok: false, reason: `HTTP ${resp.status}` };
                        }
                        if (!contentType.toLowerCase().includes('json')) {
                            return { ok: false, reason: 'Non-JSON response (likely login redirect)' };
                        }
                        const body = await resp.json();
                        if (body && body.d) {
                            return { ok: true };
                        }
                        return { ok: false, reason: 'Unexpected API payload structure' };
                    } catch (err) {
                        return { ok: false, reason: String(err) };
                    }
                }""",
                {"endpoint": sf_cfg.api_endpoint, "crbParam": sf_cfg.crb_param},
            )
            if probe and probe.get("ok"):
                return True, "Ready"
            reason = probe.get("reason", "Unknown session state") if probe else "No probe response"
            return False, f"SuccessFactors session check failed: {reason}"
        except Exception as exc:
            return False, f"SuccessFactors session check error: {exc}"

    async def _collect_pending_auth(
        self, require_ukg: bool, require_sf: bool
    ) -> list[tuple[str, str, Page | None]]:
        """Re-scan open tabs and return any required systems that are not yet authenticated."""
        await self._discover_existing_tabs()
        pending: list[tuple[str, str, Page | None]] = []

        if require_ukg:
            ukg_ok, ukg_reason = await self.is_ukg_authenticated()
            if not ukg_ok:
                pending.append((self.systems_cfg.ukg.name, ukg_reason, self.ukg_page))

        if require_sf:
            sf_ok, sf_reason = await self.is_sf_authenticated()
            if not sf_ok:
                pending.append((self.systems_cfg.sf.name, sf_reason, self.sf_page))

        return pending

    async def ensure_authenticated(self, require_ukg: bool = True, require_sf: bool = True) -> None:
        """
        Verify required systems are logged in; assist with Company ID/email prefill and prompt user.

        Brings the unauthenticated tab to the front so the user can complete password/MFA
        directly in the browser window, re-scans tabs, and polls briefly for redirects.
        """
        await self.ensure_required_tabs(open_ukg=require_ukg, open_sf=require_sf)

        while True:
            await self._assist_login_prompts(require_ukg, require_sf)
            pending = await self._collect_pending_auth(require_ukg, require_sf)
            if not pending:
                logger.info("All required browser sessions are authenticated and ready.")
                return

            print("\n" + "=" * 70)
            print(" LOGIN / SESSION VERIFICATION REQUIRED")
            print("=" * 70)
            for name, reason, _ in pending:
                print(f"  - {name}: {reason}")
            print("\nPlease complete login (password / SSO / MFA) in the opened browser window.")

            first_page = pending[0][2]
            if first_page and not first_page.is_closed():
                try:
                    await first_page.bring_to_front()
                except Exception:
                    pass

            reply = input("Press Enter once logged in and home screen is visible (or 'q' to abort): ")
            if reply.strip().lower() in {"q", "quit", "exit"}:
                raise RuntimeError("User aborted during browser login verification.")

            for _ in range(5):
                await self._assist_login_prompts(require_ukg, require_sf)
                pending = await self._collect_pending_auth(require_ukg, require_sf)
                if not pending:
                    logger.info("All required browser sessions are authenticated and ready.")
                    return
                await asyncio.sleep(1.0)

    async def cleanup(
        self,
        close_opened: bool = False,
        close_browser_process: bool = False,
    ) -> None:
        """
        Close opened tabs/contexts (if configured) and disconnect Playwright cleanly.

        Args:
            close_opened: Close tabs and any Incognito context created during this run.
            close_browser_process: Also send CDP `Browser.close` when this script launched
                the browser process itself.
        """
        if close_opened:
            for page in list(self.opened_pages):
                try:
                    if not page.is_closed():
                        await page.close()
                except Exception:
                    pass
            self.opened_pages.clear()

            if self.created_context is not None:
                try:
                    await self.created_context.close()
                except Exception:
                    pass
                self.created_context = None

            if close_browser_process and self.browser is not None:
                try:
                    cdp_session = await self.browser.new_browser_cdp_session()
                    await cdp_session.send("Browser.close")
                    self._browser_closed = True
                    logger.info("Sent CDP Browser.close to cleanly shut down launched browser.")
                except Exception as exc:
                    logger.debug("CDP Browser.close raised (expected if shutting down): %s", exc)

        await self.close()

    async def close(self) -> None:
        """Disconnect Playwright cleanly without closing the user's browser window."""
        if self.playwright is not None:
            try:
                await self.playwright.stop()
            finally:
                self.playwright = None
                self.browser = None
                self.context = None
