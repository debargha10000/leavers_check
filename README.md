# Weekly Leavers Check Automation

Automated reconciliation between **SuccessFactors (SF)** and **UKG (Kronos Dimensions / WFD)** for weekly leavers audits.

---

## 1. Business Logic Matrix

For each employee listed in the weekly leavers Excel report:

| Scenario | UKG Status | SF Status | Action Taken |
| :--- | :--- | :--- | :--- |
| **Scenario 1** *(Most Common)* | Inactive / Not Found | Inactive / Not Found *(or Skipped)* | **Clean**: Already terminated in UKG. Label states whether SF was checked or skipped. |
| **Scenario 2** *(Discrepancy)* | **Active** | **Inactive / Not Found** | **Action Required**: Must terminate in UKG with the report's `Termination Date`. |
| **Scenario 3** *(Active in Both)* | **Active** | **Active** | **Verify Reason**: Could be a rehire, new hire, or erroneous inclusion. Use `--deep-check` to inspect SF event reason. |
| **Scenario 4** *(Anomaly)* | Inactive / Not Found | **Active** | **Manual Review**: Active in SF but not in UKG. |
| **Error** | Lookup Error | Lookup Error | **Retry / Verify Session**: Never masked as Scenario 1. |

---

## 2. All-in-One Quick Start

### Prerequisites
Install Python dependencies once:
```cmd
pip install -r requirements.txt
```

### Configure Your Tenant URLs Locally (Not Committed to Git)
`config.toml` holds generic placeholder URLs. Store your real tenant URLs, custom folder locations, and branding in a gitignored override file in either:
- `~/.leavers_check/config.local.toml` *(recommended — completely outside the repo)*, or
- `./config.local.toml` *(gitignored in the repo root)*.

Example `config.local.toml`:
```toml
[credentials]
email = "you@example.com"
auto_fill_sso = true

[browser]
close_browser_on_exit = false

[environments]
default = "prd"

[environments.prd]
ukg_home_url = "https://your-ukg-prod.example.com/wfd/home"
sf_home_url = "https://your-sf-prod.example.com/sf/"
sf_company_id = "your_company_id"

[environments.uat]
ukg_home_url = "https://your-ukg-uat.example.com/"
sf_home_url = "https://your-sf-uat.example.com/sf/"
sf_company_id = "your_company_id"
always_check_sf = true
```

### Run Everything with One Command
Place your weekly report (e.g. `WeeklyLeavers*.xls` or `.xlsx`) into the `input/` folder (or leave it in `~/Downloads`), then run:

```cmd
python main.py
```
*(Or double-click `run.bat` on Windows.)*

`main.py` automatically handles the entire workflow:
1. **Browser Launch (Edge / Chrome)**: Connects to a compatible CDP session, or launches your preferred browser (automatically using an isolated port if a different browser or mode is already open).
2. **Tab Setup & Login Verification**: Opens the configured UKG and SuccessFactors URLs for the active environment if not already open, detects SSO/login screens, and pauses so you can sign in once with MFA.
3. **Source File Discovery & Prompting**: Searches `input/` and any `additional_input_dirs` from config. If none is found, prompts you to paste or drag-and-drop the file path.
4. **Format Validation**: Verifies the header marker (`Person ID`), required columns, valid dates, and non-empty employee rows before starting checks.
5. **Reconciliation & Reporting**: Evaluates each employee, logs progress to a date-wise log file in `logs/`, exports a styled `.xlsx` report (with source file & execution time metadata) + Ticket Resolution Note `.txt` to `reports/`, and prints the summary.

### Useful CLI Options
```cmd
python main.py --env uat                # Run against UAT URLs from config
python main.py --incognito              # Launch browser in Incognito/InPrivate (helps on corporate SSO laptops)
python main.py --close-browser          # Close opened tabs/windows on exit or Ctrl+C abort
python main.py --test 100001            # Test a single Person ID
python main.py --limit 5                # Evaluate only the first 5 rows
python main.py --always-check-sf        # Also query SF when UKG is inactive (detect Scenario 4)
python main.py --deep-check             # Fetch SF event reason / job details for Scenario 3 records
python main.py --terminate              # Automatically terminate Scenario 2 employees in UKG
python main.py --no-terminate           # Dry run (override config to skip UKG edits)
python main.py --file path/to/file.xls  # Use an explicit Excel file
python main.py --config custom.toml     # Use an alternate TOML config
```

---

## 3. Configuration (`config.toml` + `config.local.toml`)

All environment-specific values live in [config.toml](config.toml) (plus your gitignored `config.local.toml`):

- `[paths]`: `input_dir` (defaults to `input/`), `additional_input_dirs`, `input_file_patterns`, `output_dir` (`reports/`), `log_dir` (`logs/`).
- `[browser]`: `preferred_order = ["edge", "chrome"]`, `cdp_port`, `incognito`, isolated profile paths, and executable paths.
- `[environments.prd]` & `[environments.uat]`: Per-environment `ukg_home_url`, `sf_home_url`, and `always_check_sf` overrides selectable via `--env`.
- `[systems.ukg]` & `[systems.sf]`: Base URLs, tab URL/title match keywords, login URL keywords, DOM selectors, and API endpoints.
- `[excel]`: `header_marker`, `required_columns`, `date_format`, and optional `[excel.column_aliases]`.
- `[checker]`, `[report]`, `[logging]`: Retries, deep-check toggle, output prefixes, and daily log settings (`logs/leavers_check_YYYY-MM-DD.log`).

---

## 4. Project Structure

```text
leavers_check/
├── config.toml                 # Public template TOML configuration
├── config.local.toml           # Local private overrides (gitignored; or ~/.leavers_check/config.local.toml)
├── main.py                     # All-in-one CLI entry point
├── run.bat                     # Windows one-click runner
├── launch_chrome.py            # Optional standalone browser launcher
├── requirements.txt            # Python dependencies
├── input/                      # Default source Excel folder
├── reports/                    # Generated Excel reports & ticket notes
├── logs/                       # Date-wise log files (YYYY-MM-DD)
├── src/leavers_check/
│   ├── config.py               # TOML config loader, local merge & dataclasses
│   ├── logging_setup.py        # Console + date-wise file logging
│   ├── cli.py                  # End-to-end interactive workflow
│   ├── browser/
│   │   ├── launcher.py         # Edge / Chrome discovery & CDP port management
│   │   └── cdp_client.py       # Tab management, env isolation & login checks
│   ├── systems/
│   │   ├── ukg.py              # UKG UI search client
│   │   └── sf.py               # SuccessFactors OData & job-details client
│   ├── io/
│   │   ├── excel_parser.py     # File discovery, prompt & format validation
│   │   └── reporter.py         # Console, Excel & ticket note exporter
│   └── core/
│       └── checker.py          # Scenario 1-4 & Error decision engine
└── tests/                      # Unit tests
```
