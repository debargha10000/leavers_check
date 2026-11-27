"""Input Excel discovery, interactive prompting, and schema validation."""

from __future__ import annotations

import logging
import os
import warnings
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pandas as pd

from leavers_check.config import ExcelConfig, PathsConfig

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {".xls", ".xlsx", ".xlsm"}


class ExcelFormatError(ValueError):
    """Raised when the source Excel file does not match the expected report schema."""


def _clean_user_path(raw: str) -> Path:
    """Strip surrounding quotes/whitespace and expand ~ and environment variables."""
    cleaned = raw.strip().strip('"').strip("'")
    expanded = os.path.expandvars(os.path.expanduser(cleaned))
    return Path(expanded).resolve()


def _read_excel_raw(file_path: Path, header: int | None) -> pd.DataFrame:
    """Read an Excel sheet using the appropriate engine based on file extension."""
    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ExcelFormatError(
            f"Unsupported file type '{ext}'. Expected one of: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        )
    engine = "xlrd" if ext == ".xls" else "openpyxl"
    with warnings.catch_warnings():
        # Pandas 3.x warns that xlrd will be deprecated in a future major release
        warnings.simplefilter("ignore", category=FutureWarning)
        warnings.simplefilter("ignore", category=UserWarning)
        return pd.read_excel(file_path, header=header, engine=engine)


def discover_input_files(paths_cfg: PathsConfig) -> list[Path]:
    """
    Search configured input directories for matching leavers report files.

    Results are deduplicated and ordered with the primary input_dir prioritized,
    then sorted by modification time (newest first) within each search tier.
    """
    search_dirs = [paths_cfg.input_dir, *paths_cfg.additional_input_dirs]
    seen: set[Path] = set()
    discovered: list[Path] = []

    for directory in search_dirs:
        if not directory.is_dir():
            continue
        dir_matches: list[Path] = []
        for pattern in paths_cfg.input_file_patterns:
            for candidate in directory.glob(pattern):
                if not candidate.is_file():
                    continue
                if candidate.name.startswith("~$"):
                    continue
                if candidate.suffix.lower() not in SUPPORTED_EXTENSIONS:
                    continue
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    dir_matches.append(resolved)

        dir_matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        discovered.extend(dir_matches)

    return discovered


def resolve_input_file(
    paths_cfg: PathsConfig,
    explicit_file: str | Path | None = None,
    interactive: bool = True,
    input_fn: Callable[[str], str] = input,
) -> Path:
    """
    Locate the source Excel file from CLI argument, configured folders, or user prompt.
    """
    if explicit_file is not None:
        candidate = _clean_user_path(str(explicit_file))
        if not candidate.is_file():
            raise FileNotFoundError(f"Specified source file does not exist: {candidate}")
        return candidate

    candidates = discover_input_files(paths_cfg)
    if len(candidates) == 1:
        logger.info("Auto-detected source file: %s", candidates[0])
        return candidates[0]

    if len(candidates) > 1:
        if not interactive:
            logger.info("Multiple source files found; using newest: %s", candidates[0])
            return candidates[0]

        print("\nMultiple source files found:")
        for idx, path in enumerate(candidates, start=1):
            mtime = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            print(f"  [{idx}] {path}  (modified: {mtime})")

        while True:
            choice = input_fn("Select file number [1] or paste a full file path (or 'q' to quit): ").strip()
            if choice.lower() in {"q", "quit", "exit"}:
                raise FileNotFoundError("Source file selection cancelled by user.")
            if choice == "":
                return candidates[0]
            if choice.isdigit():
                idx = int(choice)
                if 1 <= idx <= len(candidates):
                    return candidates[idx - 1]
                print(f"Please enter a number between 1 and {len(candidates)}.")
                continue
            custom_path = _clean_user_path(choice)
            if custom_path.is_file():
                return custom_path
            print(f"File not found: {custom_path}")

    # Zero candidates found
    if not interactive:
        raise FileNotFoundError(
            f"No source file matching {paths_cfg.input_file_patterns} found in "
            f"{[str(d) for d in [paths_cfg.input_dir, *paths_cfg.additional_input_dirs]]}."
        )

    print("\n" + "=" * 70)
    print(" SOURCE FILE NOT FOUND")
    print("=" * 70)
    print(f" Expected folder : {paths_cfg.input_dir}")
    print(f" File patterns   : {', '.join(paths_cfg.input_file_patterns)}")
    print(" Tip: You can drag-and-drop the Excel file into this terminal window.")

    while True:
        raw = input_fn("\nEnter path to the weekly leavers Excel file (or 'q' to quit): ")
        if raw.strip().lower() in {"q", "quit", "exit"}:
            raise FileNotFoundError("No source file provided by user.")
        if not raw.strip():
            continue
        candidate = _clean_user_path(raw)
        if candidate.is_file():
            return candidate
        print(f"[ERROR] File not found: {candidate}. Please try again.")


def _normalize_person_id(value: object) -> str:
    """Normalize numeric/string Person ID values without trailing '.0'."""
    if pd.isna(value):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value).strip()
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def load_leavers_report(file_path: str | Path, excel_cfg: ExcelConfig) -> pd.DataFrame:
    """
    Load, validate, and normalize the weekly leavers Excel report.

    Validation checks:
      - Supported file extension (.xls, .xlsx, .xlsm)
      - Presence of header row containing `excel_cfg.header_marker`
      - Presence of all `excel_cfg.required_columns` (after optional alias mapping)
      - At least one non-empty record with a valid Person ID
      - Termination Date parsing & duplicate Person ID warnings
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Source file not found: {path}")

    raw_df = _read_excel_raw(path, header=None)
    if raw_df.empty:
        raise ExcelFormatError(f"Excel workbook '{path.name}' is empty.")

    marker = excel_cfg.header_marker.strip()
    header_idx: int | None = None
    for idx, row_values in enumerate(raw_df.itertuples(index=False, name=None)):
        cells = [str(v).strip() for v in row_values if not pd.isna(v)]
        if marker in cells:
            header_idx = idx
            break

    if header_idx is None:
        raise ExcelFormatError(
            f"Could not find header row containing '{marker}' in '{path.name}'."
        )

    df = _read_excel_raw(path, header=header_idx)
    df.columns = [str(col).strip() for col in df.columns]

    if excel_cfg.column_aliases:
        df = df.rename(columns=excel_cfg.column_aliases)

    missing_cols = [col for col in excel_cfg.required_columns if col not in df.columns]
    if missing_cols:
        raise ExcelFormatError(
            f"Excel format mismatch in '{path.name}'. Missing required columns: {missing_cols}. "
            f"Found columns: {df.columns.tolist()}"
        )

    df = df.dropna(how="all").copy()
    df["Person ID"] = df["Person ID"].apply(_normalize_person_id)
    df = df[df["Person ID"] != ""].copy()

    if df.empty:
        raise ExcelFormatError(
            f"No valid employee records (with non-empty 'Person ID') found in '{path.name}'."
        )

    # Normalize optional text columns so NaN never leaks into UI strings
    for col in ("First Name", "Last Name", "Legal Entity (Label)", "UPN"):
        if col in df.columns:
            df[col] = df[col].fillna("").astype(str).str.strip()

    # Format Termination Date and warn on unparseable values
    if "Termination Date" in df.columns:
        df["Termination Date Raw"] = df["Termination Date"]
        parsed_dates = pd.to_datetime(df["Termination Date"], errors="coerce")
        invalid_count = int(parsed_dates.isna().sum())
        if invalid_count > 0:
            logger.warning(
                "%d row(s) in '%s' have blank or unparseable Termination Date.",
                invalid_count,
                path.name,
            )
        df["Termination Date"] = parsed_dates.dt.strftime(excel_cfg.date_format).fillna("")

    duplicates = df[df["Person ID"].duplicated(keep=False)]["Person ID"].unique().tolist()
    if duplicates:
        logger.warning("Duplicate Person ID(s) found in source file: %s", duplicates)

    logger.info("Validated and loaded %d leaver record(s) from '%s'.", len(df), path.resolve())
    return df
