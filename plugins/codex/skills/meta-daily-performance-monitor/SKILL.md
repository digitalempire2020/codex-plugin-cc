---
name: meta-daily-performance-monitor
description: Generate and validate lag-aware Meta Ads + GHL daily performance reports from saved safe extracts
user-invocable: false
---

# Meta Daily Performance Monitor

This skill folder parks the safe, deterministic code and fixtures for the lag-aware daily Meta/GHL report maturity model.

Included assets:
- `scripts/extract_ghl_attribution_join.py`: PII-minimal GHL attribution aggregation with D0, D+3, D+21, D+24, D+30, and optional D+45/D+60 maturity windows.
- `scripts/run_daily_report_from_extracts.py`: deterministic report assembly from saved Meta/GHL extracts.
- `scripts/evaluate_daily_report.py`: evaluator guardrails for daily report output.
- `scripts/test_lag_aware_maturity.py`: focused regression coverage for the lag-aware maturity contract.
- `fixtures/*.json`: synthetic/minimal validation fixtures required by the regression tests.

Excluded assets:
- No raw Meta or GHL API payloads.
- No live daily report outputs.
- No caches, audit dumps, API tokens, names, emails, phone numbers, or full contact payloads.

Validation:

```bash
python3 plugins/codex/skills/meta-daily-performance-monitor/scripts/test_lag_aware_maturity.py
python3 -m py_compile \
  plugins/codex/skills/meta-daily-performance-monitor/scripts/extract_ghl_attribution_join.py \
  plugins/codex/skills/meta-daily-performance-monitor/scripts/run_daily_report_from_extracts.py \
  plugins/codex/skills/meta-daily-performance-monitor/scripts/evaluate_daily_report.py
```
