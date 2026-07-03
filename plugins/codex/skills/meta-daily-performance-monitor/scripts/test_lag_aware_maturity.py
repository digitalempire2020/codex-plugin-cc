#!/usr/bin/env python3
"""Regression tests for the lag-aware daily maturity contract."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path


SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL_ROOT / "scripts"
FIXTURES = SKILL_ROOT / "fixtures"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


extractor = load_module("extract_ghl_attribution_join", SCRIPTS / "extract_ghl_attribution_join.py")
runner = load_module("run_daily_report_from_extracts", SCRIPTS / "run_daily_report_from_extracts.py")
evaluator = load_module("evaluate_daily_report", SCRIPTS / "evaluate_daily_report.py")


class LagAwareMaturityTests(unittest.TestCase):
    def test_window_dates_include_mature_layers_and_matched_baselines(self) -> None:
        windows = extractor.window_dates("2026-07-03")
        runner_windows = runner.maturity_window_dates("2026-07-03")

        self.assertEqual(windows["d3_booking"]["cohort_dates"], ["2026-06-30"])
        self.assertEqual(windows["d21_appointment_window"]["cohort_dates"], ["2026-06-12"])
        self.assertEqual(windows["d24_appointment_window"]["cohort_dates"], ["2026-06-09"])
        self.assertEqual(windows["d30_revenue"]["cohort_dates"], ["2026-06-03"])
        self.assertEqual(windows["d3_booking_baseline_7d"]["since"], "2026-06-23")
        self.assertEqual(windows["d24_appointment_window_baseline_7d"]["until"], "2026-06-08")
        self.assertEqual(windows["d30_revenue_baseline_7d"]["outcome_cutoff_age_days"], 30)
        self.assertEqual(windows["d30_revenue"]["spend_join"], "acquisition_cohort")
        self.assertNotIn("d7_early_warning", windows)
        self.assertNotIn("d21_appointment_window_baseline_7d", windows)
        self.assertNotIn("d45_late_audit", windows)
        self.assertNotIn("d60_late_audit", windows)
        self.assertEqual(
            runner_windows["d24_appointment_window"],
            {key: windows["d24_appointment_window"][key] for key in runner_windows["d24_appointment_window"]},
        )
        self.assertNotIn("d7_early_warning", runner_windows)
        self.assertNotIn("d21_appointment_window_baseline_7d", runner_windows)

        late_windows = extractor.window_dates("2026-07-03", include_late_audit=True)
        self.assertEqual(late_windows["d45_late_audit"]["cohort_dates"], ["2026-05-19"])
        self.assertEqual(late_windows["d60_late_audit"]["cohort_dates"], ["2026-05-04"])

    def test_fixture_report_joins_d30_revenue_to_acquisition_cohort_spend(self) -> None:
        manifest_path = FIXTURES / "sample-daily-report-manifest.json"
        manifest = runner.load_json(manifest_path)
        with tempfile.TemporaryDirectory() as tmpdir:
            report = runner.build_report(
                manifest,
                Path(tmpdir),
                manifest_path,
            )

        bshr = report["treatments"]["Brazilian SHR"]["maturity_evidence"]["d30_revenue"]
        self.assertEqual(bshr["cohort_spend_basis"], "acquisition_cohort")
        self.assertEqual(bshr["cohort_spend"], 90.0)
        self.assertEqual(bshr["spend_basis"], "acquisition_cohort")
        self.assertEqual(bshr["ghl_roas"], 13.33)
        self.assertIn("d24_appointment_window_baseline_7d", report["maturity"]["layers"])
        self.assertNotIn("d7_early_warning", report["maturity"]["layers"])
        self.assertNotIn("d21_appointment_window_baseline_7d", report["maturity"]["layers"])

        campaign_rows = report["maturity_breakdowns"]["campaign"]
        campaign_d30 = next(row for row in campaign_rows if row["window"] == "d30_revenue" and row["id"] == "bshr-1")
        self.assertEqual(campaign_d30["maturity_evidence"]["cohort_spend"], 90.0)
        self.assertEqual(campaign_d30["maturity_evidence"]["cohort_spend_basis"], "acquisition_cohort")
        self.assertEqual(campaign_d30["maturity_evidence"]["ghl_roas"], 13.33)

        result = evaluator.evaluate(report)
        self.assertTrue(result["passed"], result)

    def test_missing_ghl_extract_marks_report_partial_without_evidence(self) -> None:
        manifest_path = FIXTURES / "sample-daily-report-manifest.json"
        manifest = runner.load_json(manifest_path)
        manifest["ghl_extracts"] = []
        manifest["status"] = "complete_fixture_live_ghl_join"
        with tempfile.TemporaryDirectory() as tmpdir:
            report = runner.build_report(
                manifest,
                Path(tmpdir),
                manifest_path,
            )

        self.assertEqual(report["status"], "partial_live_run_ghl_join_missing")
        self.assertIn("d3_booking", report["maturity"]["layers"])
        self.assertEqual(report["ghl_maturity_windows"], {})
        for treatment in report["treatments"].values():
            self.assertEqual(treatment["maturity_evidence"], {})


if __name__ == "__main__":
    unittest.main()
