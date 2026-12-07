"""MCP server: a small Postgres/SQLite "CRM".

Run standalone:   python -m leadagent.mcp_servers.crm_server
Any MCP host (Claude Desktop, the lead agent, another harness) can use these tools.
Set CRM_DATABASE_URL=postgresql+psycopg://user:pass@host/db for Postgres; defaults to SQLite.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import (Boolean, Column, DateTime, Float, ForeignKey, Integer, MetaData, String, Table, Text,
                        create_engine, insert, select, update)

from leadagent.config import settings

ALLOWED_STATUSES = {"new", "draft_pending", "contacted", "qualified", "disqualified", "closed_won", "closed_lost"}

metadata = MetaData()
leads = Table(
    "leads", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("email", String(320), unique=True, nullable=False, index=True),
    Column("contact_name", String(200)),
    Column("company_name", String(200)),
    Column("category", String(40)),
    Column("vertical", String(40)),
    Column("region", String(20)),
    Column("monthly_volume", Integer),
    Column("budget_gbp", Float),
    Column("qualified", Boolean),
    Column("priority", String(10)),
    Column("route_to", String(40)),
    Column("status", String(30), default="new"),
    Column("needs_human_review", Boolean, default=False),
    Column("enrichment_json", Text),
    Column("source_message_id", String(300)),
    Column("created_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
)
notes = Table(
    "lead_notes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("lead_id", Integer, ForeignKey("leads.id"), nullable=False),
    Column("body", Text, nullable=False),
    Column("created_at", DateTime(timezone=True)),
)

settings.data_dir.mkdir(parents=True, exist_ok=True)
engine = create_engine(settings.crm_url, future=True)
metadata.create_all(engine)

LEAD_FIELDS = {c.name for c in leads.columns} - {"id", "created_at", "updated_at"}

mcp = MCPServer(name="crm", instructions="Tools for reading and writing sales leads in the company CRM.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _row(r: Any) -> dict:
    d = dict(r._mapping)
    for k, v in d.items():
        if isinstance(v, datetime):
            d[k] = v.isoformat()
    return d


@mcp.tool()
def upsert_lead(email: str, fields: dict) -> dict:
    """Create the lead, or update it if a lead with this email already exists. Returns {id, created}.

    `fields` may contain: contact_name, company_name, category, vertical, region, monthly_volume,
    budget_gbp, qualified, priority, route_to, status, needs_human_review, enrichment, source_message_id.
    """
    email = email.strip().lower()
    clean = {k: v for k, v in fields.items() if k in LEAD_FIELDS}
    if "enrichment" in fields:
        clean["enrichment_json"] = json.dumps(fields["enrichment"], default=str)
    if "status" in clean and clean["status"] not in ALLOWED_STATUSES:
        raise ToolError(f"status must be one of {sorted(ALLOWED_STATUSES)}")
    with engine.begin() as conn:
        existing = conn.execute(select(leads.c.id).where(leads.c.email == email)).first()
        if existing:
            conn.execute(update(leads).where(leads.c.id == existing.id).values(**clean, updated_at=_now()))
            return {"id": existing.id, "created": False}
        res = conn.execute(insert(leads).values(email=email, status=clean.pop("status", "new"), **clean,
                                                created_at=_now(), updated_at=_now()))
        return {"id": res.inserted_primary_key[0], "created": True}


@mcp.tool()
def find_lead_by_email(email: str) -> Optional[dict]:
    """Return the lead with this email address, or null if none exists."""
    with engine.connect() as conn:
        r = conn.execute(select(leads).where(leads.c.email == email.strip().lower())).first()
        return _row(r) if r else None


@mcp.tool()
def update_lead_status(lead_id: int, status: str) -> dict:
    """Set a lead's pipeline status (new, draft_pending, contacted, qualified, disqualified, closed_won, closed_lost)."""
    if status not in ALLOWED_STATUSES:
        raise ToolError(f"status must be one of {sorted(ALLOWED_STATUSES)}")
    with engine.begin() as conn:
        n = conn.execute(update(leads).where(leads.c.id == lead_id).values(status=status, updated_at=_now())).rowcount
    return {"updated": n == 1}


@mcp.tool()
def add_note(lead_id: int, body: str) -> dict:
    """Append a free-text note to a lead's activity history."""
    with engine.begin() as conn:
        res = conn.execute(insert(notes).values(lead_id=lead_id, body=body[:5000], created_at=_now()))
    return {"note_id": res.inserted_primary_key[0]}


@mcp.tool()
def list_leads(status: Optional[str] = None, priority: Optional[str] = None, limit: int = 50) -> list[dict]:
    """List recent leads, optionally filtered by status and/or priority."""
    q = select(leads).order_by(leads.c.id.desc()).limit(min(limit, 500))
    if status:
        q = q.where(leads.c.status == status)
    if priority:
        q = q.where(leads.c.priority == priority)
    with engine.connect() as conn:
        return [_row(r) for r in conn.execute(q)]


if __name__ == "__main__":
    mcp.run("stdio")
