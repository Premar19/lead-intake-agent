"""Integration test: real MCP servers (spawned over stdio) + real pipeline, with a scripted model."""
import asyncio
import csv

from leadagent.llm import CallRecord, Router
from leadagent.mcp_client import ToolHub
from leadagent.pipeline import InboundEmail, LeadPipeline
from leadagent.schemas import LeadExtraction, ReplyDraft
from leadagent.store import Store
from leadagent.tracing import Tracer


class Scripted:
    name, model = "local", "scripted"

    def __init__(self, extraction: LeadExtraction):
        self.extraction = extraction

    def complete(self, system, user, schema, step=""):
        out = self.extraction if schema is LeadExtraction else ReplyDraft(
            subject="Re: leads", body="Thanks Sarah - would a 20-minute call on Tuesday suit?")
        return out, CallRecord(step=step, provider="local", model=self.model, ok=True, latency_s=0.5,
                               input_tokens=500, output_tokens=80, cost_gbp=0.00001)


def test_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))  # inherited by the MCP server subprocesses
    x = LeadExtraction(category="lead_buyer", vertical="personal_loans", region="UK", volume_amount=2500,
                       volume_period="month", company_name="Northbridge Lending", contact_name="Sarah Okafor",
                       summary="Wants 2,500 UK personal loan leads a month.", suspicious_instructions=False)
    store = Store(tmp_path / "state.sqlite")
    email = InboundEmail("<m1@test>", "Sarah Okafor <Sarah@northbridgelending.co.uk>", "Buying leads", "body")

    async def go():
        async with ToolHub() as hub:
            pipe = LeadPipeline(Router(local=Scripted(x)), hub, store, tracer=Tracer())
            first = await pipe.process(email)
            again = await pipe.process(email)
            lead = await hub.call("crm", "find_lead_by_email", {"email": "sarah@northbridgelending.co.uk"})
            return first, again, lead

    first, again, lead = asyncio.run(go())
    assert first["status"] == "pending_approval" and first["priority"] == "high"
    assert again == {"skipped": "duplicate", "message_id": "<m1@test>"}
    assert lead["priority"] == "high" and lead["status"] == "draft_pending" and lead["monthly_volume"] == 2500

    run = store.get(first["run_id"])
    assert run["draft_body"].startswith("Thanks Sarah") and run["llm_cost_gbp"] > 0
    rows = list(csv.DictReader((tmp_path / "leads_sheet.csv").open(encoding="utf-8")))
    assert rows[0]["email"] == "sarah@northbridgelending.co.uk" and rows[0]["priority"] == "high"


def test_spam_is_routed_without_draft(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    x = LeadExtraction(category="spam", vertical="none", region="unknown", summary="Phishing.",
                       suspicious_instructions=False)
    store = Store(tmp_path / "state.sqlite")

    async def go():
        async with ToolHub() as hub:
            return await LeadPipeline(Router(local=Scripted(x)), hub, store, tracer=Tracer()).process(
                InboundEmail("<m2@test>", "x@phish.biz", "Mailbox full", "click here"))

    res = asyncio.run(go())
    assert res["status"] == "routed" and not res["qualified"]
    assert store.get(res["run_id"])["draft_body"] is None
