"""Configuration loader and typed dataclasses for leavers_check."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def resolve_path(raw_path: str, base_dir: Path) -> Path:
    """Expand environment variables and user home, resolving relative paths against base_dir."""
    expanded = os.path.expandvars(os.path.expanduser(raw_path))
    path = Path(expanded)
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override dictionary values into a copy of base."""
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


@dataclass(slots=True)
class PathsConfig:
    """Filesystem paths for input files, generated reports, and logs."""

    input_dir: Path
    additional_input_dirs: list[Path]
    input_file_patterns: list[str]
    output_dir: Path
    log_dir: Path


@dataclass(slots=True)
class CredentialsConfig:
    """Optional SSO prefill settings (keep actual values in gitignored config.local.toml)."""

    email: str = ""
    auto_fill_sso: bool = True


@dataclass(slots=True)
class BrowserConfig:
    """Browser discovery and Chrome DevTools Protocol (CDP) settings."""

    preferred_order: list[str]
    cdp_host: str
    cdp_port: int
    profile_dir_chrome: Path
    profile_dir_edge: Path
    incognito: bool
    launch_timeout_seconds: int
    connect_timeout_ms: int
    extra_args: list[str]
    chrome_paths: list[str]
    edge_paths: list[str]
    close_browser_on_exit: bool = False

    @property
    def cdp_url(self) -> str:
        """Return the HTTP CDP endpoint URL."""
        return f"http://{self.cdp_host}:{self.cdp_port}"


@dataclass(slots=True)
class UKGTerminationConfig:
    """UKG People Editor DOM selectors and labels used for Scenario 2 termination."""

    slat_checkbox_selector: str = 'input.selection-model-value[type="checkbox"]'
    goto_button_selector: str = "#goToDropdownButton"
    goto_people_selector: str = (
        'li[automation-id="quickFind-iaGotoPeopleInformation"] button.destination-link'
    )
    people_info_panel_toggle_selector: str = 'div.panel-heading[data-target="#GeneralPanelPlugin"]'
    people_info_panel_body_selector: str = "#GeneralPanelPlugin"
    emp_status_grid_selector: str = "#gnrlInfoUserInfoGrid"
    user_status_grid_selector: str = "#UserAcctUserInfoGrid"
    save_button_selector: str = (
        '[id="com.kronos.wfc.ngui.peopleeditor.save"] button, '
        "#peopleeditor\\.toolbar\\.actions\\.save button"
    )
    confirm_dialog_selector: str = '[id="pe.userStatus.confirm"]'
    terminated_status_label: str = "Terminated"
    inactive_status_label: str = "Inactive"
    page_load_timeout_seconds: int = 25


@dataclass(slots=True)
class UKGConfig:
    """UKG tab matching, authentication checks, and UI selector settings."""

    name: str
    home_url: str
    url_match_keywords: list[str]
    title_match_keywords: list[str]
    login_url_keywords: list[str]
    ready_selector: str
    iframe_selector: str
    search_input_selector: str
    show_search_button_selector: str
    search_button_selector: str
    totals_counter_selector: str
    slat_selector: str
    slat_name_selector: str
    drawer_ready_timeout_seconds: int
    search_wait_ms: int
    termination: UKGTerminationConfig = field(default_factory=UKGTerminationConfig)


@dataclass(slots=True)
class SFConfig:
    """SuccessFactors tab matching, login checks, and API settings."""

    name: str
    home_url: str
    url_match_keywords: list[str]
    title_match_keywords: list[str]
    login_url_keywords: list[str]
    api_endpoint: str
    crb_param: str
    person_search_endpoint: str
    job_info_endpoint: str
    company_id: str = ""
    company_id_selectors: list[str] = field(
        default_factory=lambda: [
            'input[name="company"]',
            'input[name="companyId"]',
            "#companyId",
            'input[placeholder*="Company" i]',
            'input[aria-label*="Company" i]',
        ]
    )


@dataclass(slots=True)
class SystemsConfig:
    """Target HR/WFM systems configuration."""

    ukg: UKGConfig
    sf: SFConfig
    other_env_ukg_hosts: list[str] = field(default_factory=list)
    other_env_sf_hosts: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ExcelConfig:
    """Expected Excel report schema and normalization rules."""

    header_marker: str
    date_format: str
    required_columns: list[str]
    column_aliases: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class CheckerConfig:
    """Reconciliation execution settings."""

    always_check_sf: bool
    deep_check_scenario3: bool
    batch_delay_seconds: float
    max_retries: int
    terminate_scenario2: bool = False
    confirm_each_termination: bool = False


@dataclass(slots=True)
class ReportConfig:
    """Excel and ticket resolution note output formatting settings."""

    excel_filename_prefix: str
    ticket_note_filename_prefix: str
    save_ticket_note_file: bool
    audit_sheet_name: str
    summary_sheet_name: str
    summary_title: str
    assistant_name: str = "Leavers Check Assistant"


@dataclass(slots=True)
class LoggingConfig:
    """Date-wise file and console logging settings."""

    level: str
    file_prefix: str
    date_format: str


@dataclass(slots=True)
class AppConfig:
    """Root application configuration loaded from config.toml."""

    base_dir: Path
    active_env: str
    paths: PathsConfig
    browser: BrowserConfig
    systems: SystemsConfig
    excel: ExcelConfig
    checker: CheckerConfig
    report: ReportConfig
    logging: LoggingConfig
    credentials: CredentialsConfig = field(default_factory=CredentialsConfig)


def _section(data: dict[str, Any], *keys: str) -> dict[str, Any]:
    """Safely extract a nested dict section from parsed TOML data."""
    cur: Any = data
    for key in keys:
        if not isinstance(cur, dict):
            return {}
        cur = cur.get(key, {})
    return cur if isinstance(cur, dict) else {}


def _extract_host(url: str) -> str:
    return (urlparse(url).hostname or "").strip().lower()


def load_config(
    config_path: str | Path | None = None,
    base_dir: Path | None = None,
    env: str | None = None,
    load_local_overrides: bool | None = None,
) -> AppConfig:
    """
    Load configuration from a TOML file, merging optional local overrides and environment settings.

    When using the default `config.toml`, local overrides are merged (if present) from:
      1. `~/.leavers_check/config.local.toml` (outside the Git repository)
      2. `<project_root>/config.local.toml` (gitignored)

    Args:
        config_path: Path to the TOML config file. Defaults to `<project_root>/config.toml`.
        base_dir: Optional project root directory used to resolve relative paths.
        env: Named environment under `[environments.<name>]` (e.g. 'prd' or 'uat').
        load_local_overrides: Whether to merge local override files. Defaults to True when
            `config_path` is omitted, False when an explicit `config_path` is given.

    Returns:
        Populated AppConfig instance.
    """
    resolved_base = base_dir or Path(__file__).resolve().parents[2]
    cfg_file = Path(config_path) if config_path else resolved_base / "config.toml"
    if not cfg_file.is_absolute():
        cfg_file = (resolved_base / cfg_file).resolve()

    if not cfg_file.exists():
        raise FileNotFoundError(f"Configuration file not found: {cfg_file}")

    with cfg_file.open("rb") as fh:
        raw = tomllib.load(fh)

    path_anchor = base_dir or cfg_file.parent

    should_merge_local = (config_path is None) if load_local_overrides is None else load_local_overrides
    if should_merge_local:
        local_candidates = [
            Path(os.path.expanduser("~/.leavers_check/config.local.toml")),
            path_anchor / "config.local.toml",
        ]
        for local_file in local_candidates:
            if local_file.is_file():
                with local_file.open("rb") as fh:
                    local_raw = tomllib.load(fh)
                raw = _deep_merge(raw, local_raw)

    paths_raw = _section(raw, "paths")
    paths = PathsConfig(
        input_dir=resolve_path(paths_raw.get("input_dir", "input"), path_anchor),
        additional_input_dirs=[
            resolve_path(p, path_anchor)
            for p in paths_raw.get("additional_input_dirs", [".", "~/Downloads"])
        ],
        input_file_patterns=list(
            paths_raw.get("input_file_patterns", ["WeeklyLeavers*.xls", "WeeklyLeavers*.xlsx"])
        ),
        output_dir=resolve_path(paths_raw.get("output_dir", "reports"), path_anchor),
        log_dir=resolve_path(paths_raw.get("log_dir", "logs"), path_anchor),
    )

    browser_raw = _section(raw, "browser")
    browser = BrowserConfig(
        preferred_order=[b.lower() for b in browser_raw.get("preferred_order", ["edge", "chrome"])],
        cdp_host=str(browser_raw.get("cdp_host", "127.0.0.1")),
        cdp_port=int(browser_raw.get("cdp_port", 9222)),
        profile_dir_chrome=resolve_path(
            browser_raw.get("profile_dir_chrome", "~/.leavers_check/profiles/chrome"),
            path_anchor,
        ),
        profile_dir_edge=resolve_path(
            browser_raw.get("profile_dir_edge", "~/.leavers_check/profiles/edge"),
            path_anchor,
        ),
        incognito=bool(browser_raw.get("incognito", False)),
        close_browser_on_exit=bool(browser_raw.get("close_browser_on_exit", False)),
        launch_timeout_seconds=int(browser_raw.get("launch_timeout_seconds", 15)),
        connect_timeout_ms=int(browser_raw.get("connect_timeout_ms", 5000)),
        extra_args=list(
            browser_raw.get("extra_args", ["--no-first-run", "--no-default-browser-check"])
        ),
        chrome_paths=list(browser_raw.get("chrome_paths", [])),
        edge_paths=list(browser_raw.get("edge_paths", [])),
    )

    ukg_raw = _section(raw, "systems", "ukg")
    ukg_term_raw = _section(raw, "systems", "ukg", "termination")
    ukg_term = UKGTerminationConfig(
        slat_checkbox_selector=str(
            ukg_term_raw.get(
                "slat_checkbox_selector",
                'input.selection-model-value[type="checkbox"]',
            )
        ),
        goto_button_selector=str(
            ukg_term_raw.get("goto_button_selector", "#goToDropdownButton")
        ),
        goto_people_selector=str(
            ukg_term_raw.get(
                "goto_people_selector",
                'li[automation-id="quickFind-iaGotoPeopleInformation"] button.destination-link',
            )
        ),
        people_info_panel_toggle_selector=str(
            ukg_term_raw.get(
                "people_info_panel_toggle_selector",
                'div.panel-heading[data-target="#GeneralPanelPlugin"]',
            )
        ),
        people_info_panel_body_selector=str(
            ukg_term_raw.get("people_info_panel_body_selector", "#GeneralPanelPlugin")
        ),
        emp_status_grid_selector=str(
            ukg_term_raw.get("emp_status_grid_selector", "#gnrlInfoUserInfoGrid")
        ),
        user_status_grid_selector=str(
            ukg_term_raw.get("user_status_grid_selector", "#UserAcctUserInfoGrid")
        ),
        save_button_selector=str(
            ukg_term_raw.get(
                "save_button_selector",
                '[id="com.kronos.wfc.ngui.peopleeditor.save"] button, '
                "#peopleeditor\\.toolbar\\.actions\\.save button",
            )
        ),
        confirm_dialog_selector=str(
            ukg_term_raw.get("confirm_dialog_selector", '[id="pe.userStatus.confirm"]')
        ),
        terminated_status_label=str(
            ukg_term_raw.get("terminated_status_label", "Terminated")
        ),
        inactive_status_label=str(
            ukg_term_raw.get("inactive_status_label", "Inactive")
        ),
        page_load_timeout_seconds=int(
            ukg_term_raw.get("page_load_timeout_seconds", 25)
        ),
    )
    ukg = UKGConfig(
        name=str(ukg_raw.get("name", "UKG")),
        home_url=str(ukg_raw.get("home_url", "https://ukg-prod.example.com/wfd/home")),
        url_match_keywords=list(ukg_raw.get("url_match_keywords", ["mykronos.com", "ukg"])),
        title_match_keywords=list(ukg_raw.get("title_match_keywords", ["UKG", "Kronos"])),
        login_url_keywords=list(
            ukg_raw.get("login_url_keywords", ["login", "microsoftonline", "okta", "adfs", "saml"])
        ),
        ready_selector=str(ukg_raw.get("ready_selector", "#quickFind_button")),
        iframe_selector=str(ukg_raw.get("iframe_selector", "#angularIframeSlider")),
        search_input_selector=str(ukg_raw.get("search_input_selector", "#employeesSearchInput")),
        show_search_button_selector=str(
            ukg_raw.get("show_search_button_selector", "#show-search-pane-button-id")
        ),
        search_button_selector=str(ukg_raw.get("search_button_selector", "button.search-button")),
        totals_counter_selector=str(
            ukg_raw.get("totals_counter_selector", ".totals-counter__count")
        ),
        slat_selector=str(ukg_raw.get("slat_selector", ".slats-component-slat")),
        slat_name_selector=str(ukg_raw.get("slat_name_selector", ".mainTabularData")),
        drawer_ready_timeout_seconds=int(ukg_raw.get("drawer_ready_timeout_seconds", 35)),
        search_wait_ms=int(ukg_raw.get("search_wait_ms", 2500)),
        termination=ukg_term,
    )

    sf_raw = _section(raw, "systems", "sf")
    sf = SFConfig(
        name=str(sf_raw.get("name", "SuccessFactors")),
        home_url=str(sf_raw.get("home_url", "https://sf.example.com/sf/")),
        url_match_keywords=list(sf_raw.get("url_match_keywords", ["successfactors"])),
        title_match_keywords=list(sf_raw.get("title_match_keywords", ["SuccessFactors"])),
        login_url_keywords=list(
            sf_raw.get(
                "login_url_keywords",
                ["login", "microsoftonline", "accounts.sap.com", "saml", "idp"],
            )
        ),
        api_endpoint=str(
            sf_raw.get("api_endpoint", "/odata/v2/restricted/_ActionSearch_/queryActionSearch")
        ),
        crb_param=str(sf_raw.get("crb_param", "_s.crb")),
        person_search_endpoint=str(
            sf_raw.get("person_search_endpoint", "/rest/foundation/search/v1/persons/$query")
        ),
        job_info_endpoint=str(
            sf_raw.get(
                "job_info_endpoint",
                "/rest/workforce/uiconfig/v1/configs/PPXJobInfoJobFields",
            )
        ),
        company_id=str(sf_raw.get("company_id", "")),
        company_id_selectors=list(
            sf_raw.get(
                "company_id_selectors",
                [
                    'input[name="company"]',
                    'input[name="companyId"]',
                    "#companyId",
                    'input[placeholder*="Company" i]',
                    'input[aria-label*="Company" i]',
                ],
            )
        ),
    )

    creds_raw = _section(raw, "credentials")
    credentials = CredentialsConfig(
        email=str(creds_raw.get("email", "")).strip(),
        auto_fill_sso=bool(creds_raw.get("auto_fill_sso", True)),
    )

    excel_raw = _section(raw, "excel")
    excel = ExcelConfig(
        header_marker=str(excel_raw.get("header_marker", "Person ID")),
        date_format=str(excel_raw.get("date_format", "%d/%m/%Y")),
        required_columns=list(
            excel_raw.get(
                "required_columns",
                [
                    "Person ID",
                    "First Name",
                    "Last Name",
                    "Termination Date",
                    "Legal Entity (Label)",
                    "UPN",
                ],
            )
        ),
        column_aliases={
            str(k): str(v) for k, v in _section(raw, "excel", "column_aliases").items()
        },
    )

    checker_raw = _section(raw, "checker")
    checker = CheckerConfig(
        always_check_sf=bool(checker_raw.get("always_check_sf", False)),
        deep_check_scenario3=bool(checker_raw.get("deep_check_scenario3", True)),
        batch_delay_seconds=float(checker_raw.get("batch_delay_seconds", 0.5)),
        max_retries=int(checker_raw.get("max_retries", 1)),
        terminate_scenario2=bool(checker_raw.get("terminate_scenario2", False)),
        confirm_each_termination=bool(checker_raw.get("confirm_each_termination", False)),
    )

    report_raw = _section(raw, "report")
    ticket_prefix = report_raw.get(
        "ticket_note_filename_prefix",
        report_raw.get("xurrent_filename_prefix", "Ticket_Resolution_Note"),
    )
    save_ticket = report_raw.get(
        "save_ticket_note_file",
        report_raw.get("save_xurrent_note_file", True),
    )
    report = ReportConfig(
        excel_filename_prefix=str(report_raw.get("excel_filename_prefix", "Leavers_Check_Report")),
        ticket_note_filename_prefix=str(ticket_prefix),
        save_ticket_note_file=bool(save_ticket),
        audit_sheet_name=str(report_raw.get("audit_sheet_name", "Leavers Audit")),
        summary_sheet_name=str(report_raw.get("summary_sheet_name", "Summary")),
        summary_title=str(report_raw.get("summary_title", "Weekly Leavers Audit Summary")),
        assistant_name=str(report_raw.get("assistant_name", "Leavers Check Assistant")),
    )

    log_raw = _section(raw, "logging")
    logging_cfg = LoggingConfig(
        level=str(log_raw.get("level", "INFO")).upper(),
        file_prefix=str(log_raw.get("file_prefix", "leavers_check")),
        date_format=str(log_raw.get("date_format", "%Y-%m-%d")),
    )

    envs_raw = _section(raw, "environments")
    active_env = (env or str(envs_raw.get("default", "prd"))).strip().lower()
    env_override = _section(raw, "environments", active_env)
    if env and not env_override:
        available = [k for k in envs_raw.keys() if k != "default"]
        raise ValueError(
            f"Unknown environment '{env}' in config. Available environments: {available}"
        )

    if env_override:
        if "ukg_home_url" in env_override:
            ukg.home_url = str(env_override["ukg_home_url"])
        if "sf_home_url" in env_override:
            sf.home_url = str(env_override["sf_home_url"])
        if "sf_company_id" in env_override:
            sf.company_id = str(env_override["sf_company_id"]).strip()
        if "ukg_url_match_keywords" in env_override:
            ukg.url_match_keywords = list(env_override["ukg_url_match_keywords"])
        if "sf_url_match_keywords" in env_override:
            sf.url_match_keywords = list(env_override["sf_url_match_keywords"])
        if "always_check_sf" in env_override:
            checker.always_check_sf = bool(env_override["always_check_sf"])

    active_ukg_host = _extract_host(ukg.home_url)
    active_sf_host = _extract_host(sf.home_url)
    other_ukg_hosts: list[str] = []
    other_sf_hosts: list[str] = []

    for env_name, env_data in envs_raw.items():
        if env_name == "default" or env_name == active_env or not isinstance(env_data, dict):
            continue
        other_u = _extract_host(str(env_data.get("ukg_home_url", "")))
        if other_u and other_u != active_ukg_host and other_u not in other_ukg_hosts:
            other_ukg_hosts.append(other_u)
        other_s = _extract_host(str(env_data.get("sf_home_url", "")))
        if other_s and other_s != active_sf_host and other_s not in other_sf_hosts:
            other_sf_hosts.append(other_s)

    return AppConfig(
        base_dir=path_anchor,
        active_env=active_env,
        paths=paths,
        browser=browser,
        systems=SystemsConfig(
            ukg=ukg,
            sf=sf,
            other_env_ukg_hosts=other_ukg_hosts,
            other_env_sf_hosts=other_sf_hosts,
        ),
        excel=excel,
        checker=checker,
        report=report,
        logging=logging_cfg,
        credentials=credentials,
    )
