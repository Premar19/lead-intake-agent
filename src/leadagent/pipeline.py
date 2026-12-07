"""The lead-intake workflow.

  email ──► guardrail scan ──► LLM extract (local → hosted fallback) ──► enrich (+CRM dedupe via MCP)
        ──► rules decide qualified/priority/route ──► CRM upsert + note (MCP) ──► Sheet row (MCP)
        ──► LLM draft reply (B2B only) ──► draft checks ──► approval queue (human sends)
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Optional

from . import guardrails
from .config import Settings, settings
from .enrich import enrich, sender_email
from .llm import Router
from .mcp_client import ToolHub
from .prompts import DRAFT_SYSTEM, EXTRACT_SYSTEM, PROMPT_VERSION, SIGNER
from .schemas import Decision, LeadExtraction, ReplyDraft
from .scoring import decide, reconcile_category
from .store import Store, now
from .tracing import Tracer, tracer as default_tracer

DRAFT_CATEGORIES = {"lead_buyer", "publisher"}


@dataclass
class InboundEmail:
    message_id: str
    sender: str
    subject: str
    body: str
    received_at: Optional[str] = None


def extract(router: Router, email: InboundEmail, cfg: Settings = settings) -> tuple[LeadExtraction, list[str]]:
    hits = guardrails.detect_injection(f"{email.subject}\n{email.body}")
    user = guardrails.wrap_untrusted(email.sender, email.subject, email.body)
    x = router.complete("extract", EXTRACT_SYSTEM.format(company=cfg.company_name), user, LeadExtraction)
    return reconcile_category(x, f"{email.subject}\n{email.body}"), hits


def missing_facts(x: LeadExtraction) -> list[str]:
    missing = []
    if x.monthly_volume is None:
        missing.append("monthly lead volume")
    if x.region == "unknown":
        missing.append("which countries they cover")
    if x.category == "lead_buyer" and x.is_regulated is None:
        missing.append("FCA authorisation / licensing status")
    return missing


def draft(router: Router, email: InboundEmail, x: LeadExtraction, d: Decision,
          cfg: Settings = settings) -> ReplyDraft:
    if d.qualified:
        situation = "They are a good fit. Propose a call."
    else:
        situation = ("We only operate in the UK, US and Spain, so politely explain we can't help in their region "
                     "right now and offer to keep their details on file. Do not propose a call.")
    system = DRAFT_SYSTEM.format(company=cfg.company_name, signer=SIGNER,
                                 missing=", ".join(missing_facts(x)) or "nothing")
    user = (f"Situation: {situation}\nWhat they want (summary): {x.summary}\n"
            f"Contact name: {x.contact_name or 'unknown'}\n\n"
            + guardrails.wrap_untrusted(email.sender, email.subject, email.body))
    return router.complete("draft", system, user, ReplyDraft)


class LeadPipeline:
    def __init__(self, router: Router, hub: ToolHub, store: Store, tracer: Tracer = default_tracer,
                 cfg: Settings = settings):
        self.router, self.hub, self.store, self.tracer, self.cfg = router, hub, store, tracer, cfg

    async def process(self, email: InboundEmail) -> dict:
        if self.store.seen(email.message_id):
            return {"skipped": "duplicate", "message_id": email.message_id}

        t0 = time.perf_counter()
        self.router.calls.clear()
        trace = self.tracer.trace("lead-intake", input={"from": email.sender, "subject": email.subject},
                                  metadata={"message_id": email.message_id, "prompt_version": PROMPT_VERSION})
        run_id = self.store.insert_run(message_id=email.message_id, received_at=email.received_at or now(),
                                       sender=email.sender, subject=email.subject, body=email.body,
                                       status="processing", prompt_version=PROMPT_VERSION,
                                       trace_id=getattr(trace, "id", None))
        try:
            result = await self._run(email, run_id, trace)
        except Exception as e:  # failure path: record, surface to a human, never lose the email
            self.store.update_run(run_id, status="failed", error=f"{type(e).__name__}: {e}"[:1000])
            trace.update(output={"error": str(e)[:500]}, level="ERROR")
            result = {"run_id": run_id, "status": "failed", "error": str(e)}
        finally:
            calls = [c.to_dict() for c in self.router.calls]
            for c in self.router.calls:
                self.tracer.generation(trace, c)
            cost = sum(c["cost_gbp"] for c in calls)
            self.store.add_calls(run_id, calls)
            self.store.update_run(run_id, processed_at=now(), processing_s=round(time.perf_counter() - t0, 3),
                                  llm_cost_gbp=cost, providers=sorted({c["provider"] for c in calls if c["ok"]}))
            self.tracer.flush()
        return result

    async def _run(self, email: InboundEmail, run_id: int, trace) -> dict:
        addr = sender_email(email.sender)

        with self.tracer.span(trace, "extract") as s:
            x, hits = await asyncio.to_thread(extract, self.router, email, self.cfg)
            s.update(output=x.model_dump())

        with self.tracer.span(trace, "enrich") as s:
            enr = await asyncio.to_thread(enrich, email.sender, x.company_name, x.region, self.cfg)
            existing = await self.hub.call("crm", "find_lead_by_email", {"email": addr})
            if isinstance(existing, dict):
                enr.existing_crm_lead_id = existing.get("id")
            s.update(output=enr.model_dump())

        d = decide(x, enr, injection_flag=bool(hits))
        trace.update(tags=[x.category, d.priority, "needs_review" if d.needs_human_review else "clean"])

        with self.tracer.span(trace, "crm_write") as s:
            crm = await self.hub.call("crm", "upsert_lead", {"email": addr, "fields": {
                "contact_name": x.contact_name, "company_name": x.company_name, "category": x.category,
                "vertical": x.vertical, "region": x.region, "monthly_volume": x.monthly_volume,
                "budget_gbp": d.budget_gbp, "qualified": d.qualified, "priority": d.priority,
                "route_to": d.route_to, "needs_human_review": d.needs_human_review,
                "status": "new" if d.qualified else "disqualified",
                "enrichment": enr.model_dump(), "source_message_id": email.message_id}})
            await self.hub.call("crm", "add_note", {"lead_id": crm["id"], "body": (
                f"[agent] {x.summary}\nDecision: {'; '.join(d.reasons)}"
                + (f"\nInjection patterns matched: {len(hits)}" if hits else ""))})
            s.update(output=crm)

        with self.tracer.span(trace, "sheet_write") as s:
            sheet = await self.hub.call("sheets", "append_lead_row", {"lead": {
                "email": addr, "company": x.company_name, "contact": x.contact_name, "category": x.category,
                "vertical": x.vertical, "region": x.region, "monthly_volume": x.monthly_volume,
                "budget_gbp": d.budget_gbp, "qualified": d.qualified, "priority": d.priority,
                "route_to": d.route_to, "status": "new", "crm_id": crm["id"], "summary": x.summary}})
            s.update(output=sheet)

        reply, problems, status = None, [], "routed"
        if x.category in DRAFT_CATEGORIES:
            with self.tracer.span(trace, "draft") as s:
                reply = await asyncio.to_thread(draft, self.router, email, x, d, self.cfg)
                problems = guardrails.check_draft(reply.body).problems
                s.update(output={**reply.model_dump(), "problems": problems})
            status = "pending_approval"
            await self.hub.call("crm", "update_lead_status", {"lead_id": crm["id"], "status": "draft_pending"})

        self.store.update_run(
            run_id, extraction_json=x.model_dump(), enrichment_json=enr.model_dump(), decision_json=d.model_dump(),
            injection_hits=hits, crm_id=crm["id"], sheet_row=sheet.get("row"),
            draft_subject=reply.subject if reply else None, draft_body=reply.body if reply else None,
            draft_problems=problems, status=status)
        trace.update(output={"category": x.category, "priority": d.priority, "status": status})
        return {"run_id": run_id, "status": status, "category": x.category, "priority": d.priority,
                "qualified": d.qualified, "crm_id": crm["id"], "needs_review": d.needs_human_review,
                "draft_problems": problems}
