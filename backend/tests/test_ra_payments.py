"""Paying research assistants, and weekly and daily progress (PI, 4 Dec 2026; apps/ra/payments.py).

Until 4 Dec 2026 the portal said what each RA had earned, never what had been paid: the PI paid last week's EcoCash
transfers from a hand-kept table, and nothing stopped a later refresh or override from changing a credit already paid
for. Under test:

- a payment settles one RA's owed credits, and is also a study cost, in one record;
- it refuses another RA's credit, a credit already paid, and a credit with nothing to pay;
- a paid credit is frozen: the automatic refresh and the PI's override both leave it as paid;
- the totals split paid from owed;
- only the PI records a payment, and a preview saves nothing;
- progress counts the team's organisations per week, and each RA's passed questionnaires per day, against settings.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.costs.models import CostCategory, CostEvent
from apps.kobo.models import QAStatus, QUANSubmission
from apps.ra import credit
from apps.ra import payments
from apps.ra.models import CreditKind, RAPayment, SubmissionCredit

from .test_one_form_per_organisation import _credit, _form, _rate  # noqa: F401  (fixtures)
from .test_research_assistants import _client, team, work  # noqa: F401  (fixtures)


@pytest.fixture
def earned(team, work):
    _form(work["main"], ra=team["rudo"], days_ago=1, uuid="rudo-1")
    _form(work["other_main"], ra=team["tino"], days_ago=1, uuid="tino-1")
    credit.refresh()
    return {"rudo": _credit("rudo-1"), "tino": _credit("tino-1")}


def _pay(team, credits, ra="rudo"):
    return payments.record_payment(ra=team[ra], credits=credits, paid_on=date(2026, 12, 1), user=team["pi"],
                                   paid_to_number="0772 000 000")


def test_a_payment_settles_the_credits_and_is_a_study_cost(team, earned):
    payment = _pay(team, [earned["rudo"]])
    earned["rudo"].refresh_from_db()
    assert earned["rudo"].payment == payment and payment.amount_usd == Decimal("2.50")
    cost = payment.cost_event
    assert (cost.category, cost.amount, cost.date, cost.approved_by) == (CostCategory.RA_ALLOWANCE, Decimal("2.50"),
                                                                         date(2026, 12, 1), team["pi"])
    assert "0772 000 000" in cost.paid_to and "1 completion" in cost.description
    assert list(payments.owed(team["rudo"])) == []
    assert list(payments.owed(team["tino"])) == [earned["tino"]]


def test_a_payment_refuses_what_it_should_not_pay(team, earned):
    with pytest.raises(payments.PaymentError, match="not rudo's"):
        _pay(team, [earned["tino"]])
    _pay(team, [earned["rudo"]])
    with pytest.raises(payments.PaymentError, match="already paid"):
        _pay(team, [earned["rudo"]])
    SubmissionCredit.objects.filter(pk=earned["tino"].pk).update(amount_usd=Decimal("0.00"))
    with pytest.raises(payments.PaymentError, match="nothing to pay"):
        _pay(team, [earned["tino"]], ra="tino")
    assert CostEvent.objects.count() == RAPayment.objects.count() == 1  # the refused ones left nothing behind


def test_a_paid_credit_is_frozen(team, work, earned):
    _pay(team, [earned["rudo"]])
    # The form behind it is later rejected: the refresh would zero an unpaid credit, but this one was paid.
    QUANSubmission.objects.filter(kobo_submission_uuid="rudo-1").update(qa_status=QAStatus.REJECTED)
    credit.refresh()
    earned["rudo"].refresh_from_db()
    assert (earned["rudo"].ra, earned["rudo"].amount_usd, earned["rudo"].kind) == (team["rudo"], Decimal("2.50"),
                                                                                    CreditKind.ADMINISTERED)
    with pytest.raises(ValueError, match="paid"):
        credit.override(earned["rudo"], ra=team["tino"], kind=CreditKind.ADMINISTERED, reason="Moved", user=team["pi"])


def test_the_totals_split_paid_from_owed(team, earned):
    _pay(team, [earned["rudo"]])
    summary = {r["ra_id"]: r for r in credit.summary(SubmissionCredit.objects.all())}
    assert (summary[team["rudo"].id]["paid_usd"], summary[team["rudo"].id]["owed_usd"]) == (2.5, 0.0)
    assert (summary[team["tino"].id]["paid_usd"], summary[team["tino"].id]["owed_usd"]) == (0.0, 2.5)
    body = _client(team["pi"]).get("/api/v1/ra/team/").json()
    assert (body["paid_usd"], body["owed_usd"]) == (2.5, 2.5)
    assert [(p["ra"], p["amount_usd"], p["completions"]) for p in body["payments"]] == [("rudo", 2.5, 1)]


def test_only_the_pi_records_a_payment_and_a_preview_saves_nothing(team, earned):
    url, body = "/api/v1/ra/payments/", {"ra_id": team["rudo"].id, "paid_on": "2026-12-01", "paid_to_number": "0772"}
    assert _client(team["fc"]).post(url, body, format="json").status_code == 403
    assert _client(team["rudo"]).post(url, body, format="json").status_code == 403
    preview = _client(team["pi"]).post(url, {**body, "preview": True}, format="json")
    assert preview.json() == {"ra": "rudo", "completions": 1, "amount_usd": 2.5}
    assert RAPayment.objects.count() == 0
    paid = _client(team["pi"]).post(url, body, format="json")
    assert paid.status_code == 201 and paid.json()["amount_usd"] == 2.5
    again = _client(team["pi"]).post(url, body, format="json")
    assert again.status_code == 400  # nothing left owed


def test_progress_counts_organisations_per_week_and_ra_days_against_the_settings(team, work, settings):
    settings.QUAN_WEEKLY_TARGET, settings.RA_DAILY_TARGET = 7, 3
    _form(work["main"], ra=team["rudo"], days_ago=0, uuid="today")
    _form(work["main"], ra=team["rudo"], days_ago=0, uuid="today-repeat")  # same organisation: counted once, not credited
    _form(work["other_main"], ra=team["tino"], days_ago=0, uuid="pending", qa=QAStatus.PENDING)  # not passed: not counted
    credit.refresh()
    p = payments.progress()
    assert (p["weekly_target"], p["daily_target"]) == (7, 3)
    this_week = p["weeks"][-1]
    assert this_week["current"] and this_week["completed"] == 1 and this_week["target"] == 7
    assert p["days"][-1] == timezone.localdate().isoformat()
    assert [(r["username"], r["days"][-1], r["weeks"][-1]) for r in p["ras"]] == [("rudo", 1, 1)]
    mine = _client(team["tino"]).get("/api/v1/ra/my-work/").json()["progress"]
    assert mine["ras"] == []  # an RA sees only their own row


def test_owed_is_everything_unpaid_whatever_the_period_on_screen(team, work):
    """5 Dec 2026: with a pay period that started after older unpaid work, the row showed a smaller "owed" than Record
    payment then paid. Owed now counts every unpaid credit; earned stays within the period."""
    _form(work["main"], ra=team["rudo"], days_ago=10, uuid="old")
    credit.refresh()
    today = timezone.localdate().isoformat()
    body = _client(team["pi"]).get(f"/api/v1/ra/team/?since={today}").json()
    row = next(m for m in body["team"] if m["username"] == "rudo")["credits"]
    assert (row["earned_usd"], row["owed_usd"], body["owed_usd"]) == (0.0, 2.5, 2.5)
    preview = _client(team["pi"]).post("/api/v1/ra/payments/", {"ra_id": team["rudo"].id, "preview": True}, format="json").json()
    assert preview["amount_usd"] == row["owed_usd"]
    mine = _client(team["rudo"]).get(f"/api/v1/ra/my-work/?since={today}").json()["totals"]
    assert mine["owed_usd"] == 2.5
