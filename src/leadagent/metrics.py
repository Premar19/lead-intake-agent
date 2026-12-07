"""Operational report: minutes saved per lead and cost per lead, from what was actually recorded.

minutes saved per lead = measured manual baseline - measured human time with the agent
  - human time for a drafted lead = seconds between opening the review page and approving/rejecting it
  - human time for a routed lead (no draft) = ROUTED_REVIEW_MINUTES (a glance at the sheet; default 0.5)
cost per lead = recorded LLM cost (local GPU-time + hosted tokens) / leads processed
"""
from __future__ import annotations

import os
import statistics

from .config import Settings, settings
from .store import Store


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def report(store: Store, cfg: Settings = settings) -> dict:
    routed_min = float(os.getenv("ROUTED_REVIEW_MINUTES", "0.5"))
    runs = store.rows("SELECT * FROM runs WHERE status != 'processing'")
    calls = store.rows("SELECT * FROM llm_calls")
    n = len(runs)
    if not n:
        return {"leads_processed": 0}

    reviewed = [r["review_seconds"] / 60 for r in runs if r["review_seconds"] is not None]
    human_minutes = []
    for r in runs:
        if r["review_seconds"] is not None:
            human_minutes.append(r["review_seconds"] / 60)
        elif r["status"] == "routed":
            human_minutes.append(routed_min)
    decided = [r for r in runs if r["status"] in ("sent", "rejected", "approved")]
    sent = [r for r in runs if r["status"] == "sent"]
    total_cost = sum((r["llm_cost_gbp"] or 0) for r in runs)
    proc = [r["processing_s"] or 0 for r in runs]
    ok_calls = [c for c in calls if c["ok"]]
    hosted = [c for c in ok_calls if c["provider"] == "hosted"]

    avg_human = statistics.mean(human_minutes) if human_minutes else None
    return {
        "leads_processed": n,
        "by_status": {s: sum(1 for r in runs if r["status"] == s) for s in sorted({r["status"] for r in runs})},
        "manual_baseline_min_per_lead": cfg.manual_minutes_per_lead,
        "avg_human_min_per_lead_with_agent": round(avg_human, 2) if avg_human is not None else None,
        "minutes_saved_per_lead": round(cfg.manual_minutes_per_lead - avg_human, 2) if avg_human is not None else None,
        "leads_with_measured_human_time": len(human_minutes),
        "drafts_reviewed": len(reviewed),
        "draft_approval_rate": round(len(sent) / len(decided), 3) if decided else None,
        "drafts_edited_before_send": sum(1 for r in sent if r["edited"]),
        "cost_per_lead_gbp": round(total_cost / n, 5),
        "total_llm_cost_gbp": round(total_cost, 4),
        "hosted_fallback_rate": round(len(hosted) / len(ok_calls), 3) if ok_calls else 0.0,
        "processing_s_p50": round(_pct(proc, 0.5), 2),
        "processing_s_p95": round(_pct(proc, 0.95), 2),
        "failed": sum(1 for r in runs if r["status"] == "failed"),
        "flagged_for_injection": sum(1 for r in runs if r["injection_hits"] not in (None, "[]")),
    }
