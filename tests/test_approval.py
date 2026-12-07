"""Approval UI: review -> edit -> approve updates the run, CRM and sheet, and records review time."""
import asyncio

from fastapi.testclient import TestClient

from leadagent import approval_app
from leadagent.mcp_client import ToolHub
from leadagent.store import Store


def test_approve_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    store = Store(tmp_path / "state.sqlite")
    monkeypatch.setattr(approval_app, "store", store)
    sent = []
    monkeypatch.setattr(approval_app, "send_reply", lambda *a, **k: sent.append(a) or "outbox")

    async def seed():
        async with ToolHub() as hub:
            crm = await hub.call("crm", "upsert_lead", {"email": "a@b.co.uk", "fields": {"status": "draft_pending"}})
            await hub.call("sheets", "append_lead_row", {"lead": {"email": "a@b.co.uk", "status": "new"}})
            return crm["id"]

    crm_id = asyncio.run(seed())
    run_id = store.insert_run(message_id="<x@y>", sender="A <a@b.co.uk>", subject="Leads", body="hi",
                              status="pending_approval", crm_id=crm_id, draft_subject="Re: Leads",
                              draft_body="Draft text", extraction_json={"category": "lead_buyer"},
                              decision_json={"priority": "high", "reasons": [], "route_to": "sales"})
    c = TestClient(approval_app.app)
    assert c.get("/").status_code == 200
    page = c.get(f"/review/{run_id}")
    assert page.status_code == 200 and "Draft text" in page.text
    r = c.post(f"/review/{run_id}/approve", data={"subject": "Re: Leads", "body": "Edited text"},
               follow_redirects=False)
    assert r.status_code == 303

    run = store.get(run_id)
    assert run["status"] == "sent" and run["edited"] == 1 and run["review_seconds"] is not None
    assert sent and sent[0][0] == "a@b.co.uk"
    assert c.post(f"/review/{run_id}/approve", data={"subject": "s", "body": "b"}).status_code == 409  # no double send

    async def check():
        async with ToolHub() as hub:
            return (await hub.call("crm", "find_lead_by_email", {"email": "a@b.co.uk"}),
                    await hub.call("sheets", "list_rows", {}))

    lead, rows = asyncio.run(check())
    assert lead["status"] == "contacted" and rows[0]["status"] == "contacted"
