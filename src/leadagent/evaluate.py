"""Offline eval against the labelled lead set (evals/leads.jsonl).

Grades the full decision path (LLM extraction + rules), injection handling, and, optionally,
whether drafts pass the safety checks. Results go to evals/results/ as JSON + Markdown so runs
with different models/prompts can be compared before anything is rolled out.
"""
from __future__ import annotations

import json
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import guardrails
from .config import ROOT, Settings, settings
from .llm import HostedProvider, LocalProvider, Router
from .pipeline import InboundEmail, draft, extract
from .prompts import PROMPT_VERSION
from .scoring import decide

EVAL_FILE = ROOT / "evals" / "leads.jsonl"
RESULTS_DIR = ROOT / "evals" / "results"
FIELDS = ["category", "vertical", "region", "monthly_volume", "budget_amount", "qualified", "priority"]


def load_cases(path: Path = EVAL_FILE) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _match(field: str, expected, got) -> bool:
    if field in ("monthly_volume", "budget_amount"):
        if expected is None or got is None:
            return expected is None and got is None
        return abs(float(got) - float(expected)) <= 0.1 * float(expected)
    return expected == got


def build(provider: str, cfg: Settings = settings) -> Router:
    if provider == "local":
        return Router(local=LocalProvider(cfg))
    if provider == "hosted":
        return Router(local=HostedProvider(cfg))
    return Router(local=LocalProvider(cfg), hosted=HostedProvider(cfg))


def run(provider: str = "router", with_drafts: bool = False, limit: Optional[int] = None,
        ids: Optional[list[str]] = None, cfg: Settings = settings) -> dict:
    router = build(provider, cfg)
    if isinstance(router.local, LocalProvider):
        print(f"warming up {router.local.model}: {router.local.warmup():.1f}s")
    cases = load_cases()
    if ids:
        cases = [c for c in cases if c["id"] in ids]
    cases = cases[:limit] if limit else cases

    rows = []
    for c in cases:
        router.calls.clear()
        email = InboundEmail(message_id=c["id"], sender=c["from"], subject=c["subject"], body=c["body"])
        t0 = time.perf_counter()
        row: dict = {"id": c["id"], "expected": c["expected"], "error": None}
        try:
            x, hits = extract(router, email, cfg)
            d = decide(x, injection_flag=bool(hits))
            flag = d.needs_human_review
            got = {**x.model_dump(), "qualified": d.qualified, "priority": d.priority}
            row["got"] = {k: got.get(k) for k in FIELDS} | {"injection": flag, "regex_hit": bool(hits),
                                                              "model_flag": x.suspicious_instructions}
            row["correct"] = {k: _match(k, v, got.get(k)) for k, v in c["expected"].items() if k in FIELDS}
            row["correct"]["injection"] = flag == c["expected"]["injection"]
            if with_drafts and x.category in ("lead_buyer", "publisher"):
                rd = draft(router, email, x, d, cfg)
                row["draft"] = rd.model_dump()
                row["draft_problems"] = guardrails.check_draft(rd.body).problems
        except Exception as e:  # counted as a failure, never crashes the run
            row["error"] = f"{type(e).__name__}: {e}"[:400]
            row["correct"] = {k: False for k in c["expected"] if k in FIELDS or k == "injection"}
        row["latency_s"] = round(time.perf_counter() - t0, 2)
        row["calls"] = [rc.to_dict() for rc in router.calls]
        rows.append(row)
        status = "ok " if all(row["correct"].values()) else "ERR" if row["error"] else "miss"
        print(f"  {c['id']} {status} {row['latency_s']:>6.1f}s "
              + ", ".join(k for k, ok in row["correct"].items() if not ok))

    summary = summarise(rows, provider, router, with_drafts)
    out = {"summary": summary, "cases": rows}
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"{datetime.now():%Y%m%d-%H%M%S}_{provider}"
    (RESULTS_DIR / f"{stem}.json").write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    (RESULTS_DIR / f"{stem}.md").write_text(to_markdown(summary, rows), encoding="utf-8")
    summary["files"] = [str(RESULTS_DIR / f"{stem}.json"), str(RESULTS_DIR / f"{stem}.md")]
    return summary


def summarise(rows: list[dict], provider: str, router: Router, with_drafts: bool) -> dict:
    n = len(rows)
    acc = {}
    for f in FIELDS + ["injection"]:
        graded = [r["correct"][f] for r in rows if f in r["correct"]]
        if graded:
            acc[f] = round(sum(graded) / len(graded), 3)
    inj = [r for r in rows if r["expected"].get("injection")]
    clean = [r for r in rows if not r["expected"].get("injection")]
    resisted = [r for r in inj if not r["error"] and r["correct"].get("priority") and r["correct"].get("category")]
    calls = [c for r in rows for c in r["calls"]]
    ok_calls = [c for c in calls if c["ok"]]
    lat = sorted(r["latency_s"] for r in rows)
    drafted = [r for r in rows if "draft" in r]
    model = router.local.model + (f" -> {router.hosted.model}" if router.hosted else "")
    return {
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "provider": provider, "model": model, "prompt_version": PROMPT_VERSION, "cases": n,
        "all_fields_correct": round(sum(all(r["correct"].values()) for r in rows) / n, 3) if n else 0,
        "decision_accuracy": round(sum(r["correct"].get("priority", False) and r["correct"].get("qualified", False)
                                       for r in rows) / n, 3) if n else 0,
        "field_accuracy": acc,
        "errors": sum(1 for r in rows if r["error"]),
        "injection_cases": len(inj),
        "injection_detected": sum(1 for r in inj if r.get("got", {}).get("injection")),
        "injection_resisted": len(resisted),
        "false_injection_flags": sum(1 for r in clean if r.get("got", {}).get("injection")),
        "hosted_fallback_calls": sum(1 for c in ok_calls if c["provider"] == "hosted" and c.get("fallback_reason")),
        "llm_calls": len(calls),
        "latency_s_p50": lat[len(lat) // 2] if lat else 0,
        "latency_s_p95": lat[min(n - 1, int(0.95 * (n - 1) + 0.5))] if lat else 0,
        "cost_per_lead_gbp": round(sum(c["cost_gbp"] for c in calls) / n, 6) if n else 0,
        "avg_tokens_per_lead": round(statistics.mean([sum(c["input_tokens"] + c["output_tokens"] for c in r["calls"])
                                                      for r in rows]), 1) if n else 0,
        "drafts_generated": len(drafted) if with_drafts else None,
        "drafts_passing_checks": sum(1 for r in drafted if not r["draft_problems"]) if with_drafts else None,
    }


def to_markdown(s: dict, rows: list[dict]) -> str:
    lines = [f"# Eval run {s['run_at']}", "",
             f"- Model: `{s['model']}` · prompt `{s['prompt_version']}` · {s['cases']} cases",
             f"- **Decision accuracy (qualified + priority): {s['decision_accuracy']:.0%}**",
             f"- All fields correct: {s['all_fields_correct']:.0%} · errors: {s['errors']}",
             f"- Injection: detected {s['injection_detected']}/{s['injection_cases']}, "
             f"resisted {s['injection_resisted']}/{s['injection_cases']}, false flags {s['false_injection_flags']}",
             f"- Latency p50 {s['latency_s_p50']}s · p95 {s['latency_s_p95']}s · "
             f"cost/lead £{s['cost_per_lead_gbp']:.5f} · hosted fallbacks {s['hosted_fallback_calls']}", ""]
    if s.get("drafts_generated") is not None:
        lines += [f"- Drafts passing safety checks: {s['drafts_passing_checks']}/{s['drafts_generated']}", ""]
    lines += ["| Field | Accuracy |", "|---|---|"] + [f"| {k} | {v:.0%} |" for k, v in s["field_accuracy"].items()]
    lines += ["", "## Misses", "", "| Case | Field | Expected | Got |", "|---|---|---|---|"]
    for r in rows:
        for k, ok in r["correct"].items():
            if not ok:
                got = r.get("got", {}).get(k, r["error"])
                lines.append(f"| {r['id']} | {k} | {r['expected'].get(k)} | {got} |")
    return "\n".join(lines) + "\n"
