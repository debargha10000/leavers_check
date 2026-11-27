"""Unit tests for Excel discovery, interactive prompting, and format validation."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from leavers_check.config import ExcelConfig, PathsConfig
from leavers_check.io.excel_parser import (
    ExcelFormatError,
    discover_input_files,
    load_leavers_report,
    resolve_input_file,
)


class TestExcelParser(unittest.TestCase):
    def _excel_cfg(self) -> ExcelConfig:
        return ExcelConfig(
            header_marker="Person ID",
            date_format="%d/%m/%Y",
            required_columns=[
                "Person ID",
                "First Name",
                "Last Name",
                "Termination Date",
                "Legal Entity (Label)",
                "UPN",
            ],
        )

    def _write_sample_xlsx(self, path: Path, with_missing_col: bool = False) -> None:
        if with_missing_col:
            df = pd.DataFrame([["Person ID", "First Name"], [123456, "Alice"]])
        else:
            df = pd.DataFrame(
                [
                    ["Exported to Excel on 23 November 2026", None, None, None, None, None],
                    [None, None, None, None, None, None],
                    [
                        "Person ID",
                        "First Name",
                        "Last Name",
                        "Termination Date",
                        "Legal Entity (Label)",
                        "UPN",
                    ],
                    [100001.0, "Alice", "Smith", "2026-11-20", "Example Entity", "alice@example.com"],
                    [100002, "Bob", None, "2026-11-21", "Example Entity", "bob@example.com"],
                ]
            )
        df.to_excel(path, index=False, header=False)

    def test_discover_and_validate_xlsx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            in_dir = root / "input"
            in_dir.mkdir()
            sample = in_dir / "WeeklyLeaversReport.xlsx"
            self._write_sample_xlsx(sample)

            paths_cfg = PathsConfig(
                input_dir=in_dir,
                additional_input_dirs=[],
                input_file_patterns=["WeeklyLeavers*.xls", "WeeklyLeavers*.xlsx"],
                output_dir=root / "reports",
                log_dir=root / "logs",
            )
            found = discover_input_files(paths_cfg)
            self.assertEqual(found, [sample.resolve()])

            resolved = resolve_input_file(paths_cfg, interactive=False)
            self.assertEqual(resolved, sample.resolve())

            df = load_leavers_report(resolved, self._excel_cfg())
            self.assertEqual(len(df), 2)
            self.assertEqual(df.iloc[0]["Person ID"], "100001")
            self.assertEqual(df.iloc[0]["Termination Date"], "20/11/2026")
            self.assertEqual(df.iloc[1]["Last Name"], "")

    def test_missing_columns_raise_format_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "WeeklyLeaversBad.xlsx"
            self._write_sample_xlsx(bad, with_missing_col=True)
            with self.assertRaises(ExcelFormatError):
                load_leavers_report(bad, self._excel_cfg())

    def test_prompt_when_no_file_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            in_dir = root / "input"
            in_dir.mkdir()
            elsewhere = root / "other"
            elsewhere.mkdir()
            manual_file = elsewhere / "WeeklyLeaversCustom.xlsx"
            self._write_sample_xlsx(manual_file)

            paths_cfg = PathsConfig(
                input_dir=in_dir,
                additional_input_dirs=[],
                input_file_patterns=["WeeklyLeavers*.xlsx"],
                output_dir=root / "reports",
                log_dir=root / "logs",
            )
            # Simulate user pasting a quoted path from Windows Explorer
            resolved = resolve_input_file(
                paths_cfg,
                interactive=True,
                input_fn=lambda _: f'"{manual_file}"',
            )
            self.assertEqual(resolved, manual_file.resolve())


if __name__ == "__main__":
    unittest.main()
