"""Paying research assistants, and their weekly and daily progress (PI, 4 Dec 2026).

A credit with an amount is *owed* until it is settled in an RAPayment, then *paid*. A paid credit is frozen: the money
has gone, so neither the automatic refresh nor a PI override may change who earned it or how much. Every payment is
also a study cost (costs.CostEvent, category RA allowance), recorded in the same transaction.

Progress counts questionnaires only -- the KII strand closed at its target on 2 Dec 2026. The team's week counts
organisations whose first passed questionnaire was submitted that week (apps/kobo/repeats.py); each RA's day counts
the passed questionnaires credited to them.
"""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit.utils import log_action
from apps.costs.models import CostCategory, CostEvent

from .models import CreditKind, RAPayment, Study, SubmissionCredit


class PaymentError(ValueError):
    pass


def owed(ra=None):
    """Credits with money due and not yet paid. Only a passed completion carries an amount (credit.payable)."""
    qs = SubmissionCredit.objects.filter(payment=None, amount_usd__gt=0).exclude(ra=None)
    return qs.filter(ra=ra) if ra is not None else qs


def owed_by_ra() -> dict:
    """{ra_id: Decimal} -- everything each RA is owed, whatever period the screen shows. What is owed does not stop
    being owed because it was earned before the period in view; Record payment pays all of it (PI, 5 Dec 2026)."""
    from django.db.models import Sum

    return {row["ra"]: row["s"] for row in owed().values("ra").annotate(s=Sum("amount_usd"))}


@transaction.atomic
def record_payment(*, ra, credits, paid_on: date, user, paid_to_number: str = "", method: str = "EcoCash",
                   note: str = "") -> RAPayment:
    """Settle these credits of one RA in one payment, and record it as a study cost."""
    credits = list(SubmissionCredit.objects.select_for_update().filter(pk__in=[c.pk for c in credits]).order_by("submitted_at"))
    if not credits:
        raise PaymentError("Choose at least one completion to pay.")
    for c in credits:
        if c.ra_id != ra.pk:
            raise PaymentError(f"Credit {c.pk} is not {ra.username}'s.")
        if c.payment_id is not None:
            raise PaymentError(f"Credit {c.pk} was already paid on {c.payment.paid_on:%d %b %Y}.")
        if c.amount_usd <= 0:
            raise PaymentError(f"Credit {c.pk} has nothing to pay (not passed QA, or no RA credited).")
    total = sum((c.amount_usd for c in credits), Decimal("0.00"))
    first, last = (timezone.localtime(credits[0].submitted_at).date(), timezone.localtime(credits[-1].submitted_at).date())
    span = f"{first:%d %b}" if first == last else f"{first:%d %b} to {last:%d %b %Y}"
    name = ra.get_full_name() or ra.username
    cost = CostEvent.objects.create(
        date=paid_on, category=CostCategory.RA_ALLOWANCE, amount=total, approved_by=user,
        description=f"RA commission: {len(credits)} completion{'s' if len(credits) != 1 else ''}, {span}"[:255],
        paid_to=f"{name} ({method}{' ' + paid_to_number if paid_to_number else ''})"[:255])
    payment = RAPayment.objects.create(ra=ra, paid_on=paid_on, amount_usd=total, method=method, paid_to_number=paid_to_number,
                                       note=note[:300], cost_event=cost, recorded_by=user)
    SubmissionCredit.objects.filter(pk__in=[c.pk for c in credits]).update(payment=payment)
    log_action("ra.payment_recorded", payment, {"ra": ra.username, "amount_usd": str(total), "credits": [c.pk for c in credits],
                                                "paid_on": paid_on.isoformat(), "cost_event": cost.pk, "note": note}, user=user)
    return payment


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def progress(weeks: int = 6, ra=None) -> dict:
    """Team: organisations completed per week against the weekly target. RAs: passed questionnaires credited per week,
    and per day this week against the daily target. With `ra`, only that RA's rows."""
    from apps.kobo.models import QAStatus, QUANSubmission

    today = timezone.localdate()
    this_monday = _monday(today)
    starts = [this_monday - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    first = {}
    for case_id, at in QUANSubmission.objects.filter(qa_status=QAStatus.QA_PASSED).values_list("sample_case_id", "submitted_at"):
        if case_id not in first or at < first[case_id]:
            first[case_id] = at
    team = defaultdict(int)
    for at in first.values():
        team[_monday(timezone.localtime(at).date())] += 1

    credits = (SubmissionCredit.objects.filter(study=Study.QUAN, quan_submission__qa_status=QAStatus.QA_PASSED)
               .exclude(kind=CreditKind.UNCREDITED).exclude(ra=None).select_related("ra"))
    if ra is not None:
        credits = credits.filter(ra=ra)
    per_week, per_day, names = defaultdict(lambda: defaultdict(int)), defaultdict(lambda: defaultdict(int)), {}
    for c in credits:
        d = timezone.localtime(c.submitted_at).date()
        names[c.ra_id] = (c.ra.username, c.ra.get_full_name() or c.ra.username)
        per_week[c.ra_id][_monday(d)] += 1
        if d >= this_monday:
            per_day[c.ra_id][d] += 1
    days = [this_monday + timedelta(days=i) for i in range((today - this_monday).days + 1)]
    return {
        "weekly_target": settings.QUAN_WEEKLY_TARGET, "daily_target": settings.RA_DAILY_TARGET,
        "weeks": [{"start": s.isoformat(), "end": (s + timedelta(days=6)).isoformat(), "completed": team.get(s, 0),
                   "target": settings.QUAN_WEEKLY_TARGET, "current": s == this_monday} for s in starts],
        "days": [d.isoformat() for d in days],
        "ras": sorted(({"ra_id": rid, "username": names[rid][0], "name": names[rid][1],
                        "weeks": [per_week[rid].get(s, 0) for s in starts],
                        "days": [per_day[rid].get(d, 0) for d in days]}
                       for rid in names if any(per_week[rid].get(s) for s in starts)),
                      key=lambda r: (-sum(r["weeks"]), r["name"])),
    }
