#!/usr/bin/env python3
"""Extract a PII-minimal GHL attribution join for the daily Meta report.

The output is an aggregate JSON contract consumed by
run_daily_report_from_extracts.py. It intentionally does not save contact
names, phone numbers, emails, or API tokens.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx


BASE_URL = "https://services.leadconnectorhq.com"
GHL_VERSION = "2021-07-28"
SGT = ZoneInfo("Asia/Singapore")

TREATMENT_PREFIXES = [
    ("Eye Rejuvenation Men", "Eye-Rejuvenation-Men"),
    ("Eye Rejuvenation", "Eye-Rejuvenation"),
    ("Brazilian SHR", "Brazilian-SHR"),
    ("Fairness UA", "Fairness-UA"),
    ("Milia Clear", "Milia-Clear"),
    ("Vajuvenation", "Vajuvenation"),
]

TREATMENT_PIPELINES = {
    "Eye Rejuvenation": ["Exilis Eye Rejuvenation"],
    "Eye Rejuvenation Men": ["Exilis Eye Rejuvenation"],
    "Brazilian SHR": ["Brazilian SHR"],
    "Fairness UA": ["UA Hair Removal", "Silky Snow Underarms"],
    "Milia Clear": ["MiliaClear Women", "MiliaClear Men"],
    "Vajuvenation": ["Vajuvenation Intimate White", "Exilis V-tightening"],
}

TREATMENT_CALENDAR_KEYWORDS = {
    "Eye Rejuvenation": ["Youth Freeze Eye", "Eye Rejuvenation"],
    "Eye Rejuvenation Men": ["Youth Freeze Eye", "Eye Rejuvenation"],
    "Brazilian SHR": ["Brazilian", "Crystal Freeze Laser Hair Removal"],
    "Fairness UA": ["Underarms", "UA Hair", "Silky Snow"],
    "Milia Clear": ["MiliaClear", "Milia Clear"],
    "Vajuvenation": ["Vajuvenation", "V-Rejuvenation", "V-tightening"],
}


@dataclass
class Attribution:
    treatment: str
    campaign_id: str = ""
    campaign_name: str = ""
    adset_id: str = ""
    adset_name: str = ""
    ad_id: str = ""
    ad_name: str = ""
    source: str = ""
    medium: str = ""
    match_level: str = "unmatched"


@dataclass
class ContactFacts:
    contact_id: str
    created_date: str | None
    attribution: Attribution
    appointment_booked_dates: list[str] = field(default_factory=list)
    show_dates: list[str] = field(default_factory=list)
    sale_dates: list[str] = field(default_factory=list)
    revenue: float = 0.0


@dataclass
class Metrics:
    contact_ids: set[str] = field(default_factory=set)
    appointments_booked: int = 0
    shows: int = 0
    claimed_sales: int = 0
    revenue: float = 0.0
    matched_campaign_contacts: set[str] = field(default_factory=set)
    matched_adset_contacts: set[str] = field(default_factory=set)
    matched_ad_contacts: set[str] = field(default_factory=set)
    unmatched_contacts: set[str] = field(default_factory=set)

    def add_contact(self, facts: ContactFacts) -> None:
        self.contact_ids.add(facts.contact_id)
        if facts.attribution.campaign_id or facts.attribution.campaign_name:
            self.matched_campaign_contacts.add(facts.contact_id)
        if facts.attribution.adset_id or facts.attribution.adset_name:
            self.matched_adset_contacts.add(facts.contact_id)
        if facts.attribution.ad_id or facts.attribution.ad_name:
            self.matched_ad_contacts.add(facts.contact_id)
        if facts.attribution.match_level == "unmatched":
            self.unmatched_contacts.add(facts.contact_id)

    def as_dict(self) -> dict[str, Any]:
        return {
            "contacts": len(self.contact_ids),
            "appointments_booked": self.appointments_booked,
            "shows": self.shows,
            "claimed_sales": self.claimed_sales,
            "revenue": round(self.revenue, 2),
            "matched_campaign_contacts": len(self.matched_campaign_contacts),
            "matched_adset_contacts": len(self.matched_adset_contacts),
            "matched_ad_contacts": len(self.matched_ad_contacts),
            "unmatched_contacts": len(self.unmatched_contacts),
        }


class GhlClient:
    def __init__(self, api_key: str, location_id: str, min_interval_seconds: float):
        self.location_id = location_id
        self.min_interval_seconds = min_interval_seconds
        self._request_lock = asyncio.Lock()
        self._last_request_at = 0.0
        self.client = httpx.AsyncClient(
            timeout=45,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Version": GHL_VERSION,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "ghl-ads-mcp/1.0 (+https://www.bellezza.com.sg)",
            },
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(8):
            async with self._request_lock:
                elapsed = time.monotonic() - self._last_request_at
                if elapsed < self.min_interval_seconds:
                    await asyncio.sleep(self.min_interval_seconds - elapsed)
                response = await self.client.get(f"{BASE_URL}{path}", params=params or {})
                self._last_request_at = time.monotonic()
            if response.status_code == 429 and attempt < 7:
                retry_after = response.headers.get("retry-after")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else min(30.0, 2.0 * (attempt + 1))
                print(f"GHL 429 for {path}; retrying in {delay:.1f}s", file=sys.stderr, flush=True)
                await asyncio.sleep(delay)
                continue
            response.raise_for_status()
            return response.json()
        raise RuntimeError(f"Exhausted retries for {path}")


def load_env(path: Path) -> None:
    for line in path.read_text(errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ[key.strip()] = value.strip().strip("\"'")


def parse_dt(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def local_day(value: Any) -> str | None:
    parsed = parse_dt(value)
    if not parsed:
        return None
    return parsed.astimezone(SGT).date().isoformat()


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
        dates = date_range(baseline_start, baseline_end)
        since = baseline_start.isoformat()
        until = baseline_end.isoformat()
        basis = (
            f"prior 7 contact cohorts before {baseline_for}; outcomes counted only through "
            f"each contact's D+{age_days} matched-age cutoff"
        )
        window_type = "maturity_baseline"
    else:
        dates = [target_cohort.isoformat()]
        since = target_cohort.isoformat()
        until = target_cohort.isoformat()
        basis = f"contact cohort created {age_days} days before snapshot; outcomes counted through D+{age_days}"
        window_type = "maturity"
    return {
        "since": since,
        "until": until,
        "dates": dates,
        "cohort_dates": dates,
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


def window_dates(snapshot: str, include_late_audit: bool = False) -> dict[str, Any]:
    snap = datetime.strptime(snapshot, "%Y-%m-%d").date()
    trend_start = snap - timedelta(days=2)
    baseline_end = trend_start - timedelta(days=1)
    baseline_start = baseline_end - timedelta(days=6)
    windows = {
        "snapshot": {"since": snapshot, "until": snapshot, "dates": [snapshot], "basis": "same-day activity"},
        "trend_3d": {
            "since": trend_start.isoformat(),
            "until": snapshot,
            "dates": date_range(trend_start, snap),
            "basis": "same-day activity",
        },
        "baseline_7d": {
            "since": baseline_start.isoformat(),
            "until": baseline_end.isoformat(),
            "dates": date_range(baseline_start, baseline_end),
            "basis": "same-day activity",
        },
    }
    maturity_specs = [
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
    if include_late_audit:
        maturity_specs.extend(
            [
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
        )
    for name, age_days, label, purpose, allowed_decisions, maturity_status, include_baseline in maturity_specs:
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


def norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")


def treatment_for_text(*values: Any) -> str:
    haystack = " ".join(str(value or "") for value in values).lower()
    normalized = norm(haystack)
    for treatment, prefix in TREATMENT_PREFIXES:
        if prefix.lower() in haystack or norm(prefix) in normalized:
            return treatment
    if "exeye" in normalized or "youth-freeze-eye" in normalized or "eye-rejuvenation" in normalized:
        return "Eye Rejuvenation"
    if "brazilian" in normalized:
        return "Brazilian SHR"
    if "fairness-ua" in normalized or "silky-snow" in normalized or "underarm" in normalized:
        return "Fairness UA"
    if "milia" in normalized:
        return "Milia Clear"
    if "vajuvenation" in normalized or "v-rejuvenation" in normalized or "v-tightening" in normalized:
        return "Vajuvenation"
    return "New / Unmapped"


def is_meta_attribution(attr: dict[str, Any]) -> bool:
    text = " ".join(str(attr.get(key) or "") for key in ("utmSource", "utm_source", "sessionSource", "medium", "adSource"))
    return any(token in text.lower() for token in ("facebook", "instagram", "paid social", "fb"))


def url_params(attr: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in ("url", "pageUrl"):
        raw_url = attr.get(key)
        if not raw_url:
            continue
        parsed = parse_qs(urlparse(str(raw_url)).query)
        for param, values in parsed.items():
            if values and param not in out:
                out[param] = values[0]
    return out


def attr_value(attr: dict[str, Any], params: dict[str, str], *keys: str) -> str:
    for key in keys:
        value = attr.get(key)
        if value not in (None, ""):
            return str(value)
        value = params.get(key)
        if value not in (None, ""):
            return str(value)
    return ""


def attribution_from_raw(chosen: dict[str, Any], fallback_text: list[Any] | None = None) -> Attribution:
    params = url_params(chosen)
    campaign_name = attr_value(chosen, params, "utmCampaign", "campaign", "utm_campaign")
    adset_name = attr_value(chosen, params, "utmMedium", "utm_medium")
    ad_name = attr_value(chosen, params, "utmContent", "utm_content")
    treatment = treatment_for_text(campaign_name, adset_name, ad_name, *(fallback_text or []))
    attribution = Attribution(
        treatment=treatment,
        campaign_id=attr_value(chosen, params, "utmCampaignId", "campaignId", "utm_id"),
        campaign_name=campaign_name,
        adset_id=attr_value(chosen, params, "utmTerm", "utmKeyword", "utm_term"),
        adset_name=adset_name,
        ad_id=attr_value(chosen, params, "utmAdId", "adId", "ad_id"),
        ad_name=ad_name,
        source=attr_value(chosen, params, "utmSource", "utm_source", "adSource"),
        medium=attr_value(chosen, params, "medium", "utmMedium", "utm_medium"),
    )
    if attribution.ad_id:
        attribution.match_level = "ad"
    elif attribution.adset_id:
        attribution.match_level = "adset"
    elif attribution.campaign_id or attribution.campaign_name:
        attribution.match_level = "campaign"
    elif chosen:
        attribution.match_level = "utm_unmatched"
    return attribution


def extract_attribution(contact: dict[str, Any]) -> Attribution:
    candidates = [
        contact.get("lastAttributionSource") or {},
        contact.get("attributionSource") or {},
    ]
    candidates = [candidate for candidate in candidates if isinstance(candidate, dict)]
    chosen = next((candidate for candidate in candidates if is_meta_attribution(candidate)), candidates[0] if candidates else {})
    return attribution_from_raw(chosen, [contact.get("source")])


def extract_opportunity_attribution(opp: dict[str, Any]) -> Attribution | None:
    attributions = [item for item in (opp.get("attributions") or []) if isinstance(item, dict)]
    if not attributions:
        return None
    chosen = next(
        (item for item in reversed(attributions) if is_meta_attribution(item)),
        attributions[-1],
    )
    if not chosen:
        return None
    return attribution_from_raw(chosen, [opp.get("source")])


def should_replace_attribution(existing: Attribution, candidate: Attribution) -> bool:
    rank = {"unmatched": 0, "utm_unmatched": 1, "campaign": 2, "adset": 3, "ad": 4}
    return rank.get(candidate.match_level, 0) > rank.get(existing.match_level, 0)


def money(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def status_is_show(status: Any) -> bool:
    return str(status or "").strip().lower() in {"showed", "show", "completed", "confirmed_show"}


def is_claimed_sale(opp: dict[str, Any], stage_name_by_id: dict[str, str]) -> bool:
    stage = stage_name_by_id.get(str(opp.get("pipelineStageId") or ""), "").lower()
    status = str(opp.get("status") or "").lower()
    return money(opp.get("monetaryValue") or opp.get("value")) > 0 and ("claimed package" in stage or status == "won")


async def fetch_contacts_since(ghl: GhlClient, start_date: str, max_pages: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    params: dict[str, Any] = {"locationId": ghl.location_id, "limit": 100}
    contacts: list[dict[str, Any]] = []
    stats = {"pages": 0, "contacts_seen": 0, "contacts_kept": 0, "stopped_all_before_start": False}
    for _ in range(max_pages):
        data = await ghl.get("/contacts/", params)
        page_contacts = data.get("contacts", []) or []
        if not page_contacts:
            break
        stats["pages"] += 1
        stats["contacts_seen"] += len(page_contacts)
        before_count = 0
        for contact in page_contacts:
            day = local_day(contact.get("dateAdded"))
            if not day:
                continue
            if day < start_date:
                before_count += 1
                continue
            contacts.append(contact)
        if before_count == len(page_contacts):
            stats["stopped_all_before_start"] = True
            break
        meta = data.get("meta", {}) or {}
        start_after_id = meta.get("startAfterId")
        start_after = meta.get("startAfter")
        if not start_after_id and not start_after:
            break
        if start_after_id:
            params["startAfterId"] = start_after_id
        if start_after:
            params["startAfter"] = start_after
    stats["contacts_kept"] = len(contacts)
    return contacts, stats


async def fetch_pipelines(ghl: GhlClient) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, str]]:
    data = await ghl.get("/opportunities/pipelines", {"locationId": ghl.location_id})
    by_name: dict[str, dict[str, Any]] = {}
    stage_name_by_id: dict[str, str] = {}
    treatment_by_pipeline_id: dict[str, str] = {}
    for pipeline in data.get("pipelines", []) or []:
        name = str(pipeline.get("name") or "")
        if name:
            by_name[name] = pipeline
        for treatment, names in TREATMENT_PIPELINES.items():
            if name in names and pipeline.get("id"):
                treatment_by_pipeline_id[str(pipeline["id"])] = treatment
        for stage in pipeline.get("stages", []) or []:
            sid = stage.get("id")
            sname = stage.get("name")
            if sid and sname:
                stage_name_by_id[str(sid)] = str(sname)
    return by_name, stage_name_by_id, treatment_by_pipeline_id


async def fetch_opportunities_for_pipeline(
    ghl: GhlClient,
    pipeline_id: str,
    start_date: str,
    max_pages: int,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "location_id": ghl.location_id,
        "pipeline_id": pipeline_id,
        "status": "all",
        "limit": 100,
    }
    out: list[dict[str, Any]] = []
    for _ in range(max_pages):
        data = await ghl.get("/opportunities/search", params)
        opps = data.get("opportunities", []) or []
        if not opps:
            break
        out.extend(opps)
        before_count = 0
        for opp in opps:
            created = local_day(opp.get("createdAt"))
            if created and created < start_date:
                before_count += 1
        if before_count == len(opps):
            break
        meta = data.get("meta", {}) or {}
        start_after_id = meta.get("startAfterId")
        start_after = meta.get("startAfter")
        if not start_after_id and not start_after:
            break
        if start_after_id:
            params["startAfterId"] = start_after_id
        if start_after:
            params["startAfter"] = start_after
    return out


async def fetch_calendars(ghl: GhlClient) -> tuple[list[dict[str, Any]], dict[str, str]]:
    data = await ghl.get("/calendars/", {"locationId": ghl.location_id})
    calendars = data.get("calendars", []) or []
    treatment_by_calendar_id: dict[str, str] = {}
    for calendar in calendars:
        name = str(calendar.get("name") or "")
        cid = str(calendar.get("id") or "")
        if not cid:
            continue
        for treatment, keywords in TREATMENT_CALENDAR_KEYWORDS.items():
            if any(keyword.lower() in name.lower() for keyword in keywords):
                treatment_by_calendar_id[cid] = treatment
    return calendars, treatment_by_calendar_id


async def fetch_calendar_events(
    ghl: GhlClient,
    calendar_ids: list[str],
    event_start: datetime,
    event_end: datetime,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for calendar_id in calendar_ids:
        params = {
            "locationId": ghl.location_id,
            "calendarId": calendar_id,
            "startTime": int(event_start.timestamp() * 1000),
            "endTime": int(event_end.timestamp() * 1000),
        }
        data = await ghl.get("/calendars/events", params)
        for event in data.get("events", []) or []:
            if event.get("deleted"):
                continue
            event = dict(event)
            event["_calendarId"] = calendar_id
            events.append(event)
    return events


def add_activity_metrics(
    metrics_by_treatment: dict[str, dict[str, Metrics]],
    breakdown_metrics: dict[tuple[str, str, str, str], Metrics],
    windows: dict[str, Any],
    facts: ContactFacts,
    snapshot_date: str,
) -> None:
    treatment = facts.attribution.treatment
    for window_name, window in windows.items():
        dates = set(window["dates"])
        metric = metrics_by_treatment[treatment][window_name]
        is_maturity = window.get("window_type") in {"maturity", "maturity_baseline"}
        if is_maturity:
            if facts.created_date in dates:
                cutoff = outcome_cutoff(facts, window, snapshot_date)
                metric.add_contact(facts)
                metric.appointments_booked += sum(1 for day in facts.appointment_booked_dates if day <= cutoff)
                metric.shows += sum(1 for day in facts.show_dates if day <= cutoff)
                metric.claimed_sales += sum(1 for day in facts.sale_dates if day <= cutoff)
                if any(day <= cutoff for day in facts.sale_dates):
                    metric.revenue += facts.revenue
                add_breakdown_maturity(breakdown_metrics, facts, window_name, cutoff)
            continue

        if facts.created_date in dates:
            metric.add_contact(facts)
            add_breakdown_contact(breakdown_metrics, facts, window_name)
        metric.appointments_booked += sum(1 for day in facts.appointment_booked_dates if day in dates)
        metric.shows += sum(1 for day in facts.show_dates if day in dates)
        sales_in_window = sum(1 for day in facts.sale_dates if day in dates)
        metric.claimed_sales += sales_in_window
        if sales_in_window:
            metric.revenue += facts.revenue


def outcome_cutoff(facts: ContactFacts, window: dict[str, Any], snapshot_date: str) -> str:
    age_days = window.get("outcome_cutoff_age_days")
    if not age_days or not facts.created_date:
        return snapshot_date
    created = datetime.strptime(facts.created_date, "%Y-%m-%d").date()
    cutoff = created + timedelta(days=int(age_days))
    snapshot = datetime.strptime(snapshot_date, "%Y-%m-%d").date()
    return min(cutoff, snapshot).isoformat()


def add_breakdown_contact(
    breakdown_metrics: dict[tuple[str, str, str, str], Metrics],
    facts: ContactFacts,
    window_name: str,
) -> None:
    attr = facts.attribution
    groups = [
        ("campaign", attr.campaign_id, attr.campaign_name),
        ("adset", attr.adset_id, attr.adset_name),
        ("ad", attr.ad_id, attr.ad_name),
    ]
    for level, group_id, group_name in groups:
        if not group_id and not group_name:
            continue
        key = (level, window_name, group_id or group_name, group_name)
        breakdown_metrics[key].add_contact(facts)


def add_breakdown_maturity(
    breakdown_metrics: dict[tuple[str, str, str, str], Metrics],
    facts: ContactFacts,
    window_name: str,
    cutoff: str,
) -> None:
    attr = facts.attribution
    groups = [
        ("campaign", attr.campaign_id, attr.campaign_name),
        ("adset", attr.adset_id, attr.adset_name),
        ("ad", attr.ad_id, attr.ad_name),
    ]
    for level, group_id, group_name in groups:
        if not group_id and not group_name:
            continue
        key = (level, window_name, group_id or group_name, group_name)
        metric = breakdown_metrics[key]
        metric.add_contact(facts)
        metric.appointments_booked += sum(1 for day in facts.appointment_booked_dates if day <= cutoff)
        metric.shows += sum(1 for day in facts.show_dates if day <= cutoff)
        metric.claimed_sales += sum(1 for day in facts.sale_dates if day <= cutoff)
        if any(day <= cutoff for day in facts.sale_dates):
            metric.revenue += facts.revenue


def compact_breakdowns(breakdown_metrics: dict[tuple[str, str, str, str], Metrics]) -> dict[str, list[dict[str, Any]]]:
    out = {"campaign_metrics": [], "adset_metrics": [], "ad_metrics": []}
    for (level, window_name, group_id, group_name), metrics in sorted(breakdown_metrics.items()):
        row = {
            "window": window_name,
            "id": group_id,
            "name": group_name,
            "metrics": metrics.as_dict(),
        }
        out[f"{level}_metrics"].append(row)
    return out


async def extract(args: argparse.Namespace) -> dict[str, Any]:
    load_env(Path(args.env_file))
    api_key = os.environ["GHL_API_KEY"]
    location_id = os.environ["GHL_LOCATION_ID"]
    snapshot = datetime.strptime(args.snapshot_date, "%Y-%m-%d").date()
    windows = window_dates(args.snapshot_date, args.include_late_audit_windows)
    extract_start = min(datetime.strptime(item["since"], "%Y-%m-%d").date() for item in windows.values()).isoformat()
    event_start = datetime.combine(datetime.strptime(extract_start, "%Y-%m-%d").date(), dt_time.min, tzinfo=SGT)
    event_end = datetime.combine(snapshot + timedelta(days=args.appointment_lookahead_days), dt_time.max, tzinfo=SGT)

    ghl = GhlClient(api_key, location_id, args.min_request_interval)
    try:
        contacts, contact_stats = await fetch_contacts_since(ghl, extract_start, args.max_contact_pages)
        pipelines_by_name, stage_name_by_id, treatment_by_pipeline_id = await fetch_pipelines(ghl)
        calendars, treatment_by_calendar_id = await fetch_calendars(ghl)

        selected_pipeline_ids = [
            str(pipeline["id"])
            for names in TREATMENT_PIPELINES.values()
            for name in names
            for pipeline in [pipelines_by_name.get(name)]
            if pipeline and pipeline.get("id")
        ]
        opportunities: list[dict[str, Any]] = []
        pipeline_fetch_counts: dict[str, int] = {}
        for pipeline_id in sorted(set(selected_pipeline_ids)):
            fetched = await fetch_opportunities_for_pipeline(
                ghl,
                pipeline_id,
                extract_start,
                args.max_pages_per_pipeline,
            )
            pipeline_fetch_counts[pipeline_id] = len(fetched)
            opportunities.extend(fetched)

        selected_calendar_ids = sorted(treatment_by_calendar_id)
        calendar_events = await fetch_calendar_events(ghl, selected_calendar_ids, event_start, event_end)

        opps_by_contact: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for opp in opportunities:
            contact_id = str(opp.get("contactId") or "")
            if contact_id:
                opps_by_contact[contact_id].append(opp)

        events_by_contact: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for event in calendar_events:
            contact_id = str(event.get("contactId") or "")
            if contact_id:
                events_by_contact[contact_id].append(event)

        facts_by_contact: dict[str, ContactFacts] = {}
        for contact in contacts:
            contact_id = str(contact.get("id") or "")
            if not contact_id:
                continue
            attribution = extract_attribution(contact)
            facts_by_contact[contact_id] = ContactFacts(
                contact_id=contact_id,
                created_date=local_day(contact.get("dateAdded")),
                attribution=attribution,
            )

        for contact_id, opps in opps_by_contact.items():
            facts = facts_by_contact.get(contact_id)
            if not facts:
                continue
            for opp in opps:
                opp_attr = extract_opportunity_attribution(opp)
                if opp_attr and should_replace_attribution(facts.attribution, opp_attr):
                    facts.attribution = opp_attr
                pipeline_treatment = treatment_by_pipeline_id.get(str(opp.get("pipelineId") or ""))
                if facts.attribution.treatment == "New / Unmapped" and pipeline_treatment:
                    facts.attribution.treatment = pipeline_treatment
                if not is_claimed_sale(opp, stage_name_by_id):
                    continue
                sale_day = local_day(opp.get("lastStatusChangeAt") or opp.get("updatedAt") or opp.get("createdAt"))
                if sale_day:
                    facts.sale_dates.append(sale_day)
                    facts.revenue += money(opp.get("monetaryValue") or opp.get("value"))

        for contact_id, events in events_by_contact.items():
            facts = facts_by_contact.get(contact_id)
            if not facts:
                continue
            for event in events:
                calendar_treatment = treatment_by_calendar_id.get(str(event.get("_calendarId") or ""))
                if facts.attribution.treatment == "New / Unmapped" and calendar_treatment:
                    facts.attribution.treatment = calendar_treatment
                booked_day = local_day(event.get("dateAdded") or event.get("createdAt") or event.get("startTime"))
                if booked_day:
                    facts.appointment_booked_dates.append(booked_day)
                if status_is_show(event.get("appointmentStatus") or event.get("status")):
                    show_day = local_day(event.get("dateUpdated") or event.get("startTime") or event.get("dateAdded"))
                    if show_day:
                        facts.show_dates.append(show_day)

        metrics_by_treatment: dict[str, dict[str, Metrics]] = defaultdict(lambda: defaultdict(Metrics))
        breakdown_metrics: dict[tuple[str, str, str, str], Metrics] = defaultdict(Metrics)
        for facts in facts_by_contact.values():
            add_activity_metrics(metrics_by_treatment, breakdown_metrics, windows, facts, args.snapshot_date)

        treatment_metrics = {
            treatment: {window: metrics.as_dict() for window, metrics in sorted(window_metrics.items())}
            for treatment, window_metrics in sorted(metrics_by_treatment.items())
        }
        breakdowns = compact_breakdowns(breakdown_metrics)

        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "location_id": location_id,
            "snapshot_date_sgt": args.snapshot_date,
            "status": "joined_live",
            "method": {
                "client": "httpx",
                "contact_extract_start": extract_start,
                "appointment_event_start": event_start.isoformat(),
                "appointment_event_end": event_end.isoformat(),
                "max_contact_pages": args.max_contact_pages,
                "max_pages_per_pipeline": args.max_pages_per_pipeline,
                "min_request_interval_seconds": args.min_request_interval,
                "no_pii_saved": True,
                "attribution_priority": ["lastAttributionSource if Meta", "attributionSource", "pipeline/calendar treatment fallback"],
            },
            "coverage": {
                "contacts": contact_stats,
                "opportunities_fetched": len(opportunities),
                "pipeline_fetch_counts": pipeline_fetch_counts,
                "calendars_available": len(calendars),
                "selected_calendars": len(selected_calendar_ids),
                "calendar_events_fetched": len(calendar_events),
                "contacts_with_facts": len(facts_by_contact),
            },
            "maturity_windows": {
                name: {key: value for key, value in window.items() if key != "dates"}
                for name, window in windows.items()
                if window.get("window_type") in {"maturity", "maturity_baseline"}
            },
            "treatment_metrics": treatment_metrics,
            **breakdowns,
            "data_quality": [
                "GHL contacts are deduplicated by contact_id before aggregation.",
                "Lead/contact counts use contact dateAdded in Asia/Singapore.",
                "Appointment counts use calendar event dateAdded/createdAt fallback.",
                "Claimed sales require positive opportunity value plus won status or Claimed Package stage.",
                "Maturity windows are contact-created cohorts aged to D+3, D+21, D+24, D+30, and optional late audit layers.",
                "Prior-7 maturity baselines use matched-age cutoffs instead of counting older cohorts through the current snapshot.",
                "Mature cost and ROAS joins must use acquisition-cohort Meta spend, not snapshot-day spend.",
                "No names, emails, phone numbers, full contact payloads, or API tokens are saved.",
            ],
        }
    finally:
        await ghl.close()


def write_markdown(data: dict[str, Any], path: Path) -> None:
    lines = [
        "# GHL Attribution Join Extract",
        "",
        f"Generated: {data['generated_at']}",
        f"Snapshot date: {data['snapshot_date_sgt']} Asia/Singapore",
        "",
        "## Coverage",
        "",
        f"- Contacts kept: {data['coverage']['contacts']['contacts_kept']}",
        f"- Opportunities fetched: {data['coverage']['opportunities_fetched']}",
        f"- Selected calendars: {data['coverage']['selected_calendars']}",
        f"- Calendar events fetched: {data['coverage']['calendar_events_fetched']}",
        "- No raw contact PII saved.",
        "",
        "## Treatment Metrics",
        "",
    ]
    for treatment, windows in data["treatment_metrics"].items():
        lines.extend([f"### {treatment}", ""])
        lines.extend(
            [
                "| Window | Contacts | Appointments | Shows | Claimed sales | Revenue | Campaign matched | Adset matched | Ad matched | Unmatched |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for window_name, metrics in windows.items():
            lines.append(
                "| "
                + " | ".join(
                    [
                        window_name,
                        str(metrics["contacts"]),
                        str(metrics["appointments_booked"]),
                        str(metrics["shows"]),
                        str(metrics["claimed_sales"]),
                        f"SGD {metrics['revenue']:,.2f}",
                        str(metrics["matched_campaign_contacts"]),
                        str(metrics["matched_adset_contacts"]),
                        str(metrics["matched_ad_contacts"]),
                        str(metrics["unmatched_contacts"]),
                    ]
                )
                + " |"
            )
        lines.append("")
    lines.extend(["## Data Quality", ""])
    lines.extend(f"- {item}" for item in data["data_quality"])
    path.write_text("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", default="ghl-ads-mcp/.env")
    parser.add_argument("--snapshot-date", required=True)
    parser.add_argument("--max-contact-pages", type=int, default=120)
    parser.add_argument("--max-pages-per-pipeline", type=int, default=40)
    parser.add_argument("--appointment-lookahead-days", type=int, default=90)
    parser.add_argument("--include-late-audit-windows", action="store_true")
    parser.add_argument("--min-request-interval", type=float, default=0.2)
    parser.add_argument("--json-output", required=True)
    parser.add_argument("--md-output", required=True)
    args = parser.parse_args()

    data = asyncio.run(extract(args))
    json_path = Path(args.json_output)
    md_path = Path(args.md_output)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(data, indent=2))
    write_markdown(data, md_path)
    print(json.dumps({"json": str(json_path), "markdown": str(md_path)}, indent=2))


if __name__ == "__main__":
    main()
