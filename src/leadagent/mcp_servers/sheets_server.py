"""MCP server: the team's lead-tracking Google Sheet.

Uses the Google Sheets API through a service account when GOOGLE_SHEETS_SPREADSHEET_ID and
GOOGLE_SERVICE_ACCOUNT_FILE are set (share the sheet with the service account's email).
Otherwise writes to data/leads_sheet.csv so the project runs with zero setup.

Run standalone:   python -m leadagent.mcp_servers.sheets_server
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from mcp.server.mcpserver import MCPServer

from leadagent.config import settings

HEADERS = ["received_at", "email", "company", "contact", "category", "vertical", "region",
           "monthly_volume", "budget_gbp", "qualified", "priority", "route_to", "status", "crm_id", "summary"]


class Backend(Protocol):
    def rows(self) -> list[list[str]]: ...
    def append(self, row: list[str]) -> int: ...
    def set_cell(self, row_number: int, col_number: int, value: str) -> None: ...


class CsvBackend:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(HEADERS)

    def rows(self) -> list[list[str]]:
        with self.path.open(newline="", encoding="utf-8") as f:
            return list(csv.reader(f))

    def append(self, row: list[str]) -> int:
        with self.path.open("a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(row)
        return len(self.rows())

    def set_cell(self, row_number: int, col_number: int, value: str) -> None:
        data = self.rows()
        data[row_number - 1][col_number - 1] = value
        with self.path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(data)


class GoogleSheetsBackend:
    def __init__(self, spreadsheet_id: str, sa_file: str, tab: str = "Leads"):
        import gspread  # optional dependency: pip install gspread

        gc = gspread.service_account(filename=sa_file)
        sh = gc.open_by_key(spreadsheet_id)
        try:
            self.ws = sh.worksheet(tab)
        except gspread.WorksheetNotFound:
            self.ws = sh.add_worksheet(title=tab, rows=1000, cols=len(HEADERS))
        if self.ws.row_values(1) != HEADERS:
            self.ws.update("A1", [HEADERS])

    def rows(self) -> list[list[str]]:
        return self.ws.get_all_values()

    def append(self, row: list[str]) -> int:
        resp = self.ws.append_row(row, value_input_option="RAW")
        rng = resp.get("updates", {}).get("updatedRange", "")  # e.g. Leads!A7:O7
        digits = "".join(ch for ch in rng.split(":")[-1] if ch.isdigit())
        return int(digits) if digits else len(self.rows())

    def set_cell(self, row_number: int, col_number: int, value: str) -> None:
        self.ws.update_cell(row_number, col_number, value)


def _backend() -> Backend:
    if settings.sheets_spreadsheet_id and settings.google_service_account_file:
        return GoogleSheetsBackend(settings.sheets_spreadsheet_id, settings.google_service_account_file)
    return CsvBackend(settings.data_dir / "leads_sheet.csv")


backend = _backend()
mcp = MCPServer(name="sheets", instructions="Tools for the team's lead-tracking spreadsheet.")


def _find(email: str) -> int | None:
    email = email.strip().lower()
    for i, r in enumerate(backend.rows(), start=1):
        if i > 1 and len(r) > 1 and r[1].strip().lower() == email:
            return i
    return None


@mcp.tool()
def append_lead_row(lead: dict) -> dict:
    """Add a lead to the tracking sheet (or update its row if the email is already there).

    `lead` keys: email, company, contact, category, vertical, region, monthly_volume, budget_gbp,
    qualified, priority, route_to, status, crm_id, summary.
    """
    lead = {**lead, "received_at": lead.get("received_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")}
    row = ["" if lead.get(h) is None else str(lead.get(h)) for h in HEADERS]
    existing = _find(lead.get("email", ""))
    if existing:
        for col, value in enumerate(row, start=1):
            if value:
                backend.set_cell(existing, col, value)
        return {"row": existing, "created": False}
    return {"row": backend.append(row), "created": True}


@mcp.tool()
def update_row_status(email: str, status: str) -> dict:
    """Set the status column for the row whose email matches."""
    row = _find(email)
    if row is None:
        return {"updated": False}
    backend.set_cell(row, HEADERS.index("status") + 1, status)
    return {"updated": True, "row": row}


@mcp.tool()
def list_rows(limit: int = 100) -> list[dict]:
    """Return the most recent rows as dicts."""
    data = backend.rows()[1:]
    return [dict(zip(HEADERS, r)) for r in data[-limit:]]


if __name__ == "__main__":
    mcp.run("stdio")
