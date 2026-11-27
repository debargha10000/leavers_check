"""Unit tests for configuration loading, local override merging, and environment isolation."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from leavers_check.config import load_config


class TestConfig(unittest.TestCase):
    def test_load_default_template_config(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        cfg = load_config(
            project_root / "config.toml",
            base_dir=project_root,
            load_local_overrides=False,
        )

        self.assertEqual(cfg.paths.input_dir, (project_root / "input").resolve())
        self.assertEqual(cfg.paths.output_dir, (project_root / "reports").resolve())
        self.assertEqual(cfg.paths.log_dir, (project_root / "logs").resolve())
        self.assertEqual(cfg.browser.preferred_order, ["chrome", "edge"])
        self.assertEqual(cfg.browser.cdp_port, 9222)
        self.assertIn("Person ID", cfg.excel.required_columns)
        self.assertEqual(cfg.active_env, "prd")
        self.assertEqual(cfg.systems.ukg.name, "UKG")
        self.assertEqual(cfg.systems.sf.name, "SuccessFactors")
        self.assertIn("ukg-uat.example.com", cfg.systems.other_env_ukg_hosts)

    def test_uat_environment_override(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        cfg = load_config(
            project_root / "config.toml",
            base_dir=project_root,
            env="uat",
            load_local_overrides=False,
        )

        self.assertEqual(cfg.active_env, "uat")
        self.assertEqual(cfg.systems.ukg.home_url, "https://ukg-uat.example.com/")
        self.assertTrue(cfg.checker.always_check_sf)
        self.assertIn("ukg-prod.example.com", cfg.systems.other_env_ukg_hosts)

        with self.assertRaises(ValueError):
            load_config(
                project_root / "config.toml",
                base_dir=project_root,
                env="nonexistent",
                load_local_overrides=False,
            )

    def test_local_override_merge_and_custom_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "config.toml"
            cfg_file.write_text(
                """
[paths]
input_dir = "my_in"
additional_input_dirs = ["extra_in"]
input_file_patterns = ["*.xlsx"]
output_dir = "my_out"
log_dir = "my_logs"

[browser]
preferred_order = ["chrome", "edge"]
cdp_port = 9333

[environments]
default = "prd"

[environments.prd]
ukg_home_url = "https://prod.example.com/"
""",
                encoding="utf-8",
            )
            local_file = tmp_path / "config.local.toml"
            local_file.write_text(
                """
[credentials]
email = "user@example.com"

[browser]
preferred_order = ["edge", "chrome"]
incognito = true
close_browser_on_exit = true

[environments.prd]
sf_company_id = "acme_co"
""",
                encoding="utf-8",
            )

            cfg = load_config(cfg_file, base_dir=tmp_path, load_local_overrides=True)
            self.assertEqual(cfg.paths.input_dir, (tmp_path / "my_in").resolve())
            self.assertEqual(cfg.paths.additional_input_dirs, [(tmp_path / "extra_in").resolve()])
            self.assertEqual(cfg.paths.output_dir, (tmp_path / "my_out").resolve())
            self.assertEqual(cfg.browser.preferred_order, ["edge", "chrome"])
            self.assertTrue(cfg.browser.incognito)
            self.assertTrue(cfg.browser.close_browser_on_exit)
            self.assertEqual(cfg.credentials.email, "user@example.com")
            self.assertEqual(cfg.systems.sf.company_id, "acme_co")
            self.assertEqual(cfg.browser.cdp_port, 9333)
            self.assertEqual(cfg.browser.cdp_url, "http://127.0.0.1:9333")


if __name__ == "__main__":
    unittest.main()
