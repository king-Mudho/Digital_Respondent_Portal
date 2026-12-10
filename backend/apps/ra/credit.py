"""Crediting each completed submission to the research assistant who earned it (PI, 8 Nov 2026). See models.py for
the three kinds. refresh() is run after every KoboToolbox reconciliation and KII form sync, and before the credit
screens are read; it is idempotent, and never touches a credit the PI has overridden.
"""

from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.audit.utils import log_action

from .models import CreditKind, Study, SubmissionCredit
from .roles import RA_ROLES


def _when(value) -> str:
    return timezone.localtime(value).strftime("%d %b %Y %H:%M") if value else ""


def last_ra_contact(*, sample_case=None, kii_record=None, before):
    """(user, when, what) for the latest contact an RA logged or sent before `before`, within the assist window --
    calls and other contacts they logged, and messages the portal sent in their name. None if there is none."""
    from apps.contacts.models import ContactEvent
    from apps.messaging.models import ProviderMessage

    since = before - timedelta(days=settings.RA_ASSIST_CREDIT_DAYS)
    link = {"sample_case": sample_case} if sample_case is not None else {"kii_record": kii_record}
    found = []
    event = (ContactEvent.objects.filter(**link, ra__role__name__in=RA_ROLES, occurred_at__lte=before, occurred_at__gte=since)
             .select_related("ra").order_by("-occurred_at").first())
    if event:
        found.append((event.ra, event.occurred_at, f"{event.get_channel_display()} {_when(event.occurred_at)}: {event.get_outcome_display()}"))
    message = (ProviderMessage.objects.filter(**link, sent_by__role__name__in=RA_ROLES, created_at__lte=before, created_at__gte=since)
               .select_related("sent_by").order_by("-created_at").first())
    if message:
        found.append((message.sent_by, message.created_at,
                       f"{message.get_channel_display()} {message.get_purpose_display().lower()} sent {_when(message.created_at)}"))
    return max(found, key=lambda f: f[1]) if found else None


def _decide(*, administered_by, sample_case=None, kii_record=None, submitted_at) -> dict:
    subject = sample_case if sample_case is not None else kii_record
    finder = getattr(subject, "found_by", None)
    if finder is not None:
        # The PI recorded who found this organisation or informant (23 Nov 2026): the completion is theirs, whoever
        # else touched it -- administered if they filled it in themselves, otherwise assisted.
        return {"ra": finder, "kind": CreditKind.ADMINISTERED if administered_by == finder else CreditKind.ASSISTED,
                "evidence": "Found this respondent and their contact (recorded by the PI)", "evidence_at": None}
    if administered_by is not None:
        return {"ra": administered_by, "kind": CreditKind.ADMINISTERED, "evidence": "Filled in with the respondent from the portal",
                "evidence_at": submitted_at}
    contact = last_ra_contact(sample_case=sample_case, kii_record=kii_record, before=submitted_at)
    if contact:
        user, when, what = contact
        return {"ra": user, "kind": CreditKind.ASSISTED, "evidence": what[:300], "evidence_at": when}
    return {"ra": None, "kind": CreditKind.UNCREDITED,
            "evidence": f"No RA contact in the {settings.RA_ASSIST_CREDIT_DAYS} days before it was submitted", "evidence_at": None}


def rate() -> Decimal:
    """The commission per credited completion, settings.RA_COMMISSION_USD, as money."""
    return Decimal(str(settings.RA_COMMISSION_USD)).quantize(Decimal("0.01"))


def payable(quan_submission=None, kii_record=None) -> bool:
    """Whether a completion is paid at all (PI, 23 Nov 2026): a questionnaire, or a KII, only once it has passed QA."""
    from apps.kii.models import KIIQAStatus
    from apps.kobo.models import QAStatus

    if quan_submission is not None:
        return quan_submission.qa_status == QAStatus.QA_PASSED
    return kii_record is not None and kii_record.qa_status == KIIQAStatus.QA_PASSED


def amount_for(kind: str, ra_id, current, *, is_payable: bool = True) -> Decimal:
    """What a credit earns: nothing without an RA or before it is payable (a questionnaire not yet QA-passed, or
    rejected); otherwise the amount it already holds, or today's rate the first time it becomes payable -- so a
    later change of RA_COMMISSION_USD never rewrites what was already earned."""
    if kind == CreditKind.UNCREDITED or ra_id is None or not is_payable:
        return Decimal("0.00")
    return current if current else rate()


def _kii_submitted_at(record):
    from apps.kobo.models import KoboFormSubmission

    copy = KoboFormSubmission.objects.filter(form_key="kii", record=record.kii_id).exclude(submitted_at=None).order_by("submitted_at").first()
    return copy.submitted_at if copy else record.updated_at


@transaction.atomic
def refresh() -> dict:
    """Create or update the credit of every completed questionnaire and KII. Returns {"created", "updated"}."""
    from apps.kii.models import KIIRecord, KIIStatus
    from apps.kobo.models import QUANSubmission

    created = updated = 0
    # An overridden credit is the PI's; a paid one is settled (PI, 4 Dec 2026). Neither is recomputed.
    fixed = SubmissionCredit.objects.filter(Q(overridden_at__isnull=False) | Q(payment__isnull=False))
    overridden_q = set(fixed.exclude(quan_submission=None).values_list("quan_submission_id", flat=True))
    overridden_k = set(fixed.exclude(kii_record=None).values_list("kii_record_id", flat=True))
    jobs = []
    from apps.kobo.repeats import earlier_form
    from apps.sampling.closure import after_close

    for s in QUANSubmission.objects.exclude(pk__in=overridden_q).select_related("sample_case__found_by", "ra"):
        decided = _decide(administered_by=s.ra, sample_case=s.sample_case, submitted_at=s.submitted_at)
        first = earlier_form(s)
        if first is not None:  # one organisation earns one credit; the first form has it (PI, 3 Dec 2026)
            decided = {"ra": None, "kind": CreditKind.UNCREDITED, "evidence_at": None,
                       "evidence": f"A second questionnaire for this organisation; the first, submitted {_when(first.submitted_at)}, "
                                   "earns the credit"}
        if after_close(s.submitted_at):  # questionnaires were closed when it arrived: no RA is credited (PI, 6 Dec 2026)
            decided = {"ra": None, "kind": CreditKind.UNCREDITED, "evidence_at": None,
                       "evidence": "Submitted after questionnaire data collection closed"}
        jobs.append(({"quan_submission": s}, {"study": Study.QUAN, "sample_case": s.sample_case, "submitted_at": s.submitted_at,
                     **decided}))
    from apps.kii.closure import after_target

    for r in KIIRecord.objects.filter(status=KIIStatus.COMPLETED).exclude(pk__in=overridden_k).select_related("interviewer", "found_by"):
        at = _kii_submitted_at(r)
        decided = _decide(administered_by=r.interviewer, kii_record=r, submitted_at=at)
        if after_target(r, at):  # KIIs were closed when it arrived: no RA is credited (PI, 2 Dec 2026)
            decided = {"ra": None, "kind": CreditKind.UNCREDITED, "evidence": "Submitted after the KII target was reached",
                       "evidence_at": None}
        jobs.append(({"kii_record": r}, {"study": Study.KII, "sample_case": None, "submitted_at": at, **decided}))
    for key, values in jobs:
        credit = SubmissionCredit.objects.filter(**key).first()
        values["amount_usd"] = amount_for(values["kind"], getattr(values["ra"], "pk", None), credit.amount_usd if credit else None,
                                          is_payable=payable(key.get("quan_submission"), key.get("kii_record")))
        if credit is None:
            credit = SubmissionCredit.objects.create(**key, **values)
            created += 1
            log_action("ra_credit.recorded", credit, {"study": credit.study, "kind": credit.kind,
                                                      "ra": credit.ra.username if credit.ra_id else None}, user=None)
        elif any(getattr(credit, f) != v for f, v in values.items()):
            before = (credit.ra_id, credit.kind)
            for f, v in values.items():
                setattr(credit, f, v)
            credit.save()
            updated += 1
            if before != (credit.ra_id, credit.kind):
                log_action("ra_credit.changed", credit, {"study": credit.study, "kind": credit.kind,
                                                         "ra": credit.ra.username if credit.ra_id else None}, user=None)
    # An overridden credit keeps the PI's RA and kind, but is still paid only once its questionnaire passes QA.
    for credit in SubmissionCredit.objects.exclude(overridden_at=None).filter(payment=None).select_related("quan_submission", "kii_record"):
        amount = amount_for(credit.kind, credit.ra_id, credit.amount_usd,
                            is_payable=payable(credit.quan_submission, credit.kii_record))
        if amount != credit.amount_usd:
            credit.amount_usd = amount
            credit.save(update_fields=["amount_usd", "updated_at"])
            updated += 1
    return {"created": created, "updated": updated}


def override(credit: SubmissionCredit, *, ra, kind: str, reason: str, user) -> SubmissionCredit:
    """The PI settles a credit by hand (a disputed or mis-recorded one), with a reason. Audited; never recomputed."""
    if credit.payment_id is not None:
        raise ValueError(f"This credit was paid on {credit.payment.paid_on:%d %b %Y}; a paid credit cannot be changed.")
    reason = (reason or "").strip()[:300]
    if not reason:
        raise ValueError("Write why this credit is changed.")
    if kind not in CreditKind.values or (kind == CreditKind.UNCREDITED) != (ra is None):
        raise ValueError("Choose an RA for an administered or assisted credit, or none for no credit.")
    before = {"ra": credit.ra.username if credit.ra_id else None, "kind": credit.kind}
    credit.ra, credit.kind = ra, kind
    credit.amount_usd = amount_for(kind, getattr(ra, "pk", None), credit.amount_usd,
                                   is_payable=payable(credit.quan_submission, credit.kii_record))
    credit.overridden_by, credit.overridden_at, credit.override_reason = user, timezone.now(), reason
    credit.save()
    log_action("ra_credit.overridden", credit, {"before": before, "after": {"ra": ra.username if ra else None, "kind": kind},
                                                "reason": reason}, user=user)
    return credit


def summary(credits) -> list[dict]:
    """Per person: administered and assisted completions, by study, and the commission they earned -- what RAs are paid."""
    rows = {}
    for c in credits.select_related("ra", "quan_submission", "kii_record"):
        if c.ra_id is None:
            continue
        row = rows.setdefault(c.ra_id, {"ra_id": c.ra_id, "username": c.ra.username, "name": c.ra.get_full_name() or c.ra.username,
                                        "role": getattr(c.ra.role, "name", ""), "quan_administered": 0, "quan_assisted": 0,
                                        "kii_administered": 0, "kii_assisted": 0, "quan_qa_passed": 0, "total": 0,
                                        "earned_usd": Decimal("0.00"), "paid_usd": Decimal("0.00"), "owed_usd": Decimal("0.00"),
                                        "awaiting_qa": 0, "excluded": 0})
        key = f"{c.study.lower()}_{'administered' if c.kind == CreditKind.ADMINISTERED else 'assisted'}"
        row[key] += 1
        row["total"] += 1
        row["earned_usd"] += c.amount_usd
        row["paid_usd" if c.payment_id else "owed_usd"] += c.amount_usd
        if c.study == Study.QUAN and c.quan_submission and c.quan_submission.qa_status == "QA_PASSED":
            row["quan_qa_passed"] += 1
        elif c.study == Study.QUAN and c.quan_submission and c.quan_submission.qa_status in ("PENDING", "QUERY"):
            row["awaiting_qa"] += 1  # earns once it passes
        elif c.study == Study.KII and c.kii_record and c.kii_record.qa_status in ("PENDING", "QUERY"):
            row["awaiting_qa"] += 1
        checked = c.quan_submission if c.study == Study.QUAN else c.kii_record
        if checked is not None and checked.qa_status == "REJECTED":
            row["excluded"] += 1  # rejected in QA: excluded from the study, earns nothing (PI, 7 Dec 2026)
    for row in rows.values():
        for key in ("earned_usd", "paid_usd", "owed_usd"):
            row[key] = float(row[key])
    return sorted(rows.values(), key=lambda r: (-r["total"], r["name"]))
