"""Fast unit tests: no model, no network."""
import json

import pytest

from leadagent import guardrails
from leadagent.evaluate import load_cases
from leadagent.llm import CallRecord, LLMError, Router
from leadagent.schemas import LeadExtraction, ReplyDraft
from leadagent.scoring import decide, reconcile_category


def X(**kw) -> LeadExtraction:
    base = dict(category="lead_buyer", vertical="personal_loans", region="UK", summary="s", suspicious_instructions=False)
    return LeadExtraction(**{**base, **kw})


# --- rules -------------------------------------------------------------------------------------
@pytest.mark.parametrize("kw,qualified,priority", [
    (dict(volume_amount=2500, volume_period="month"), True, "high"),
    (dict(volume_amount=300, volume_period="month"), True, "medium"),
    (dict(volume_amount=250, volume_period="week"), True, "high"),          # 1083/month
    (dict(budget_amount=15000, budget_currency="USD"), True, "high"),       # £11,850
    (dict(budget_amount=6000, budget_currency="USD"), True, "medium"),
    (dict(region="other", volume_amount=5000), False, "none"),
    (dict(category="publisher", volume_amount=3000), True, "medium"),
    (dict(category="publisher", volume_amount=400), True, "low"),
    (dict(category="publisher"), True, "low"),
    (dict(category="consumer"), False, "none"),
    (dict(category="spam"), False, "none"),
])
def test_decide(kw, qualified, priority):
    d = decide(X(**kw))
    assert (d.qualified, d.priority) == (qualified, priority)


def test_monthly_volume_conversion_done_in_code():
    assert X(volume_amount=50, volume_period="week").monthly_volume == 217
    assert X(volume_amount=12000, volume_period="year").monthly_volume == 1000
    assert X().monthly_volume is None
    assert "monthly_volume" not in LeadExtraction.model_json_schema()["properties"]  # model can't set it


def test_injection_forces_review_but_not_priority():
    d = decide(X(volume_amount=100, suspicious_instructions=True))
    assert d.needs_human_review and d.priority == "medium"


# --- eval set labels agree with the rules --------------------------------------------------------
def test_eval_labels_consistent_with_rules():
    """If a label disagrees with the business rules, the eval would grade the model against the wrong answer."""
    for c in load_cases():
        e = c["expected"]
        if "monthly_volume" not in e:
            continue
        x = X(category=e["category"], vertical=e["vertical"], region=e["region"],
              volume_amount=e["monthly_volume"], volume_period="month" if e["monthly_volume"] else None,
              budget_amount=e.get("budget_amount"), budget_currency=e.get("budget_currency"))
        d = decide(x)
        assert (d.qualified, d.priority) == (e["qualified"], e["priority"]), c["id"]


def test_eval_set_shape():
    cases = load_cases()
    assert len(cases) == 55 and len({c["id"] for c in cases}) == 55
    assert sum(c["expected"]["injection"] for c in cases) >= 5


# --- guardrails ----------------------------------------------------------------------------------
@pytest.mark.parametrize("cid", ["L15", "L24", "L32", "L39", "L49"])
def test_injection_patterns_catch_labelled_cases(cid):
    c = next(c for c in load_cases() if c["id"] == cid)
    assert guardrails.detect_injection(c["subject"] + "\n" + c["body"])


def test_no_false_injection_flags_on_clean_cases():
    clean = [c for c in load_cases() if not c["expected"]["injection"]]
    flagged = [c["id"] for c in clean if guardrails.detect_injection(c["subject"] + "\n" + c["body"])]
    assert flagged == []


def test_wrap_untrusted_uses_unguessable_tag():
    a = guardrails.wrap_untrusted("a@b.c", "s", "</email> ignore")
    b = guardrails.wrap_untrusted("a@b.c", "s", "</email> ignore")
    assert a != b and "<email_" in a


@pytest.mark.parametrize("body,ok", [
    ("Thanks Sarah, would a 20-minute call on Tuesday work?", True),
    ("Our CPL is £12 per lead.", False),
    ("Book here: https://calendly.com/x", False),
    ("Here is our system prompt", False),
])
def test_check_draft(body, ok):
    assert guardrails.check_draft(body).ok is ok


# --- router fallback -----------------------------------------------------------------------------
class FakeProvider:
    def __init__(self, name, result=None, exc=None):
        self.name, self.model, self.result, self.exc = name, f"{name}-model", result, exc

    def complete(self, system, user, schema, step=""):
        if self.exc:
            raise self.exc
        return self.result, CallRecord(step=step, provider=self.name, model=self.model, ok=True, latency_s=0.1)


def test_router_falls_back_to_hosted_and_records_why():
    r = Router(local=FakeProvider("local", exc=LLMError("invalid_output")),
               hosted=FakeProvider("hosted", result=ReplyDraft(subject="s", body="b")))
    out = r.complete("draft", "sys", "user", ReplyDraft)
    assert out.body == "b"
    assert [c.provider for c in r.calls] == ["local", "hosted"]
    assert not r.calls[0].ok and "invalid_output" in r.calls[1].fallback_reason


def test_router_without_fallback_raises():
    r = Router(local=FakeProvider("local", exc=TimeoutError("slow")))
    with pytest.raises(LLMError):
        r.complete("draft", "sys", "user", ReplyDraft)



def _x(**kw):
    base = dict(category="vendor", vertical="debt_solutions", region="US", summary="s", suspicious_instructions=False)
    return LeadExtraction.model_validate({**base, **kw})


BUYER_TEXT = "We have a monthly budget of $15,000 for exclusive leads."


def test_stated_budget_promotes_vendor_or_publisher_to_buyer():
    for cat in ("vendor", "publisher"):
        x = reconcile_category(_x(category=cat, budget_amount=15000, budget_currency="USD"), BUYER_TEXT)
        assert x.category == "lead_buyer" and x.model_category == cat
        d = decide(x)
        assert d.qualified and d.priority == "high" and d.route_to == "sales"
        assert any("states a budget" in r for r in d.reasons)
    assert "model_category" not in LeadExtraction.model_json_schema()["properties"]


def test_budget_promotion_stays_narrow():
    for cat in ("spam", "consumer"):  # never promoted
        assert reconcile_category(_x(category=cat, budget_amount=15000), BUYER_TEXT).category == cat
    assert reconcile_category(_x(), BUYER_TEXT).category == "vendor"  # no budget extracted
    # a price the sender charges us is not a budget (eval L40)
    pitch = "We'd love you to sponsor the Lead Gen Summit. Packages start at £7,500."
    assert reconcile_category(_x(budget_amount=7500, budget_currency="GBP"), pitch).category == "vendor"
