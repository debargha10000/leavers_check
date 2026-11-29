"""Unit tests covering UKG search recovery and jqxGrid termination workflows."""

from __future__ import annotations

import dataclasses
import sys
import unittest
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, TypeVar, cast

from playwright.async_api import Page

T = TypeVar("T")


def _run_sync(coro: Coroutine[Any, Any, T]) -> T:
    """Drive an async coroutine synchronously without Windows Proactor socketpair overhead."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    finally:
        coro.close()
    raise AssertionError("Coroutine unexpectedly yielded")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from leavers_check.browser.cdp_client import CDPClient
from leavers_check.config import load_config
from leavers_check.systems.ukg import UKGClient


class _FakeKeyboard:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def type(self, text: str, delay: int = 0) -> None:
        _ = delay
        if len(text) == 8 and text.isdigit():
            self.state["date_input_value"] = f"{text[:2]}/{text[2:4]}/{text[4:]}"
        else:
            self.state["date_input_value"] = text

    async def press(self, key: str) -> None:
        self.state["keys"].append(key)
        if key in {"Enter", "Tab"} and self.state.get("date_editor_open"):
            self.state["committed_date"] = self.state["date_input_value"]
            self.state["date_editor_open"] = False


class _FakeLocator:
    def __init__(self, state: dict[str, Any], kind: str) -> None:
        self.state = state
        self.kind = kind
        self._nth = 0

    @property
    def first(self) -> _FakeLocator:
        return self

    def nth(self, idx: int) -> _FakeLocator:
        clone = _FakeLocator(self.state, self.kind)
        clone._nth = idx
        return clone

    def filter(self, **kwargs: Any) -> _FakeLocator:
        _ = kwargs
        return self

    def locator(self, selector: str) -> _FakeLocator:
        if "jqx-listitem-element" in selector or "Terminated" in selector:
            return _FakeLocator(self.state, "listbox_opt")
        if "gridcell" in selector and self.kind == "row":
            return _FakeLocator(self.state, f"row{self._nth}_cells")
        if self.kind.startswith("row") and self.kind.endswith("_cells"):
            return _FakeLocator(self.state, self.kind)
        if 'div[role="row"][id^="row"]' in selector:
            return _FakeLocator(self.state, "row")
        if "inputdatetimeeditor" in selector or 'type="textarea"' in selector:
            return _FakeLocator(self.state, "date_input")
        if "dropdownlisteditor" in selector:
            return _FakeLocator(self.state, "dd_editor")
        return _FakeLocator(self.state, selector)

    async def count(self) -> int:
        if self.kind == "iframe":
            return 1 if self.state["iframe_attached"] else 0
        if self.kind == "row":
            return len(self.state["rows"])
        if self.kind == "row0_cells" or self.kind.endswith("_cells"):
            return 4
        if self.kind == "dd_editor":
            return 1 if self.state["dd_mounted"] else 0
        if self.kind == "listbox_opt":
            return 1 if self.state["listbox_open"] else 0
        if self.kind == "date_input":
            return 1 if self.state["date_editor_open"] else 0
        return 1

    async def is_visible(self) -> bool:
        if self.kind == "search_input":
            return bool(self.state["search_visible"])
        if self.kind == "show_search":
            return False
        if self.kind == "quick_find":
            return True
        if self.kind == "dd_editor":
            return bool(self.state["dd_mounted"])
        if self.kind == "listbox_opt":
            return bool(self.state["listbox_open"])
        if self.kind == "date_input":
            return bool(self.state["date_editor_open"])
        return True

    async def wait_for(self, state: str = "visible", timeout: int = 5000) -> None:
        _ = (state, timeout)

    async def scroll_into_view_if_needed(self) -> None:
        return None

    async def get_attribute(self, name: str) -> str | None:
        if name == "aria-owns":
            return "listBoxdropdownlisteditorMockstatus"
        if self.kind == "status_cell":
            if name == "title":
                return str(self.state["committed_status"])
            if name == "class":
                return "jqx-grid-cell"
        if self.kind == "date_cell":
            if name == "title":
                return str(self.state["committed_date"])
            if name == "class":
                return "jqx-grid-cell"
        return ""

    async def inner_text(self) -> str:
        if self.kind == "status_cell":
            return str(self.state["committed_status"])
        if self.kind == "date_cell":
            return str(self.state["committed_date"])
        return ""

    async def input_value(self) -> str:
        return str(self.state["date_input_value"])

    async def press(self, key: str) -> None:
        self.state["keys"].append(key)

    async def evaluate(self, script: str, args: Any = None) -> bool:
        _ = (script, args)
        return True

    async def click(self, force: bool = False, position: dict[str, int] | None = None) -> None:
        _ = (force, position)
        self.state["clicks"].append(self.kind)
        if self.kind == "quick_find":
            # Only open the QuickFind iframe once the home workspace is loaded
            if "home" in self.state["url"] and self.state["home_clicks"] >= 1:
                self.state["iframe_attached"] = True
                self.state["search_visible"] = True
            self.state["home_clicks"] += 1
        elif self.kind == "status_cell":
            # Clicking an empty status cell mounts the combobox wrapper closed
            self.state["dd_mounted"] = True
        elif self.kind == "dd_editor":
            self.state["listbox_open"] = True
        elif self.kind == "listbox_opt":
            self.state["committed_status"] = "Terminated"
            self.state["dd_mounted"] = False
            self.state["listbox_open"] = False
        elif self.kind == "date_cell":
            self.state["date_editor_open"] = True
        elif self.kind == "date_input":
            self.state["date_input_clicked"] = True

    async def dblclick(self, force: bool = False) -> None:
        _ = force
        if self.kind == "status_cell" and self.state["dd_mounted"]:
            raise RuntimeError("dropdownlisteditor subtree intercepts pointer events")
        self.state["dblclicks"].append(self.kind)


class _FakeFrameLocator:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    def locator(self, selector: str) -> _FakeLocator:
        if "employeesSearchInput" in selector:
            return _FakeLocator(self.state, "search_input")
        if "show-search" in selector:
            return _FakeLocator(self.state, "show_search")
        return _FakeLocator(self.state, selector)


class _FakePage:
    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state
        self.keyboard = _FakeKeyboard(state)

    @property
    def url(self) -> str:
        return str(self.state["url"])

    async def bring_to_front(self) -> None:
        return None

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> None:
        _ = (wait_until, timeout)
        self.state["goto_urls"].append(url)
        self.state["url"] = f"{url.rstrip('/')}/wfd/home"
        self.state["home_clicks"] = 0

    async def wait_for_load_state(self, state: str = "load", timeout: int = 15000) -> None:
        _ = (state, timeout)

    async def wait_for_timeout(self, ms: int) -> None:
        _ = ms

    def frame_locator(self, selector: str) -> _FakeFrameLocator:
        _ = selector
        return _FakeFrameLocator(self.state)

    def locator(self, selector: str) -> _FakeLocator:
        if "quickFind_button" in selector:
            return _FakeLocator(self.state, "quick_find")
        if "angularIframeSlider" in selector:
            return _FakeLocator(self.state, "iframe")
        if "jqx-listitem-element" in selector:
            return _FakeLocator(self.state, "listbox_opt")
        if "dropdownlist" in selector:
            return _FakeLocator(self.state, "dd_editor")
        if "inputdatetimeeditor" in selector:
            return _FakeLocator(self.state, "date_input")
        return _FakeLocator(self.state, selector)


class TestUKGTerminationFlows(unittest.TestCase):
    def _client(self) -> UKGClient:
        project_root = Path(__file__).resolve().parents[1]
        base_ukg = load_config(
            project_root / "config.toml",
            base_dir=project_root,
            load_local_overrides=False,
        ).systems.ukg
        cfg = dataclasses.replace(
            base_ukg,
            home_url="https://ukg.example.com/",
            drawer_ready_timeout_seconds=12,
        )
        return UKGClient(cast(CDPClient, object()), cfg)

    def test_search_recovers_from_manage_people_and_reclicks_without_reload(self) -> None:
        state: dict[str, Any] = {
            "url": "https://ukg.example.com/managePeople#/managePeople",
            "iframe_attached": False,
            "search_visible": False,
            "home_clicks": 0,
            "goto_urls": [],
            "clicks": [],
            "dblclicks": [],
            "keys": [],
            "rows": [],
            "dd_mounted": False,
            "listbox_open": False,
            "date_editor_open": False,
            "committed_status": "",
            "committed_date": "",
            "date_input_value": "",
        }
        client = self._client()
        page = _FakePage(state)

        async def run() -> tuple[Any, Any]:
            return await client._ensure_search_ready(cast(Page, page))

        _, search_input = _run_sync(run())
        self.assertIsNotNone(search_input)
        # Navigated away from /managePeople exactly once; recovered on re-click without reloading again
        self.assertEqual(state["goto_urls"], ["https://ukg.example.com/"])
        self.assertGreaterEqual(state["clicks"].count("quick_find"), 2)

    def test_status_cell_clicks_mounted_dropdown_instead_of_dblclick(self) -> None:
        state: dict[str, Any] = {
            "url": "https://ukg.example.com/managePeople#/managePeople",
            "iframe_attached": False,
            "search_visible": False,
            "home_clicks": 0,
            "goto_urls": [],
            "clicks": [],
            "dblclicks": [],
            "keys": [],
            "rows": [{}, {}],
            "dd_mounted": False,
            "listbox_open": False,
            "date_editor_open": False,
            "committed_status": "",
            "committed_date": "",
            "date_input_value": "",
        }
        client = self._client()
        page = _FakePage(state)
        grid = _FakeLocator(state, "grid")
        status_cell = _FakeLocator(state, "status_cell")

        async def run() -> None:
            await client._set_jqx_status_cell(
                cast(Page, page),
                cast(Page, page),
                cast(Any, grid),
                cast(Any, status_cell),
                "Terminated",
                grid_name="Employment Status",
                row_index=1,
            )

        _run_sync(run())
        self.assertEqual(state["committed_status"], "Terminated")
        self.assertNotIn("status_cell", state["dblclicks"])
        self.assertIn("dd_editor", state["clicks"])
        self.assertIn("listbox_opt", state["clicks"])

    def test_date_cell_types_digits_only_and_commits_cleanly(self) -> None:
        state: dict[str, Any] = {
            "url": "https://ukg.example.com/managePeople#/managePeople",
            "iframe_attached": False,
            "search_visible": False,
            "home_clicks": 0,
            "goto_urls": [],
            "clicks": [],
            "dblclicks": [],
            "keys": [],
            "rows": [{}, {}],
            "dd_mounted": False,
            "listbox_open": False,
            "date_editor_open": False,
            "committed_status": "Terminated",
            "committed_date": "30/11/2026",
            "date_input_value": "30/11/2026",
        }
        client = self._client()
        page = _FakePage(state)
        grid = _FakeLocator(state, "grid")
        date_cell = _FakeLocator(state, "date_cell")

        async def run() -> None:
            await client._set_jqx_date_cell(
                cast(Page, page),
                cast(Page, page),
                cast(Any, grid),
                cast(Any, date_cell),
                "17/11/2026",
                grid_name="Employment Status",
                row_index=1,
            )

        _run_sync(run())
        self.assertEqual(state["committed_date"], "17/11/2026")
        self.assertIn("Home", state["keys"])
        self.assertIn("Enter", state["keys"])


if __name__ == "__main__":
    unittest.main()
