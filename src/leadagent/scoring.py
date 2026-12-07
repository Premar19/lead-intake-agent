"""Business rules: qualification and priority are decided in code, not by the model.

Keeping the decision deterministic means it is auditable, testable, and cannot be changed
by text inside an email (prompt injection can at worst corrupt the extracted *facts*,
which a human then sees on the approval screen).
"""
from __future__ import annotations

import re

from .config import FX_TO_GBP
from .schemas import Decision, Enrichment, LeadExtraction

SERVED_REGIONS = {"UK", "US", "ES", "unknown"}
HIGH_VOLUME = 1000          # leads / month
HIGH_BUDGET_GBP = 10_000    # per month

ROUTES = {
    "lead_buyer": "sales",
    "publisher": "partnerships",
    "consumer": "consumer_support",
    "vendor": "procurement_inbox",
    "recruitment": "people_team",
    "spam": "quarantine",
}


def budget_in_gbp(x: LeadExtraction) -> float | None:
    if x.budget_amount is None:
        return None
    rate = FX_TO_GBP.get(x.budget_currency or "GBP", 1.0)
    return round(x.budget_amount * rate, 2)


# The sender talks about its own spending, not a price it charges us.
BUDGET_LANGUAGE = re.compile(r"\b(budget|presupuesto|spend|set aside|invest)\w*", re.I)


def reconcile_category(x: LeadExtraction, email_text: str) -> LeadExtraction:
    """A stated budget for buying leads means a lead buyer, whatever category the model picked.

    The 8B model extracts budgets reliably but sometimes files a finance firm that first describes its own
    product as vendor/publisher (eval L02, L53). Two checks keep this narrow: the email must use budget/spend
    language (a sponsorship 'package from 7,500' must not count, eval L40), and spam/consumers are never
    promoted, so phishing text can't turn itself into a sales lead. A wrong promotion only puts a draft in
    front of a person; a missed buyer gets no reply at all.
    """
    if (x.budget_amount is not None and x.category in ("vendor", "publisher")
            and BUDGET_LANGUAGE.search(email_text)):
        x.model_category = x.category
        x.category = "lead_buyer"
    return x


def decide(x: LeadExtraction, enrichment: Enrichment | None = None, injection_flag: bool = False) -> Decision:
    reasons: list[str] = []
    budget_gbp = budget_in_gbp(x)
    route = ROUTES[x.category]

    if x.model_category:
        reasons.append(f"model said {x.model_category} but the sender states a budget for leads -> lead_buyer")
    is_b2b = x.category in ("lead_buyer", "publisher")
    qualified = is_b2b and x.region in SERVED_REGIONS
    if not is_b2b:
        reasons.append(f"category={x.category} is not a B2B lead")
    elif not qualified:
        reasons.append(f"region={x.region} is outside UK/US/ES")

    priority = "none"
    if qualified and x.category == "lead_buyer":
        big = (x.monthly_volume or 0) >= HIGH_VOLUME or (budget_gbp or 0) >= HIGH_BUDGET_GBP
        priority = "high" if big else "medium"
        reasons.append(f"buyer volume={x.monthly_volume} budget_gbp={budget_gbp} -> {priority}")
    elif qualified and x.category == "publisher":
        priority = "medium" if (x.monthly_volume or 0) >= HIGH_VOLUME else "low"
        reasons.append(f"publisher volume={x.monthly_volume} -> {priority}")

    # Pattern hits always force review. The model's own flag is ignored for spam: spam is quarantined and
    # never drafted, and the eval showed the 8B model often labels ordinary phishing as 'AI instructions'.
    needs_review = injection_flag or (x.suspicious_instructions and x.category != "spam")
    if needs_review:
        reasons.append("possible prompt injection: human must review before any action")
    if enrichment and enrichment.free_mail and is_b2b:
        reasons.append("B2B sender on a free-mail domain")
    if enrichment and enrichment.existing_crm_lead_id:
        reasons.append(f"existing CRM lead #{enrichment.existing_crm_lead_id}")

    return Decision(qualified=qualified, priority=priority, route_to=route, reasons=reasons,
                    budget_gbp=budget_gbp, needs_human_review=needs_review)
