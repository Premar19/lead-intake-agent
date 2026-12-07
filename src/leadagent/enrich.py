"""Deterministic enrichment. Network lookups are opt-in and time-boxed so they never block intake."""
from __future__ import annotations

import re
from email.utils import parseaddr
from typing import Optional

import httpx

from .config import Settings, settings
from .schemas import Enrichment

FREE_MAIL = {
    "gmail.com", "googlemail.com", "hotmail.com", "hotmail.co.uk", "outlook.com", "live.com", "live.co.uk",
    "yahoo.com", "yahoo.co.uk", "icloud.com", "me.com", "aol.com", "protonmail.com", "proton.me", "gmx.com",
}


def sender_email(from_header: str) -> str:
    return parseaddr(from_header)[1].strip().lower()


def domain_of(email: str) -> str:
    return email.rsplit("@", 1)[-1] if "@" in email else ""


def _website_title(domain: str, timeout: float = 4.0) -> Optional[str]:
    try:
        r = httpx.get(f"https://{domain}", timeout=timeout, follow_redirects=True,
                      headers={"User-Agent": "lead-intake-agent/0.1"})
        m = re.search(r"<title[^>]*>(.*?)</title>", r.text[:50_000], re.I | re.S)
        return re.sub(r"\s+", " ", m.group(1)).strip()[:200] if m else None
    except Exception:
        return None


def _companies_house(name: str, api_key: str, timeout: float = 4.0) -> tuple[Optional[str], Optional[str]]:
    """UK Companies House public API (free key). Returns (company_number, status) of the best match."""
    try:
        r = httpx.get("https://api.company-information.service.gov.uk/search/companies",
                      params={"q": name, "items_per_page": 1}, auth=(api_key, ""), timeout=timeout)
        items = r.json().get("items") or []
        if items:
            return items[0].get("company_number"), items[0].get("company_status")
    except Exception:
        pass
    return None, None


def enrich(from_header: str, company_name: Optional[str], region: str, cfg: Settings = settings) -> Enrichment:
    email = sender_email(from_header)
    domain = domain_of(email)
    e = Enrichment(domain=domain, free_mail=domain in FREE_MAIL)
    if cfg.enrich_web and domain and not e.free_mail:
        e.website_title = _website_title(domain)
    if cfg.companies_house_api_key and company_name and region == "UK":
        e.companies_house_number, e.companies_house_status = _companies_house(company_name, cfg.companies_house_api_key)
    return e
