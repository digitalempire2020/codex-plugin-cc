#!/usr/bin/env python3
"""Assemble the daily Meta performance report from saved extraction JSON.

This script intentionally does not call the Meta MCP connector directly. Codex
or the automation runner should first save raw MCP extraction outputs, then use
this script for deterministic merging, exclusions, grouping, and reporting.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any


TREATMENT_PREFIXES = [
    ("Eye Rejuvenation Men", "Eye-Rejuvenation-Men"),
    ("Eye Rejuvenation", "Eye-Rejuvenation"),
    ("Brazilian SHR", "Brazilian-SHR"),
    ("Fairness UA", "Fairness-UA"),
    ("Milia Clear", "Milia-Clear"),
    ("Vajuvenation", "Vajuvenation"),
]

MATURITY_SPECS = [
    (
        "d3_booking",
        3,
        "D+3 booking maturity",
        "first mature contact-to-appointment booking checkpoint",
        "booking-quality hold, rotate, refresh, or cautious trim",
        "mature",
        True,
    ),
    (
        "d21_appointment_window",
        21,
        "D+21 appointment-window early read",
        "early read on the 3-week appointment window",
        "funnel leakage investigation; no final appointment-window decision alone",
        "early_window",
        False,
    ),
    (
        "d24_appointment_window",
        24,
        "D+24 mature appointment-window read",
        "mature appointment-window read allowing 3-day booking lag plus 3-week appointment window",
        "appointment-window quality, funnel leakage, treatment-level budget confidence",
        "mature",
        True,
    ),
    (
        "d30_revenue",
        30,
        "D+30 revenue maturity",
        "core mature sales-quality and ROAS read",
        "scale/protect, pause, or budget reallocation using cohort spend",
        "mature",
        True,
    ),
]
LATE_AUDIT_SPECS = [
    (
        "d45_late_audit",
        45,
        "D+45 late audit",
        "late close and delayed claimed-package audit",
        "long-tail correction and treatment-specific lag calibration",
        "late_audit",
        False,
    ),
    (
        "d60_late_audit",
        60,
        "D+60 late audit",
        "late close and delayed claimed-package audit",
        "long-tail correction and treatment-specific lag calibration",
        "late_audit",
        False,
    ),
]
CANONICAL_MATURITY_WINDOWS = {spec[0] for spec in MATURITY_SPECS + LATE_AUDIT_SPECS}
CANONICAL_MATURITY_WINDOWS.update({f"{spec[0]}_baseline_7d" for spec in MATURITY_SPECS if spec[-1]})
SUPPORTED_GHL_WINDOWS = {"snapshot", "trend_3d", "baseline_7d"} | CANONICAL_MATURITY_WINDOWS


@dataclass
class CampaignDay:
    account_id: str
    account_name: str
    campaign_id: str
    campaign_name: str
    day: str
    adset_id: str = ""
    adset_name: str = ""
    ad_id: str = ""
    ad_name: str = ""
    level: str = "campaign"
    spend: float = 0.0
    impressions: int = 0
    clicks: int = 0
    conversions: float = 0.0
    appointments: float = 0.0
    status: str | None = None
    source: str | None = None


@dataclass
class TreatmentMetrics:
    spend: float = 0.0
    impressions: int = 0
    clicks: int = 0
    conversions: float = 0.0
    appointments: float = 0.0
    campaign_ids: set[str] = field(default_factory=set)

    def add(self, row: CampaignDay) -> None:
        self.spend += row.spend
        self.impressions += row.impressions
        self.clicks += row.clicks
        self.conversions += row.conversions
        self.appointments += row.appointments
        self.campaign_ids.add(row.campaign_id)


@dataclass
class GhlMetrics:
    contacts: int = 0
    appointments_booked: int = 0
    shows: int = 0
    claimed_sales: int = 0
    revenue: float = 0.0
    matched_campaign_contacts: int = 0
    matched_adset_contacts: int = 0
    matched_ad_contacts: int = 0
    unmatched_contacts: int = 0

    def add(self, metrics: dict[str, Any]) -> None:
        self.contacts += to_int(metrics.get("contacts"))
        self.appointments_booked += to_int(metrics.get("appointments_booked"))
        self.shows += to_int(metrics.get("shows"))
        self.claimed_sales += to_int(metrics.get("claimed_sales"))
        self.revenue += to_float(metrics.get("revenue"))
        self.matched_campaign_contacts += to_int(metrics.get("matched_campaign_contacts"))
        self.matched_adset_contacts += to_int(metrics.get("matched_adset_contacts"))
        self.matched_ad_contacts += to_int(metrics.get("matched_ad_contacts"))
        self.unmatched_contacts += to_int(metrics.get("unmatched_contacts"))


def parse_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def window_dates(snapshot: str) -> dict[str, Any]:
    snap = parse_date(snapshot)
    trend_start = snap - timedelta(days=2)
    baseline_end = trend_start - timedelta(days=1)
    baseline_start = baseline_end - timedelta(days=6)
    return {
        "snapshot": snapshot,
        "trend": {
            "since": trend_start.isoformat(),
            "until": snap.isoformat(),
            "dates": [(trend_start + timedelta(days=i)).isoformat() for i in range(3)],
        },
        "baseline": {
            "since": baseline_start.isoformat(),
            "until": baseline_end.isoformat(),
            "dates": [(baseline_start + timedelta(days=i)).isoformat() for i in range(7)],
        },
    }


def date_range(start: date, end: date) -> list[str]:
    if end < start:
        return []
    return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]


def maturity_window(
    name: str,
    snap: date,
    age_days: int,
    label: str,
    purpose: str,
    allowed_decisions: str,
    maturity_status: str,
    baseline_for: str | None = None,
) -> dict[str, Any]:
    target_cohort = snap - timedelta(days=age_days)
    if baseline_for:
        baseline_start = target_cohort - timedelta(days=7)
        baseline_end = target_cohort - timedelta(days=1)
        cohort_dates = date_range(baseline_start, baseline_end)
        since = baseline_start.isoformat()
        until = baseline_end.isoformat()
        basis = (
            f"prior 7 contact cohorts before {baseline_for}; outcomes counted only through "
            f"each contact's D+{age_days} matched-age cutoff"
        )
        window_type = "maturity_baseline"
    else:
        cohort_dates = [target_cohort.isoformat()]
        since = target_cohort.isoformat()
        until = target_cohort.isoformat()
        basis = f"contact cohort created {age_days} days before snapshot; outcomes counted through D+{age_days}"
        window_type = "maturity"
    return {
        "since": since,
        "until": until,
        "cohort_dates": cohort_dates,
        "basis": basis,
        "window_type": window_type,
        "label": label,
        "purpose": purpose,
        "allowed_decisions": allowed_decisions,
        "maturity_status": maturity_status,
        "cohort_age_days": age_days,
        "outcome_cutoff_age_days": age_days,
        "spend_join": "acquisition_cohort",
        **({"baseline_for": baseline_for} if baseline_for else {}),
    }


def maturity_window_dates(snapshot: str, include_late_audit: bool = False) -> dict[str, Any]:
    snap = parse_date(snapshot)
    windows: dict[str, Any] = {}
    specs = MATURITY_SPECS + (LATE_AUDIT_SPECS if include_late_audit else [])
    for name, age_days, label, purpose, allowed_decisions, maturity_status, include_baseline in specs:
        windows[name] = maturity_window(name, snap, age_days, label, purpose, allowed_decisions, maturity_status)
        if include_baseline:
            baseline_name = f"{name}_baseline_7d"
            windows[baseline_name] = maturity_window(
                baseline_name,
                snap,
                age_days,
                f"{label} prior-7 baseline",
                f"matched-age prior-7 baseline for {purpose}",
                "comparison baseline only",
                "baseline",
                baseline_for=name,
            )
    return windows


def inclusive_dates(since: str | None, until: str | None) -> list[str]:
    if not since or not until:
        return []
    start = parse_date(since)
    end = parse_date(until)
    if end < start:
        return []
    return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]


def cohort_dates_for_window(window: dict[str, Any]) -> list[str]:
    cohort_dates = window.get("cohort_dates")
    if isinstance(cohort_dates, list):
        return [str(day) for day in cohort_dates]
    return inclusive_dates(window.get("since"), window.get("until"))


def maturity_layer_dict(window_name: str, window: dict[str, Any]) -> dict[str, Any]:
    return {
        "label": window.get("label") or window_name,
        "since": window.get("since"),
        "until": window.get("until"),
        "cohort_dates": cohort_dates_for_window(window),
        "cohort_age_days": window.get("cohort_age_days"),
        "outcome_cutoff_age_days": window.get("outcome_cutoff_age_days"),
        "window_type": window.get("window_type"),
        "basis": window.get("basis"),
        "purpose": window.get("purpose"),
        "allowed_decisions": window.get("allowed_decisions"),
        "maturity_status": window.get("maturity_status"),
        "spend_join": window.get("spend_join", "acquisition_cohort"),
        **({"baseline_for": window.get("baseline_for")} if window.get("baseline_for") else {}),
    }


def load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text())
    if isinstance(data, dict) and isinstance(data.get("result"), str):
        return json.loads(data["result"])
    if not isinstance(data, dict):
        raise ValueError(f"Expected object JSON in {path}")
    return data


def to_float(value: Any) -> float:
    if value in (None, ""):
        return 0.0
    if isinstance(value, list):
        return sum(extract_action_value(item) for item in value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def to_int(value: Any) -> int:
    return int(round(to_float(value)))


def extract_action_value(item: dict[str, Any]) -> float:
    value = item.get("value")
    if value is not None:
        return to_float(value)
    values = item.get("values") or []
    if values and isinstance(values, list):
        return to_float(values[0].get("value"))
    return 0.0


def extract_appointments(metrics: dict[str, Any]) -> float:
    total = 0.0
    for field_name in ("actions", "conversions"):
        actions = metrics.get(field_name) or []
        if not isinstance(actions, list):
            continue
        for action in actions:
            action_type = str(action.get("action_type") or action.get("indicator") or "")
            if "schedule_total" in action_type or "schedule_website" in action_type:
                total += extract_action_value(action)
    return total


def meta_extract_level(data: dict[str, Any]) -> str:
    extract_type = str(data.get("extract_type") or "")
    if "meta_adset_daily" in extract_type:
        return "adset"
    if "meta_ad_daily" in extract_type:
        return "ad"
    return "campaign"


def normalize_standard_rows(data: dict[str, Any], path: Path) -> list[CampaignDay]:
    if not isinstance(data.get("rows"), list):
        return []
    rows: list[CampaignDay] = []
    level = meta_extract_level(data)
    for raw in data.get("rows", []) or []:
        if not isinstance(raw, dict):
            continue
        day = str(raw.get("date") or raw.get("day") or raw.get("date_start") or "")
        if not day:
            continue
        rows.append(
            CampaignDay(
                account_id=str(raw.get("account_id") or data.get("account_id") or ""),
                account_name=str(raw.get("account_name") or ""),
                campaign_id=str(raw.get("campaign_id") or ""),
                campaign_name=str(raw.get("campaign_name") or ""),
                day=day,
                adset_id=str(raw.get("adset_id") or ""),
                adset_name=str(raw.get("adset_name") or ""),
                ad_id=str(raw.get("ad_id") or ""),
                ad_name=str(raw.get("ad_name") or ""),
                level=level,
                spend=to_float(raw.get("spend")),
                impressions=to_int(raw.get("impressions")),
                clicks=to_int(raw.get("clicks")),
                conversions=to_float(raw.get("meta_leads") or raw.get("conversions")),
                appointments=to_float(raw.get("meta_appointments") or raw.get("appointments")),
                status=raw.get("status") or raw.get("effective_status"),
                source=str(path),
            )
        )
    return rows


def normalize_campaign_extract(path: Path) -> list[CampaignDay]:
    data = load_json(path)
    standard_rows = normalize_standard_rows(data, path)
    if standard_rows:
        return standard_rows
    rows: list[CampaignDay] = []
    for result in data.get("results", []) or []:
        account_id = str(result.get("account_id") or "")
        account_name = str(result.get("account_name") or "")
        for campaign in result.get("campaigns", []) or []:
            campaign_id = str(campaign.get("campaign_id") or "")
            campaign_name = str(campaign.get("campaign_name") or "")
            period_keys = set()
            for key, value in campaign.items():
                if key.endswith("_by_period") and isinstance(value, dict):
                    period_keys.update(value)
            for period in sorted(period_keys):
                rows.append(
                    CampaignDay(
                        account_id=account_id,
                        account_name=account_name,
                        campaign_id=campaign_id,
                        campaign_name=campaign_name,
                        day=period,
                        level="campaign",
                        spend=to_float((campaign.get("spend_by_period") or {}).get(period)),
                        impressions=to_int((campaign.get("impressions_by_period") or {}).get(period)),
                        clicks=to_int((campaign.get("clicks_by_period") or {}).get(period)),
                        conversions=to_float((campaign.get("conversions_by_period") or {}).get(period)),
                        status=campaign.get("effective_status"),
                        source=str(path),
                    )
                )
        for insight in result.get("insights", []) or []:
            day = str(insight.get("date_start") or "")
            if not day:
                continue
            rows.append(
                    CampaignDay(
                        account_id=account_id,
                        account_name=account_name,
                        campaign_id=str(insight.get("campaign_id") or ""),
                        campaign_name=str(insight.get("campaign_name") or ""),
                        day=day,
                        adset_id=str(insight.get("adset_id") or ""),
                        adset_name=str(insight.get("adset_name") or ""),
                        ad_id=str(insight.get("ad_id") or ""),
                        ad_name=str(insight.get("ad_name") or ""),
                        level=meta_extract_level(data),
                        spend=to_float(insight.get("spend")),
                        impressions=to_int(insight.get("impressions")),
                        clicks=to_int(insight.get("clicks")),
                    conversions=to_float(insight.get("conversions")),
                    appointments=extract_appointments(insight),
                    source=str(path),
                )
            )
    return rows


def resolve_manifest_path(path: str, manifest_path: Path | None = None) -> Path:
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    if manifest_path:
        by_manifest = manifest_path.parent / candidate
        if by_manifest.exists():
            return by_manifest
    return candidate


def load_meta_rows(items: list[dict[str, Any]], manifest_path: Path | None = None) -> list[CampaignDay]:
    rows: list[CampaignDay] = []
    for item in items or []:
        rows.extend(normalize_campaign_extract(resolve_manifest_path(str(item["path"]), manifest_path)))
    return dedupe_rows(rows)


def treatment_for(campaign_name: str) -> str:
    for treatment, prefix in TREATMENT_PREFIXES:
        if campaign_name.startswith(prefix):
            return treatment
    return "New / Unmapped"


def is_excluded(row: CampaignDay, exclusions: list[dict[str, Any]]) -> bool:
    for exclusion in exclusions:
        if exclusion.get("status") != "active":
            continue
        if exclusion.get("type") != "campaign":
            continue
        account_ok = not exclusion.get("account_id") or exclusion.get("account_id") == row.account_id
        id_ok = exclusion.get("campaign_id") and exclusion.get("campaign_id") == row.campaign_id
        name_ok = exclusion.get("campaign_name") and exclusion.get("campaign_name") == row.campaign_name
        if account_ok and (id_ok or name_ok):
            return True
    return False


def row_entity_key(row: CampaignDay, level: str | None = None) -> str:
    entity_level = level or row.level
    if entity_level == "ad":
        return row.ad_id or row.ad_name
    if entity_level == "adset":
        return row.adset_id or row.adset_name
    return row.campaign_id or row.campaign_name


def row_entity_name(row: CampaignDay, level: str) -> str:
    if level == "ad":
        return row.ad_name
    if level == "adset":
        return row.adset_name
    return row.campaign_name


def dedupe_rows(rows: list[CampaignDay]) -> list[CampaignDay]:
    by_key: dict[tuple[str, str, str, str], CampaignDay] = {}
    for row in rows:
        key = (row.level, row.account_id, row_entity_key(row), row.day)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = row
            continue
        # Prefer the row with appointment/action details when duplicate snapshot and daily rows exist.
        if row.appointments > existing.appointments or row.conversions > existing.conversions:
            by_key[key] = row
        elif existing.spend == 0 and row.spend > 0:
            by_key[key] = row
    return list(by_key.values())


def summarize(rows: list[CampaignDay], dates: list[str], exclusions: list[dict[str, Any]]) -> dict[str, TreatmentMetrics]:
    out: dict[str, TreatmentMetrics] = defaultdict(TreatmentMetrics)
    for row in rows:
        if row.day not in dates:
            continue
        if is_excluded(row, exclusions):
            continue
        out[treatment_for(row.campaign_name)].add(row)
    return dict(out)


def summarize_entities(
    rows: list[CampaignDay],
    dates: list[str],
    exclusions: list[dict[str, Any]],
    level: str,
) -> dict[str, dict[str, TreatmentMetrics]]:
    by_id: dict[str, TreatmentMetrics] = defaultdict(TreatmentMetrics)
    by_name: dict[str, TreatmentMetrics] = defaultdict(TreatmentMetrics)
    for row in rows:
        if row.level != level or row.day not in dates:
            continue
        if is_excluded(row, exclusions):
            continue
        key = row_entity_key(row, level)
        if not key:
            continue
        by_id[key].add(row)
        name = row_entity_name(row, level)
        if name:
            by_name[name].add(row)
    return {"by_id": dict(by_id), "by_name": dict(by_name)}


def metric_dict(metrics: TreatmentMetrics) -> dict[str, Any]:
    ctr = metrics.clicks / metrics.impressions * 100 if metrics.impressions else None
    cpc = metrics.spend / metrics.clicks if metrics.clicks else None
    cpm = metrics.spend / metrics.impressions * 1000 if metrics.impressions else None
    cpa = metrics.spend / metrics.appointments if metrics.appointments else None
    return {
        "spend": round(metrics.spend, 2),
        "impressions": metrics.impressions,
        "clicks": metrics.clicks,
        "ctr_pct": round(ctr, 2) if ctr is not None else None,
        "cpc": round(cpc, 2) if cpc is not None else None,
        "cpm": round(cpm, 2) if cpm is not None else None,
        "meta_conversions": round(metrics.conversions, 2),
        "visible_appointments": round(metrics.appointments, 2),
        "cost_per_visible_appointment": round(cpa, 2) if cpa is not None else None,
        "campaign_count": len(metrics.campaign_ids),
    }


def ghl_metric_dict(
    metrics: GhlMetrics,
    spend: float | None = None,
    spend_basis: str | None = None,
) -> dict[str, Any]:
    cost_per_ghl_contact = spend / metrics.contacts if spend and metrics.contacts else None
    cost_per_ghl_appointment = spend / metrics.appointments_booked if spend and metrics.appointments_booked else None
    cost_per_claimed_sale = spend / metrics.claimed_sales if spend and metrics.claimed_sales else None
    roas = metrics.revenue / spend if spend and metrics.revenue else None
    appointment_to_sale = metrics.claimed_sales / metrics.appointments_booked * 100 if metrics.appointments_booked else None
    revenue_per_appointment = metrics.revenue / metrics.appointments_booked if metrics.appointments_booked else None
    return {
        "contacts": metrics.contacts,
        "appointments_booked": metrics.appointments_booked,
        "shows": metrics.shows,
        "claimed_sales": metrics.claimed_sales,
        "revenue": round(metrics.revenue, 2),
        "matched_campaign_contacts": metrics.matched_campaign_contacts,
        "matched_adset_contacts": metrics.matched_adset_contacts,
        "matched_ad_contacts": metrics.matched_ad_contacts,
        "unmatched_contacts": metrics.unmatched_contacts,
        "spend": round(spend, 2) if spend is not None else None,
        "spend_basis": spend_basis,
        "cost_per_ghl_contact": round(cost_per_ghl_contact, 2) if cost_per_ghl_contact is not None else None,
        "cost_per_ghl_appointment": round(cost_per_ghl_appointment, 2) if cost_per_ghl_appointment is not None else None,
        "cost_per_claimed_sale": round(cost_per_claimed_sale, 2) if cost_per_claimed_sale is not None else None,
        "appointment_to_sale_pct": round(appointment_to_sale, 2) if appointment_to_sale is not None else None,
        "revenue_per_appointment": round(revenue_per_appointment, 2) if revenue_per_appointment is not None else None,
        "ghl_roas": round(roas, 2) if roas is not None else None,
    }


def action_text(action: Any) -> str:
    if isinstance(action, dict):
        return str(action.get("text") or action.get("action") or action.get("reason") or "")
    return str(action)


def infer_bucket(text: str) -> str:
    lower = text.lower()
    if "scale" in lower or "protect" in lower:
        return "scale/protect"
    if "pause" in lower:
        return "pause"
    if "refresh" in lower:
        return "refresh"
    if "rotate" in lower:
        return "rotate"
    return "hold and monitor"


def infer_decision_layer(text: str, bucket: str) -> tuple[str, str, str]:
    lower = text.lower()
    if any(token in lower for token in ("roas", "revenue", "sale", "sales")):
        return "d30_revenue", "d30_revenue", "mature_required"
    if any(token in lower for token in ("appointment", "appt", "booking", "booked")):
        return "d3_booking", "d3_booking", "mature_required"
    if bucket in {"refresh", "rotate", "pause"}:
        return "d0_operating", "snapshot", "operating"
    return "d0_operating", "snapshot", "operating"


def normalize_action_items(actions: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for action in actions:
        text = action_text(action).strip()
        if not text:
            continue
        bucket = str(action.get("bucket") or infer_bucket(text)) if isinstance(action, dict) else infer_bucket(text)
        inferred_layer, inferred_window, inferred_status = infer_decision_layer(text, bucket)
        if isinstance(action, dict):
            decision_layer = str(action.get("decision_layer") or inferred_layer)
            evidence_window = str(action.get("evidence_window") or inferred_window)
            maturity_status = str(action.get("maturity_status") or inferred_status)
            reason = str(action.get("reason") or text)
        else:
            decision_layer = inferred_layer
            evidence_window = inferred_window
            maturity_status = inferred_status
            reason = "Manifest action normalized with lag-aware evidence metadata."
        out.append(
            {
                "text": text,
                "bucket": bucket,
                "decision_layer": decision_layer,
                "evidence_window": evidence_window,
                "maturity_status": maturity_status,
                "reason": reason,
            }
        )
    return out


def load_ghl_extracts(
    manifest: dict[str, Any],
    manifest_path: Path | None = None,
) -> tuple[dict[str, dict[str, GhlMetrics]], dict[str, Any], list[dict[str, Any]], list[str]]:
    treatment_metrics: dict[str, dict[str, GhlMetrics]] = defaultdict(lambda: defaultdict(GhlMetrics))
    maturity_windows: dict[str, Any] = {}
    breakdowns: list[dict[str, Any]] = []
    source_files: list[str] = []

    for item in manifest.get("ghl_extracts", []) or []:
        path = resolve_manifest_path(str(item["path"]), manifest_path)
        extract = load_json(path)
        source_files.append(str(path))
        for window_name, window_data in (extract.get("maturity_windows") or {}).items():
            if window_name in CANONICAL_MATURITY_WINDOWS:
                maturity_windows[window_name] = window_data
        for treatment, windows in (extract.get("treatment_metrics") or {}).items():
            for window_name, metrics in (windows or {}).items():
                if window_name in SUPPORTED_GHL_WINDOWS and isinstance(metrics, dict):
                    treatment_metrics[str(treatment)][str(window_name)].add(metrics)
        for level in ("campaign_metrics", "adset_metrics", "ad_metrics"):
            rows = extract.get(level) or []
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    if row.get("window") not in SUPPORTED_GHL_WINDOWS:
                        continue
                    breakdowns.append({"level": level.replace("_metrics", ""), **row})

    return dict(treatment_metrics), maturity_windows, breakdowns, source_files


def ghl_metrics_from_dict(metrics: dict[str, Any]) -> GhlMetrics:
    out = GhlMetrics()
    out.add(metrics)
    return out


def lookup_entity_spend(
    lookup: dict[str, dict[str, TreatmentMetrics]],
    entity_id: Any,
    entity_name: Any,
) -> TreatmentMetrics:
    by_id = lookup.get("by_id") or {}
    by_name = lookup.get("by_name") or {}
    return by_id.get(str(entity_id or "")) or by_name.get(str(entity_name or "")) or TreatmentMetrics()


def enrich_maturity_breakdowns(
    ghl_breakdowns: list[dict[str, Any]],
    maturity_windows: dict[str, Any],
    entity_spend_metrics: dict[str, dict[str, dict[str, dict[str, TreatmentMetrics]]]],
) -> dict[str, list[dict[str, Any]]]:
    out = {"campaign": [], "adset": [], "ad": []}
    for row in ghl_breakdowns:
        level = str(row.get("level") or "")
        window_name = str(row.get("window") or "")
        if level not in out or window_name not in maturity_windows:
            continue
        window_data = maturity_windows[window_name]
        spend_lookup = entity_spend_metrics.get(level, {}).get(window_name, {})
        spend_metrics = lookup_entity_spend(spend_lookup, row.get("id"), row.get("name"))
        evidence = ghl_metric_dict(
            ghl_metrics_from_dict(row.get("metrics") or {}),
            spend_metrics.spend,
            "acquisition_cohort",
        )
        evidence.update(
            {
                "label": window_data.get("label") or window_name,
                "decision_layer": window_name,
                "evidence_window": window_name,
                "maturity_status": window_data.get("maturity_status"),
                "cohort_age_days": window_data.get("cohort_age_days"),
                "cohort_dates": cohort_dates_for_window(window_data),
                "allowed_decisions": window_data.get("allowed_decisions"),
                "cohort_spend": round(spend_metrics.spend, 2),
                "cohort_spend_basis": "acquisition_cohort",
                "entity_spend_key": row.get("id") or row.get("name"),
            }
        )
        out[level].append({**row, "maturity_evidence": evidence})
    return out


def render_money(value: float | int | None) -> str:
    if value is None:
        return "n/a"
    return f"SGD {value:,.2f}"


def render_num(value: Any, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:,.2f}{suffix}"
    return f"{value}{suffix}"


def build_report(manifest: dict[str, Any], output_dir: Path, manifest_path: Path | None = None) -> dict[str, Any]:
    run_date = manifest["run_date_sgt"]
    snapshot = manifest["snapshot_date_sgt"]
    windows = window_dates(snapshot)
    exclusions = manifest.get("exclusions", [])

    source_files = manifest.get("campaign_extracts", [])
    rows = load_meta_rows(source_files, manifest_path)
    adset_rows = load_meta_rows(manifest.get("adset_extracts", []), manifest_path)
    ad_rows = load_meta_rows(manifest.get("ad_extracts", []), manifest_path)
    ghl_by_treatment, ghl_maturity_windows, ghl_breakdowns, ghl_source_files = load_ghl_extracts(manifest, manifest_path)
    report_maturity_windows = maturity_window_dates(
        snapshot,
        include_late_audit=any(name in ghl_maturity_windows for name in ("d45_late_audit", "d60_late_audit")),
    )
    report_maturity_windows.update(ghl_maturity_windows)

    snapshot_metrics = summarize(rows, [snapshot], exclusions)
    trend_metrics = summarize(rows, windows["trend"]["dates"], exclusions)
    baseline_metrics = summarize(rows, windows["baseline"]["dates"], exclusions)
    maturity_spend_metrics = {
        window_name: summarize(rows, cohort_dates_for_window(window_data), exclusions)
        for window_name, window_data in ghl_maturity_windows.items()
    }
    entity_spend_metrics = {
        "campaign": {
            window_name: summarize_entities(rows, cohort_dates_for_window(window_data), exclusions, "campaign")
            for window_name, window_data in ghl_maturity_windows.items()
        },
        "adset": {
            window_name: summarize_entities(adset_rows, cohort_dates_for_window(window_data), exclusions, "adset")
            for window_name, window_data in ghl_maturity_windows.items()
        },
        "ad": {
            window_name: summarize_entities(ad_rows, cohort_dates_for_window(window_data), exclusions, "ad")
            for window_name, window_data in ghl_maturity_windows.items()
        },
    }
    maturity_breakdowns = enrich_maturity_breakdowns(ghl_breakdowns, ghl_maturity_windows, entity_spend_metrics)

    treatments = sorted(set(snapshot_metrics) | set(trend_metrics) | set(baseline_metrics) | set(ghl_by_treatment))
    treatment_json = {}
    for treatment in treatments:
        maturity_evidence: dict[str, Any] = {}
        for window_name, window_data in sorted(ghl_maturity_windows.items()):
            spend = maturity_spend_metrics.get(window_name, {}).get(treatment, TreatmentMetrics()).spend
            evidence = ghl_metric_dict(
                ghl_by_treatment.get(treatment, {}).get(window_name, GhlMetrics()),
                spend,
                "acquisition_cohort",
            )
            evidence.update(
                {
                    "label": window_data.get("label") or window_name,
                    "decision_layer": window_name,
                    "evidence_window": window_name,
                    "maturity_status": window_data.get("maturity_status"),
                    "cohort_age_days": window_data.get("cohort_age_days"),
                    "cohort_dates": cohort_dates_for_window(window_data),
                    "allowed_decisions": window_data.get("allowed_decisions"),
                    "comparison_window": f"{window_name}_baseline_7d"
                    if f"{window_name}_baseline_7d" in ghl_maturity_windows
                    else None,
                    "cohort_spend": round(spend, 2),
                    "cohort_spend_basis": "acquisition_cohort",
                }
            )
            maturity_evidence[window_name] = evidence
        treatment_json[treatment] = {
            "snapshot": {
                **metric_dict(snapshot_metrics.get(treatment, TreatmentMetrics())),
                "ghl": ghl_metric_dict(
                    ghl_by_treatment.get(treatment, {}).get("snapshot", GhlMetrics()),
                    snapshot_metrics.get(treatment, TreatmentMetrics()).spend,
                    "snapshot_day",
                ),
                "maturity_status": "operating_snapshot",
            },
            "trend_3d": {
                **metric_dict(trend_metrics.get(treatment, TreatmentMetrics())),
                "ghl": ghl_metric_dict(
                    ghl_by_treatment.get(treatment, {}).get("trend_3d", GhlMetrics()),
                    trend_metrics.get(treatment, TreatmentMetrics()).spend,
                    "same_day_activity_3d",
                ),
                "maturity_status": "operating_context",
            },
            "baseline_7d": {
                **metric_dict(baseline_metrics.get(treatment, TreatmentMetrics())),
                "ghl": ghl_metric_dict(
                    ghl_by_treatment.get(treatment, {}).get("baseline_7d", GhlMetrics()),
                    baseline_metrics.get(treatment, TreatmentMetrics()).spend,
                    "same_day_activity_7d",
                ),
                "maturity_status": "operating_context",
            },
            "maturity_evidence": maturity_evidence,
        }
    ghl_join = dict(manifest.get("ghl_join", {"status": "not_joined_live"}))
    if ghl_source_files and ghl_join.get("status") == "not_joined_live":
        ghl_join["status"] = "joined_live"
    if ghl_source_files:
        ghl_join["source_files"] = ghl_source_files
        ghl_join["maturity_windows"] = ghl_maturity_windows
        ghl_join["breakdown_count"] = len(ghl_breakdowns)

    maturity_layers = {
        "d0_operating": {
            "label": "D0 operating snapshot",
            "since": snapshot,
            "until": snapshot,
            "cohort_dates": [snapshot],
            "basis": "same-day Meta delivery, LPV, lead, CPL, and tracking-quality evidence",
            "purpose": "operating traffic and lead-quality decisions",
            "allowed_decisions": "creative refresh, traffic-quality pause, budget cap, protect traffic winners",
            "maturity_status": "operating",
            "spend_join": "snapshot_day",
        }
    }
    maturity_layers.update(
        {
            window_name: maturity_layer_dict(window_name, window_data)
            for window_name, window_data in report_maturity_windows.items()
        }
    )
    raw_actions = manifest.get("actions", [])
    data_quality = list(manifest.get("data_quality", []))
    report_status = manifest.get("status", "partial_live_run_ghl_join_missing")
    if not ghl_source_files:
        report_status = "partial_live_run_ghl_join_missing"
        data_quality.append("GHL extract is missing; maturity layer definitions are shown without fabricated GHL evidence.")
    elif not ghl_maturity_windows:
        report_status = "partial_live_run_ghl_maturity_missing"
        data_quality.append("GHL extract did not include canonical lag-aware maturity windows; report is partial until the GHL extract is regenerated.")
    data_quality.extend(
        [
            "Lag-aware maturity model: D0 is operating evidence; D+3 is booking maturity; D+21 is early appointment-window evidence; D+24 is mature appointment-window evidence; D+30 is mature revenue/ROAS evidence.",
            "Mature GHL cost and ROAS metrics use Meta spend from the same acquisition cohort dates, not current snapshot-day spend.",
            "Prior-7 maturity baselines use matched-age cutoffs so older cohorts are not credited with extra follow-up time.",
        ]
    )

    data = {
        "run_date_sgt": run_date,
        "snapshot_date_sgt": snapshot,
        "windows": windows,
        "maturity": {
            "model_version": "lag-aware-daily-maturity-v1",
            "layers": maturity_layers,
            "decision_rule": "same-day appointment or ROAS weakness is immature unless supported by weak D0 delivery quality or a mature cohort layer.",
        },
        "status": report_status,
        "accounts_attempted": manifest.get("accounts", []),
        "source_files": source_files,
        "exclusions_applied": exclusions,
        "retry_outcome": manifest.get("retry_outcome", {}),
        "ghl_join": ghl_join,
        "treatments": treatment_json,
        "ghl_maturity_windows": ghl_maturity_windows,
        "ghl_breakdowns": ghl_breakdowns,
        "maturity_breakdowns": maturity_breakdowns,
        "actions": raw_actions,
        "action_items": normalize_action_items(raw_actions),
        "data_quality": data_quality,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"{run_date}-daily-meta-ads-performance-monitor.json"
    md_path = output_dir / f"{run_date}-daily-meta-ads-performance-monitor.md"
    data["output_files"] = {"json": str(json_path), "markdown": str(md_path)}
    json_path.write_text(json.dumps(data, indent=2))
    md_path.write_text(render_markdown(data))
    return data


def render_markdown(data: dict[str, Any]) -> str:
    lines = [
        "# Daily Meta Ads Performance Monitor",
        "",
        f"Run date: {data['run_date_sgt']} Asia/Singapore",
        f"Snapshot date covered: {data['snapshot_date_sgt']} Asia/Singapore",
        f"Run status: `{data['status']}`",
        "",
        "## Windows",
        "",
        f"- Snapshot: `{data['windows']['snapshot']}`",
        f"- Rolling 3-day trend: `{data['windows']['trend']['since']}` to `{data['windows']['trend']['until']}`",
        f"- Prior-7 baseline: `{data['windows']['baseline']['since']}` to `{data['windows']['baseline']['until']}`",
        "",
        "## Maturity Model",
        "",
        f"- Model: `{data.get('maturity', {}).get('model_version', 'unknown')}`",
        f"- Rule: {data.get('maturity', {}).get('decision_rule', 'Lag-aware decisions required.')}",
        "- D0 is an operating snapshot for delivery, traffic, LPV, lead, CPL, and tracking quality.",
        "- D+3 is the first mature booking-quality layer.",
        "- D+21 is an early appointment-window read; D+24 is the mature appointment-window read.",
        "- D+30 is the core sales-quality and ROAS layer using acquisition-cohort spend.",
        "",
        "## Source Coverage",
        "",
        f"- Accounts attempted: `{', '.join(data['accounts_attempted'])}`",
        f"- Campaign extract files: {len(data['source_files'])}",
        f"- GHL join: `{data['ghl_join'].get('status', 'unknown')}`",
        "",
        "## Exclusion Audit",
        "",
    ]
    if data["exclusions_applied"]:
        for exclusion in data["exclusions_applied"]:
            lines.append(
                f"- Excluded `{exclusion.get('campaign_id')}` / `{exclusion.get('campaign_name')}`: {exclusion.get('reason')}"
            )
    else:
        lines.append("- No exclusions configured.")

    lines.extend(
        [
            "",
            "## Treatment Snapshot",
            "",
        "| Treatment | Spend | Impressions | Clicks | CTR | CPC | CPM | Visible appointments |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for treatment, windows in data["treatments"].items():
        row = windows["snapshot"]
        lines.append(
            "| "
            + " | ".join(
                [
                    treatment,
                    render_money(row["spend"]),
                    render_num(row["impressions"]),
                    render_num(row["clicks"]),
                    render_num(row["ctr_pct"], "%"),
                    render_money(row["cpc"]) if row["cpc"] is not None else "n/a",
                    render_money(row["cpm"]) if row["cpm"] is not None else "n/a",
                    render_num(row["visible_appointments"]),
                ]
            )
            + " |"
        )

    lines.extend(["", "## Treatment Trend", ""])
    for treatment, windows in data["treatments"].items():
        snap = windows["snapshot"]
        trend = windows["trend_3d"]
        baseline = windows["baseline_7d"]
        snap_ghl = snap.get("ghl") or {}
        trend_ghl = trend.get("ghl") or {}
        baseline_ghl = baseline.get("ghl") or {}
        lines.extend(
            [
                f"### {treatment}",
                "",
                f"- Snapshot spend: {render_money(snap['spend'])}; CTR {render_num(snap['ctr_pct'], '%')}; CPC {render_money(snap['cpc']) if snap['cpc'] is not None else 'n/a'}; visible appointments {render_num(snap['visible_appointments'])}.",
                f"- Snapshot GHL operating context, not final maturity: contacts {render_num(snap_ghl.get('contacts'))}; appointments {render_num(snap_ghl.get('appointments_booked'))}; claimed sales {render_num(snap_ghl.get('claimed_sales'))}; revenue {render_money(snap_ghl.get('revenue'))}; same-day ROAS {render_num(snap_ghl.get('ghl_roas'))}.",
                f"- 3-day spend: {render_money(trend['spend'])}; CTR {render_num(trend['ctr_pct'], '%')}; CPC {render_money(trend['cpc']) if trend['cpc'] is not None else 'n/a'}; visible appointments {render_num(trend['visible_appointments'])}.",
                f"- 3-day same-day GHL context: contacts {render_num(trend_ghl.get('contacts'))}; appointments {render_num(trend_ghl.get('appointments_booked'))}; claimed sales {render_num(trend_ghl.get('claimed_sales'))}; revenue {render_money(trend_ghl.get('revenue'))}; same-day ROAS {render_num(trend_ghl.get('ghl_roas'))}.",
                f"- Prior-7 spend: {render_money(baseline['spend'])}; CTR {render_num(baseline['ctr_pct'], '%')}; CPC {render_money(baseline['cpc']) if baseline['cpc'] is not None else 'n/a'}; visible appointments {render_num(baseline['visible_appointments'])}.",
                f"- Prior-7 same-day GHL context: contacts {render_num(baseline_ghl.get('contacts'))}; appointments {render_num(baseline_ghl.get('appointments_booked'))}; claimed sales {render_num(baseline_ghl.get('claimed_sales'))}; revenue {render_money(baseline_ghl.get('revenue'))}; same-day ROAS {render_num(baseline_ghl.get('ghl_roas'))}.",
                "",
            ]
        )

    if data.get("ghl_maturity_windows"):
        lines.extend(["## GHL Maturity Evidence", ""])
        for name, window in data["ghl_maturity_windows"].items():
            lines.append(
                f"- `{name}`: `{window.get('since')}` to `{window.get('until')}`; basis: {window.get('basis', 'contact cohort')}."
            )
        lines.append("")
        for treatment, windows in data["treatments"].items():
            maturity = windows.get("maturity_evidence") or {}
            if not maturity:
                continue
            lines.extend(
                [
                    f"### {treatment} Mature Cohorts",
                    "",
                    "| Layer | Cohort spend | Contacts | Appointments | Shows | Sales | Revenue | Cost / Appt | ROAS | Status |",
                    "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
                ]
            )
            for name in ("d3_booking", "d21_appointment_window", "d24_appointment_window", "d30_revenue"):
                row = maturity.get(name)
                if not row:
                    continue
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            name,
                            render_money(row.get("cohort_spend")),
                            render_num(row.get("contacts")),
                            render_num(row.get("appointments_booked")),
                            render_num(row.get("shows")),
                            render_num(row.get("claimed_sales")),
                            render_money(row.get("revenue")),
                            render_money(row.get("cost_per_ghl_appointment")),
                            render_num(row.get("ghl_roas")),
                            str(row.get("maturity_status") or "n/a"),
                        ]
                    )
                    + " |"
                )
            lines.append("")

    lines.extend(["## Recommended Actions", ""])
    if data.get("action_items"):
        lines.extend(
            f"- `{item['bucket']}` via `{item['decision_layer']}` / `{item['evidence_window']}`: {item['text']}"
            for item in data["action_items"]
        )
    elif data["actions"]:
        lines.extend(f"- {action_text(action)}" for action in data["actions"])
    else:
        lines.append("- No action list supplied in manifest.")

    lines.extend(["", "## Data Quality", ""])
    if data["data_quality"]:
        lines.extend(f"- {item}" for item in data["data_quality"])
    else:
        lines.append("- No data-quality notes supplied.")

    if data.get("retry_outcome"):
        lines.extend(["", "## Retry Outcome", "", f"```json\n{json.dumps(data['retry_outcome'], indent=2)}\n```"])

    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output-dir", default="daily-meta-ads-performance-monitor-outputs")
    args = parser.parse_args()

    manifest = load_json(Path(args.manifest))
    result = build_report(manifest, Path(args.output_dir), Path(args.manifest))
    print(json.dumps(result["output_files"], indent=2))


if __name__ == "__main__":
    main()
