"""Browser discovery (Edge / Chrome) and CDP launch helpers."""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from leavers_check.config import BrowserConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BrowserCandidate:
    """Resolved browser binary and profile directory."""

    kind: str  # "chrome" or "edge"
    executable: str
    profile_dir: Path


@dataclass(frozen=True, slots=True)
class BrowserSessionInfo:
    """Result of ensuring a CDP browser session is running."""

    launched: bool
    pid: int | None
    kind: str
    port: int


def is_cdp_port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    """Return True if a TCP listener is accepting connections on host:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def get_running_cdp_browser_kind(host: str, port: int, timeout: float = 1.0) -> str | None:
    """Query CDP `/json/version` to identify whether Chrome or Edge owns the port."""
    url = f"http://{host}:{port}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        browser_str = str(data.get("Browser", "")).lower()
        if "edg/" in browser_str or "edge" in browser_str:
            return "edge"
        if "chrome/" in browser_str or "chromium" in browser_str:
            return "chrome"
    except Exception:
        return None
    return None


def _find_free_port(host: str, start_port: int, max_attempts: int = 20) -> int:
    """Find the first unused TCP port starting at `start_port`."""
    for offset in range(max_attempts):
        port = start_port + offset
        if not is_cdp_port_open(host, port, timeout=0.3):
            return port
    return start_port + max_attempts


def _find_executable(configured_paths: list[str], fallback_names: list[str]) -> str | None:
    """Check configured candidate paths first, then search system PATH."""
    for raw in configured_paths:
        expanded = os.path.expandvars(os.path.expanduser(raw))
        if os.path.isfile(expanded):
            return expanded

    for name in fallback_names:
        found = shutil.which(name)
        if found:
            return found

    return None


def discover_browser(cfg: BrowserConfig) -> BrowserCandidate:
    """Find the first available browser according to `cfg.preferred_order`."""
    specs = {
        "chrome": (
            cfg.chrome_paths,
            ["chrome.exe", "google-chrome", "chromium"],
            cfg.profile_dir_chrome,
        ),
        "edge": (
            cfg.edge_paths,
            ["msedge.exe", "microsoft-edge"],
            cfg.profile_dir_edge,
        ),
    }

    for kind in cfg.preferred_order:
        if kind not in specs:
            logger.warning("Unknown browser type '%s' in preferred_order; skipping.", kind)
            continue
        paths, binaries, profile_dir = specs[kind]
        exe = _find_executable(paths, binaries)
        if exe:
            return BrowserCandidate(kind=kind, executable=exe, profile_dir=profile_dir)

    raise FileNotFoundError(
        "No supported browser found. Checked order: "
        f"{', '.join(cfg.preferred_order)}. Configure paths in config.toml."
    )


def terminate_browser_process(pid: int | None) -> None:
    """Best-effort synchronous termination of a browser process launched by this script."""
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        else:
            os.kill(pid, 15)
        logger.info("Closed launched browser process (PID=%d).", pid)
    except Exception as exc:
        logger.debug("Could not terminate browser PID=%s: %s", pid, exc)


def ensure_browser_session(cfg: BrowserConfig, auto_launch: bool = True) -> BrowserSessionInfo:
    """
    Ensure the preferred Chromium browser is listening on a CDP port.

    If `cfg.cdp_port` is already occupied by a *different* browser (e.g., Chrome is open
    on 9222 when Edge is preferred) or when `cfg.incognito` is enabled and `cfg.cdp_port`
    is occupied by a non-incognito session, automatically selects a dedicated port so
    existing browser windows do not have to be closed manually.
    """
    candidate = discover_browser(cfg)
    target_port = cfg.cdp_port

    if is_cdp_port_open(cfg.cdp_host, target_port):
        running_kind = get_running_cdp_browser_kind(cfg.cdp_host, target_port)

        if cfg.incognito:
            # Keep incognito sessions isolated on their own CDP port (default + 2)
            incognito_port = cfg.cdp_port + 2
            if is_cdp_port_open(cfg.cdp_host, incognito_port):
                incog_kind = get_running_cdp_browser_kind(cfg.cdp_host, incognito_port)
                if incog_kind in (None, candidate.kind):
                    cfg.cdp_port = incognito_port
                    logger.info(
                        "Reusing existing %s Incognito CDP session at %s.",
                        candidate.kind.title(),
                        cfg.cdp_url,
                    )
                    return BrowserSessionInfo(
                        launched=False, pid=None, kind=candidate.kind, port=incognito_port
                    )
                target_port = _find_free_port(cfg.cdp_host, incognito_port + 1)
            else:
                target_port = incognito_port
            logger.info(
                "Port %d is already in use; launching fresh Incognito %s on port %d.",
                cfg.cdp_port,
                candidate.kind.title(),
                target_port,
            )
            cfg.cdp_port = target_port
        elif running_kind is None or running_kind == candidate.kind:
            logger.info("Reusing existing %s CDP session at %s.", candidate.kind.title(), cfg.cdp_url)
            return BrowserSessionInfo(launched=False, pid=None, kind=candidate.kind, port=target_port)
        else:
            # Configured browser changed (e.g. switched from Chrome to Edge) without closing Chrome
            alt_port = cfg.cdp_port + 1
            if is_cdp_port_open(cfg.cdp_host, alt_port):
                alt_kind = get_running_cdp_browser_kind(cfg.cdp_host, alt_port)
                if alt_kind == candidate.kind:
                    cfg.cdp_port = alt_port
                    logger.info(
                        "Port %d belongs to %s; reusing existing %s CDP session at %s.",
                        target_port,
                        running_kind,
                        candidate.kind.title(),
                        cfg.cdp_url,
                    )
                    return BrowserSessionInfo(
                        launched=False, pid=None, kind=candidate.kind, port=alt_port
                    )
                target_port = _find_free_port(cfg.cdp_host, alt_port + 1)
            else:
                target_port = alt_port
            logger.info(
                "Port %d belongs to %s, but preferred browser is %s. Using port %d instead.",
                cfg.cdp_port,
                running_kind,
                candidate.kind,
                target_port,
            )
            cfg.cdp_port = target_port

    if not auto_launch:
        raise ConnectionError(
            f"Compatible {candidate.kind} CDP port is not open at {cfg.cdp_url} and auto-launch is disabled."
        )

    profile_dir = (
        candidate.profile_dir.with_name(f"{candidate.profile_dir.name}_incognito")
        if cfg.incognito
        else candidate.profile_dir
    )
    profile_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        candidate.executable,
        f"--remote-debugging-port={target_port}",
        f"--user-data-dir={profile_dir}",
        *cfg.extra_args,
    ]
    if cfg.incognito:
        incognito_flag = "--inprivate" if candidate.kind == "edge" else "--incognito"
        if incognito_flag not in cmd:
            cmd.append(incognito_flag)

    logger.info(
        "Launching %s with CDP port %d (profile: %s, incognito=%s)...",
        candidate.kind.title(),
        target_port,
        profile_dir,
        cfg.incognito,
    )

    popen_kwargs: dict[str, object] = {"close_fds": True}
    if os.name == "nt":
        detached_process = 0x00000008
        create_new_process_group = 0x00000200
        popen_kwargs["creationflags"] = detached_process | create_new_process_group
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]

    deadline = time.monotonic() + cfg.launch_timeout_seconds
    while time.monotonic() < deadline:
        if is_cdp_port_open(cfg.cdp_host, target_port, timeout=0.5):
            logger.info("%s CDP port %d is ready (PID=%d).", candidate.kind.title(), target_port, proc.pid)
            return BrowserSessionInfo(
                launched=True, pid=proc.pid, kind=candidate.kind, port=target_port
            )
        time.sleep(0.5)

    raise TimeoutError(
        f"Launched {candidate.kind} ({candidate.executable}), but CDP port {target_port} "
        f"did not open within {cfg.launch_timeout_seconds}s. Verify no stale browser process "
        "is holding the profile lock."
    )


def ensure_browser_running(cfg: BrowserConfig, auto_launch: bool = True) -> bool:
    """Backward-compatible wrapper returning True if a new browser process was launched."""
    return ensure_browser_session(cfg, auto_launch=auto_launch).launched
