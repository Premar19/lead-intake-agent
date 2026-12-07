"""Human-in-the-loop approval UI. Nothing is sent until a person clicks Approve.

Run: leadagent approve-ui   (binds to 127.0.0.1:8000; put it behind your SSO/VPN if deployed)
Review time is measured server-side (first open -> decision) and feeds the minutes-saved metric.
"""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from jinja2 import Environment

from .enrich import sender_email
from .mcp_client import ToolHub
from .metrics import report
from .sender import send_reply
from .store import Store, now
from .tracing import tracer

MAX_REVIEW_SECONDS = 30 * 60  # cap idle tabs so one forgotten page doesn't distort the metric

app = FastAPI(title="Lead intake approvals")
store = Store()
env = Environment(autoescape=True)

BASE = """<!doctype html><html><head><meta charset="utf-8"><title>Lead approvals</title>
<style>
body{font:14px/1.5 system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#1d1d1f}
table{border-collapse:collapse;width:100%}td,th{padding:6px 8px;border-bottom:1px solid #e5e5e5;text-align:left;vertical-align:top}
.pill{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:#eee}
.high{background:#ffe1e1}.medium{background:#fff3cd}.low{background:#e7f1ff}.warn{background:#ffd6a5}
pre{white-space:pre-wrap;background:#f6f6f6;padding:10px;border-radius:6px}
textarea,input[type=text]{width:100%;font:inherit;padding:6px}textarea{height:230px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:20px}button{padding:8px 16px;font:inherit;cursor:pointer}
.kpis{display:flex;gap:16px;flex-wrap:wrap}.kpi{background:#f6f6f6;padding:10px 14px;border-radius:8px}
.kpi b{display:block;font-size:20px}
</style></head><body>{{ content|safe }}</body></html>"""

QUEUE = """<h1>Lead approvals</h1>
<div class="kpis">
 <div class="kpi"><b>{{ m.leads_processed }}</b>leads processed</div>
 <div class="kpi"><b>{{ m.minutes_saved_per_lead if m.minutes_saved_per_lead is not none else '–' }}</b>min saved / lead</div>
 <div class="kpi"><b>£{{ '%.4f'|format(m.cost_per_lead_gbp or 0) }}</b>LLM cost / lead</div>
 <div class="kpi"><b>{{ ((m.hosted_fallback_rate or 0) * 100)|round(1) }}%</b>hosted fallback</div>
 <div class="kpi"><b>{{ m.by_status.get('pending_approval', 0) if m.by_status else 0 }}</b>awaiting approval</div>
</div>
<h2>Queue</h2><table><tr><th>#</th><th>From</th><th>Subject</th><th>Category</th><th>Priority</th><th>Status</th></tr>
{% for r in rows %}<tr>
 <td><a href="/review/{{ r.id }}">{{ r.id }}</a></td><td>{{ r.sender }}</td><td>{{ r.subject }}</td>
 <td>{{ r.x.category }}</td><td><span class="pill {{ r.d.priority }}">{{ r.d.priority }}</span>
 {% if r.d.needs_human_review %}<span class="pill warn">check: injection</span>{% endif %}</td>
 <td>{{ r.status }}</td></tr>{% endfor %}</table>"""

REVIEW = """<p><a href="/">← queue</a></p><h2>#{{ r.id }} · {{ r.subject }}</h2>
{% if d.needs_human_review %}<p class="pill warn">This email contains text aimed at an AI system. The agent ignored it; read carefully before replying.</p>{% endif %}
{% if problems %}<p class="pill warn">Draft check: {{ problems|join(', ') }}</p>{% endif %}
<div class="grid"><div>
<h3>Inbound</h3><p><b>{{ r.sender }}</b></p><pre>{{ r.body }}</pre>
<h3>What the agent understood</h3><table>
{% for k in ['category','vertical','region','monthly_volume','company_name','contact_name','is_regulated','summary'] %}
<tr><th>{{ k }}</th><td>{{ x.get(k) }}</td></tr>{% endfor %}
<tr><th>priority</th><td><span class="pill {{ d.priority }}">{{ d.priority }}</span> → {{ d.route_to }}</td></tr>
<tr><th>why</th><td>{{ d.reasons|join('; ') }}</td></tr></table>
</div><div>
{% if r.status == 'pending_approval' %}
<h3>Draft reply</h3>
<form method="post" action="/review/{{ r.id }}/approve">
<input type="text" name="subject" value="{{ r.draft_subject }}"><br><br>
<textarea name="body">{{ r.draft_body }}</textarea><br><br>
<button type="submit">Approve &amp; send</button></form>
<form method="post" action="/review/{{ r.id }}/reject" style="margin-top:12px">
<input type="text" name="reason" placeholder="Reason for rejecting (optional)">
<button type="submit">Reject</button></form>
{% else %}<h3>Status: {{ r.status }}</h3>{% if r.final_body %}<pre>{{ r.final_body }}</pre>{% endif %}
{% if r.error %}<pre>{{ r.error }}</pre>{% endif %}{% endif %}
</div></div>"""


def _render(tpl: str, **ctx) -> HTMLResponse:
    content = env.from_string(tpl).render(**ctx)
    return HTMLResponse(env.from_string(BASE).render(content=content))


def _view(row) -> dict:
    d = dict(row)
    d["x"] = json.loads(row["extraction_json"] or "{}")
    d["d"] = json.loads(row["decision_json"] or "{}")
    return d


def _review_seconds(row) -> float | None:
    if not row["review_opened_at"]:
        return None
    secs = (datetime.fromisoformat(now()) - datetime.fromisoformat(row["review_opened_at"])).total_seconds()
    return round(min(max(secs, 0), MAX_REVIEW_SECONDS), 1)


@app.get("/", response_class=HTMLResponse)
def queue():
    rows = [_view(r) for r in store.list()]
    rows.sort(key=lambda r: (r["status"] != "pending_approval", {"high": 0, "medium": 1, "low": 2}.get(r["d"].get("priority"), 3)))
    m = report(store)
    m.setdefault("by_status", {})
    return _render(QUEUE, rows=rows, m=m)


@app.get("/review/{run_id}", response_class=HTMLResponse)
def review(run_id: int):
    row = store.get(run_id)
    if not row:
        raise HTTPException(404)
    if row["status"] == "pending_approval" and not row["review_opened_at"]:
        store.update_run(run_id, review_opened_at=now())
        row = store.get(run_id)
    v = _view(row)
    return _render(REVIEW, r=v, x=v["x"], d=v["d"], problems=json.loads(row["draft_problems"] or "[]"))


@app.post("/review/{run_id}/approve")
async def approve(run_id: int, subject: str = Form(...), body: str = Form(...)):
    row = store.get(run_id)
    if not row or row["status"] != "pending_approval":
        raise HTTPException(409, "not pending approval")
    to = sender_email(row["sender"])
    channel = send_reply(to, subject, body, row["message_id"])
    edited = int(body.strip() != (row["draft_body"] or "").strip())
    store.update_run(run_id, status="sent", decided_at=now(), review_seconds=_review_seconds(row),
                     edited=edited, final_body=body)
    async with ToolHub() as hub:
        await hub.call("crm", "update_lead_status", {"lead_id": row["crm_id"], "status": "contacted"})
        await hub.call("crm", "add_note", {"lead_id": row["crm_id"],
                                            "body": f"[human] Reply approved and sent via {channel}. Edited: {bool(edited)}"})
        await hub.call("sheets", "update_row_status", {"email": to, "status": "contacted"})
    _score(row, approved=1.0, edited=edited)
    return RedirectResponse("/", status_code=303)


@app.post("/review/{run_id}/reject")
async def reject(run_id: int, reason: str = Form("")):
    row = store.get(run_id)
    if not row or row["status"] != "pending_approval":
        raise HTTPException(409, "not pending approval")
    store.update_run(run_id, status="rejected", decided_at=now(), review_seconds=_review_seconds(row))
    async with ToolHub() as hub:
        await hub.call("crm", "add_note", {"lead_id": row["crm_id"], "body": f"[human] Draft rejected. {reason}"[:2000]})
    _score(row, approved=0.0, edited=0, comment=reason)
    return RedirectResponse("/", status_code=303)


@app.get("/metrics")
def metrics():
    return JSONResponse(report(store))


def _score(row, approved: float, edited: int, comment: str | None = None) -> None:
    if row["trace_id"] and tracer.enabled:
        class _T:  # minimal handle for Tracer.score
            id = row["trace_id"]
        tracer.score(_T, "human_approved", approved, comment)
        tracer.score(_T, "human_edited", float(edited))
        tracer.flush()
