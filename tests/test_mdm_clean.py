# -*- coding: utf-8 -*-
"""Unit tests for mdm_clean.py (stdlib unittest only)."""

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import mdm_clean as m  # noqa: E402


class NormalisationTests(unittest.TestCase):
    def test_normalize_text_handles_fullwidth_and_spaces(self):
        self.assertEqual(m.normalize_text("　轴承  6204\u200b "), "轴承 6204")
        self.assertEqual(m.normalize_text("Ｍ－０２１"), "M-021")

    def test_normalize_code(self):
        self.assertEqual(m.normalize_code(" m-001 "), "M-001")
        self.assertEqual(m.normalize_code("Ｍ－０２１"), "M-021")

    def test_name_key_ignores_spaces_punctuation_and_case(self):
        self.assertEqual(m.name_key(" 电磁阀 24V "), m.name_key("电磁阀24v"))
        self.assertEqual(m.name_key("轴承  6204"), m.name_key("轴承-6204"))
        self.assertEqual(m.name_key("压力表 Y-100"), m.name_key("压力表 y 100"))

    def test_normalize_unit_default_and_custom(self):
        aliases = m.build_unit_aliases({"罐": "DRUM"})
        self.assertEqual(m.normalize_unit("公斤", aliases), "KG")
        self.assertEqual(m.normalize_unit(" kg ", aliases), "KG")
        self.assertEqual(m.normalize_unit("个", aliases), "PCS")
        self.assertEqual(m.normalize_unit("罐", aliases), "DRUM")
        self.assertEqual(m.normalize_unit("", aliases), "")
        self.assertEqual(m.normalize_unit("自定义", aliases), "自定义")


class CleanRowsTests(unittest.TestCase):
    def _run(self, rows):
        columns = ["code", "name", "spec", "unit"]
        return m.clean_rows(columns, rows, unit_aliases=m.build_unit_aliases())

    def test_missing_required_field_is_blocking(self):
        ready, issues, summary = self._run([
            {"code": "M-1", "name": "螺栓", "spec": "M8", "unit": ""},
            {"code": "", "name": "备件", "spec": "", "unit": "个"},
            {"code": "M-2", "name": "螺母", "spec": "M8", "unit": "个"},
        ])
        self.assertEqual([r["code"] for r in ready], ["M-2"])
        missing = [i for i in issues if i["issue"] == "missing_field"]
        self.assertEqual(len(missing), 2)
        self.assertEqual({i["severity"] for i in missing}, {"ERROR"})
        self.assertEqual(summary["blocked_rows"], 2)

    def test_duplicate_code_keeps_most_complete_row(self):
        ready, issues, summary = self._run([
            {"code": "m-001", "name": "螺栓", "spec": "", "unit": "个"},
            {"code": "M-001 ", "name": "螺栓", "spec": "M8", "unit": "PCS"},
        ])
        dup = [i for i in issues if i["issue"] == "duplicate_code"]
        self.assertEqual(len(dup), 1)
        self.assertEqual(dup[0]["row"], "2")  # first row is less complete
        self.assertEqual(dup[0]["severity"], "ERROR")
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]["spec"], "M8")
        self.assertEqual(summary["duplicate_code_groups"], [("M-001", [2, 3])])

    def test_duplicate_name_and_similar_name_are_warnings(self):
        ready, issues, _ = self._run([
            {"code": "M-1", "name": "轴承 6204", "spec": "6204", "unit": "套"},
            {"code": "M-2", "name": "轴承  6204", "spec": "6204", "unit": "套"},
            {"code": "M-3", "name": "不锈钢球阀 DN25", "spec": "DN25", "unit": "个"},
            {"code": "M-4", "name": "不锈钢球伐 DN25", "spec": "DN25", "unit": "个"},
        ])
        dup_names = [i for i in issues if i["issue"] == "duplicate_name"]
        similar = [i for i in issues if i["issue"] == "similar_name"]
        self.assertEqual(len(dup_names), 1)
        self.assertEqual(len(similar), 1)
        self.assertEqual({i["severity"] for i in dup_names + similar}, {"WARN"})
        self.assertEqual(sorted(r["code"] for r in ready), ["M-1", "M-3"])

    def test_unit_is_normalised_to_canonical_value(self):
        ready, issues, _ = self._run([
            {"code": "M-1", "name": "螺栓", "spec": "M8", "unit": " 公斤 "},
        ])
        self.assertEqual(ready[0]["unit"], "KG")
        info = [i for i in issues if i["issue"] == "unit_normalized"]
        self.assertEqual(len(info), 1)
        self.assertEqual(info[0]["severity"], "INFO")

    def test_unknown_column_raises(self):
        with self.assertRaises(ValueError):
            m.clean_rows(["code", "name"], [{"code": "1", "name": "x"}], required=["unit"])


class CliTests(unittest.TestCase):
    def test_cli_runs_on_sample_data(self):
        sample = ROOT / "examples" / "dirty_materials.csv"
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            result = subprocess.run(
                [sys.executable, str(ROOT / "mdm_clean.py"), str(sample), "--out-dir", str(out_dir)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            for name in ("import_ready.csv", "issues.csv", "report.md"):
                self.assertTrue((out_dir / name).exists(), name)

            with (out_dir / "import_ready.csv").open("r", encoding="utf-8-sig", newline="") as fh:
                ready = list(csv.DictReader(fh))
            ready_codes = {r["code"] for r in ready}
            # Duplicate code / missing fields / duplicate names must not be import-ready.
            for blocked in ("M-005", "M-003", "M-008"):
                self.assertNotIn(blocked, ready_codes)
            self.assertIn("M-001", ready_codes)
            self.assertTrue(all(r["unit"] in {"PCS", "KG", "SET", "M", "L", "BOX", "ROLL", "DRUM", "UNIT", "BOTTLE"} for r in ready))

            report = (out_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("# ERP Master Data Cleanup Report", report)
            self.assertIn("NEEDS REVIEW", report)
            self.assertIn("similar_name | 1", report)

            with (out_dir / "issues.csv").open("r", encoding="utf-8-sig", newline="") as fh:
                issues = list(csv.DictReader(fh))
            self.assertTrue(any(i["issue"] == "duplicate_code" and i["severity"] == "ERROR" for i in issues))
            self.assertTrue(any(i["issue"] == "similar_name" and i["severity"] == "WARN" for i in issues))

    def test_cli_custom_unit_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_path = tmp_path / "custom.csv"
            csv_path.write_text("code,name,unit\nA-1,测试件,罐\n", encoding="utf-8")
            map_path = tmp_path / "aliases.json"
            map_path.write_text(json.dumps({"罐": "DRUM"}, ensure_ascii=False), encoding="utf-8")
            out_dir = tmp_path / "out"
            result = subprocess.run(
                [sys.executable, str(ROOT / "mdm_clean.py"), str(csv_path),
                 "--out-dir", str(out_dir), "--unit-map", str(map_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            with (out_dir / "import_ready.csv").open("r", encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(rows[0]["unit"], "DRUM")


if __name__ == "__main__":
    unittest.main()
