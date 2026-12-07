"""The agent's own operational state: processed emails, the approval queue, and per-call metrics.
(Separate from the CRM, which is the business system of record and is only touched through MCP.)"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id TEXT UNIQUE,
  received_at TEXT, processed_at TEXT,
  sender TEXT, subject TEXT, body TEXT,
  extraction_json TEXT, enrichment_json TEXT, decision_json TEXT,
  injection_hits TEXT,
  crm_id INTEGER, sheet_row INTEGER,
  draft_subject TEXT, draft_body TEXT, draft_problems TEXT,
  status TEXT,                -- pending_approval | routed | approved | sent | rejected | failed
  error TEXT,
  processing_s REAL, llm_cost_gbp REAL, providers TEXT, prompt_version TEXT, trace_id TEXT,
  review_opened_at TEXT, decided_at TEXT, review_seconds REAL, edited INTEGER DEFAULT 0,
  final_body TEXT
);
CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER, step TEXT, provider TEXT, model TEXT, ok INTEGER, latency_s REAL,
  input_tokens INTEGER, output_tokens INTEGER, cost_gbp REAL, attempts INTEGER,
  error TEXT, fallback_reason TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | None = None):
        path = path or settings.state_db
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def seen(self, message_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM runs WHERE message_id=?", (message_id,)).fetchone() is not None

    def insert_run(self, **fields: Any) -> int:
        fields = {k: (json.dumps(v, default=str) if isinstance(v, (dict, list)) else v) for k, v in fields.items()}
        cols = ",".join(fields)
        cur = self.db.execute(f"INSERT INTO runs ({cols}) VALUES ({','.join('?' * len(fields))})", tuple(fields.values()))
        self.db.commit()
        return int(cur.lastrowid)

    def update_run(self, run_id: int, **fields: Any) -> None:
        fields = {k: (json.dumps(v, default=str) if isinstance(v, (dict, list)) else v) for k, v in fields.items()}
        sets = ",".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE runs SET {sets} WHERE id=?", (*fields.values(), run_id))
        self.db.commit()

    def add_calls(self, run_id: int, calls: list[dict]) -> None:
        for c in calls:
            self.db.execute(
                "INSERT INTO llm_calls (run_id, step, provider, model, ok, latency_s, input_tokens, output_tokens,"
                " cost_gbp, attempts, error, fallback_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, c["step"], c["provider"], c["model"], int(c["ok"]), c["latency_s"], c["input_tokens"],
                 c["output_tokens"], c["cost_gbp"], c["attempts"], c["error"], c["fallback_reason"]))
        self.db.commit()

    def get(self, run_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()

    def list(self, status: Optional[str] = None, limit: int = 200) -> list[sqlite3.Row]:
        if status:
            return self.db.execute("SELECT * FROM runs WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit)).fetchall()
        return self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self.db.execute(sql, params).fetchall()
