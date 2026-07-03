#!/usr/bin/env python3
"""Evaluate a daily Meta performance report JSON against durable rules."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


REQUIRED_ACCOUNTS = {"act_580611806455331", "act_1326951114665034"}
HACKED_CAMPAIGN_ID = "120242670902740766"


def parse_day(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d")


def fail(message: str, failures: list[str]) -> None:
    failures.append(message)


def warn(message: str, warnings: list[str]) -> None:
    warnings.append(message)


def has_hacked_exclusion(data: dict[str, Any]) -> bool:
    exclusions = data.get("exclusions_applied") or data.get("known_exclusions") or []
    for exclusion in exclusions:
        if exclusion.get("campaign_id") == HACKED_CAMPAIGN_ID:
            return True
    return False


def treatment_keys(data: dict[str, Any]) -> set[str]:
    if "treatments" in data:
        return set(data["treatments"])
    if "snapshot_treatments" in data:
        return set(data["snapshot_treatments"])
    return set()


def action_text(action: Any) -> str:
    if isinstance(action, dict):
        return str(action.get("text") or action.get("action") or action.get("reason") or "")
    return str(action)


def action_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    items = data.get("action_items")
    if isinstance(items, list):
        return [item for item in items if isinstance(item, dict)]
    out: list[dict[str, Any]] = []
    for action in data.get("actions") or data.get("top_actions") or []:
        text = action_text(action)
        if text:
            out.append({"text": text})
    return out


def text_mentions_any(text: str, tokens: tuple[str, ...]) -> bool:
    lower = text.lower()
    return any(token in lower for token in tokens)


def hard_bucket(item: dict[str, Any]) -> bool:
    bucket = str(item.get("bucket") or "").lower()
    text = action_text(item).lower()
    return any(token in bucket or token in text for token in ("pause", "scale", "protect", "cut", "trim"))


def evaluate(data: dict[str, Any]) -> dict[str, Any]:
    failures: list[str] = []
    warnings: list[str] = []

    snapshot = data.get("snapshot_date_sgt")
    if not snapshot:
        fail("Missing snapshot_date_sgt.", failures)
    else:
        try:
            snap_dt = parse_day(snapshot)
        except ValueError:
            fail("snapshot_date_sgt must be YYYY-MM-DD.", failures)
            snap_dt = None
        windows = data.get("windows") or {}
        if snap_dt and windows:
            trend = windows.get("trend") or {}
            baseline = windows.get("baseline") or {}
            expected_trend_since = (snap_dt - timedelta(days=2)).strftime("%Y-%m-%d")
            expected_baseline_until = (snap_dt - timedelta(days=3)).strftime("%Y-%m-%d")
            expected_baseline_since = (snap_dt - timedelta(days=9)).strftime("%Y-%m-%d")
            if trend.get("since") != expected_trend_since or trend.get("until") != snapshot:
                fail("3-day trend window is not snapshot-2 through snapshot.", failures)
            if baseline.get("since") != expected_baseline_since or baseline.get("until") != expected_baseline_until:
                fail("Prior-7 baseline window is not the seven days before the 3-day trend.", failures)
        elif not windows:
            warn("Missing windows object; cannot verify exact trend/baseline dates.", warnings)

    accounts = set(data.get("accounts_attempted") or data.get("accounts") or [])
    missing_accounts = REQUIRED_ACCOUNTS - accounts
    if missing_accounts:
        fail(f"Missing required account attempts: {', '.join(sorted(missing_accounts))}.", failures)

    if not has_hacked_exclusion(data):
        fail(f"Missing hacked campaign exclusion {HACKED_CAMPAIGN_ID}.", failures)

    keys = treatment_keys(data)
    if "Eye Rejuvenation Men" in keys and "Eye Rejuvenation" in keys:
        pass
    elif "Eye Rejuvenation Men" in keys:
        pass
    else:
        warn("Eye Rejuvenation Men treatment key not present; verify it had no spend before accepting.", warnings)

    if any(key.startswith("Eye-Rejuvenation-Men") for key in keys):
        fail("Treatment keys should use normalized label 'Eye Rejuvenation Men', not raw prefix.", failures)

    status = str(data.get("status") or "")
    ghl = data.get("ghl_join") or {}
    ghl_status = str(ghl.get("status") or "")
    if not ghl_status:
        warn("Missing ghl_join.status.", warnings)
    if ghl_status != "joined_live" and "partial" not in status:
        fail("Report without live GHL join must be marked partial.", failures)

    retry = data.get("retry_outcome") or {}
    data_quality_text = " ".join(str(item) for item in data.get("data_quality", []))
    mentions_service_error = "Service temporarily unavailable" in data_quality_text or "temporary service error" in data_quality_text
    if mentions_service_error and not retry:
        fail("Meta service error mentioned but retry_outcome is missing.", failures)
    if "rate limit" in data_quality_text.lower() and "429" not in data_quality_text:
        warn("Data quality mentions rate limit without 429 evidence; verify classification.", warnings)

    actions = data.get("actions") or data.get("top_actions") or data.get("action_items") or []
    if not actions:
        fail("Missing recommended actions.", failures)

    maturity = data.get("maturity") or {}
    maturity_layers = maturity.get("layers") or {}
    required_layers = {"d0_operating", "d3_booking", "d21_appointment_window", "d24_appointment_window", "d30_revenue"}
    missing_layers = required_layers - set(maturity_layers)
    if missing_layers:
        fail(f"Missing maturity layers: {', '.join(sorted(missing_layers))}.", failures)
    for baseline_layer in ("d3_booking_baseline_7d", "d24_appointment_window_baseline_7d", "d30_revenue_baseline_7d"):
        if baseline_layer not in maturity_layers:
            fail(f"Missing mature prior-7 baseline layer {baseline_layer}.", failures)

    serialized = json.dumps(data).lower()
    if "same-day appointment" in serialized and "immature" not in serialized:
        warn("Same-day appointment language appears without an explicit immature-cohort caveat.", warnings)

    for item in action_items(data):
        text = action_text(item)
        decision_layer = str(item.get("decision_layer") or "")
        evidence_window = str(item.get("evidence_window") or "")
        maturity_status = str(item.get("maturity_status") or "")
        if text_mentions_any(text, ("appointment", "appt", "booking", "booked", "roas", "revenue", "sale", "sales")):
            if not decision_layer or not evidence_window or not maturity_status:
                fail(f"Action lacks maturity metadata: {text}", failures)
        if hard_bucket(item) and text_mentions_any(text, ("roas", "revenue", "sale", "sales")):
            if decision_layer != "d30_revenue" or evidence_window != "d30_revenue":
                fail(f"Hard sales/ROAS action must cite d30_revenue evidence: {text}", failures)
        if hard_bucket(item) and text_mentions_any(text, ("appointment", "appt", "booking", "booked")):
            if decision_layer not in {"d3_booking", "d24_appointment_window"}:
                fail(f"Hard appointment action must cite mature booking or appointment-window evidence: {text}", failures)

    for treatment, windows in (data.get("treatments") or {}).items():
        maturity_evidence = (windows or {}).get("maturity_evidence") or {}
        d30 = maturity_evidence.get("d30_revenue") or {}
        if d30.get("ghl_roas") is not None and d30.get("cohort_spend_basis") != "acquisition_cohort":
            fail(f"{treatment} d30_revenue ROAS does not use acquisition-cohort spend basis.", failures)
        for name in ("d3_booking", "d24_appointment_window", "d30_revenue"):
            row = maturity_evidence.get(name) or {}
            if row and row.get("spend_basis") != "acquisition_cohort":
                fail(f"{treatment} {name} maturity evidence lacks acquisition-cohort spend basis.", failures)

    if "meta purchase" in serialized and "not sales truth" not in serialized and "not sales source of truth" not in serialized:
        warn("Meta purchase data appears without an explicit sales-truth caveat.", warnings)

    return {
        "passed": not failures,
        "failures": failures,
        "warnings": warnings,
        "failure_count": len(failures),
        "warning_count": len(warnings),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("report_json")
    parser.add_argument("--output")
    args = parser.parse_args()

    data = json.loads(Path(args.report_json).read_text())
    result = evaluate(data)
    text = json.dumps(result, indent=2)
    if args.output:
        Path(args.output).write_text(text + "\n")
    print(text)
    if not result["passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
