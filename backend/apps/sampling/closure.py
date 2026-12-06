"""Questionnaire (QUAN) data collection closes on the PI's instruction (PI, 6 Dec 2026).

The PI stopped the Main-400 questionnaires as the KIIs were stopped on 2 Dec (apps/kii/closure.py), with three decisions
of their own:

- A respondent who already holds a personal link may still finish and submit it, and may be sent a fresh link to do so.
  Their scheduled link reminders carry on.
- No one new is drawn in: no introduction or introduction reminder, no first link (`invitations.services.
  issue_invitation`), no Reserve activation (`sampling.services.activate_reserve`, which automatic replacement and
  "alongside" activation both go through).
- Nothing comes from the RAs any more: every open case leaves its RA's list at the moment of closing (audited
  `ra.assigned`), no case can be put back on one, an RA cannot fill a questionnaire in (`ra.administer`), and a
  questionnaire that arrives after closing is kept and goes through QA but is credited to no RA (`ra.credit.refresh`).

Closing is a deliberate act of the PI (`close_collection`, via `manage.py close_quan_collection`), once.
"""

from django.db import transaction
from django.utils import timezone

from apps.audit.utils import log_action

CLOSED_MESSAGE = ("Questionnaire data collection is closed: the PI stopped it on {day}. No new respondents are being "
                  "contacted or invited.")


# A Main case whose questionnaire has been submitted (S08 submitted, S09 QA query, S10 QA passed, S11 completed).
SUBMITTED_WORKFLOW = ["S08", "S09", "S10", "S11"]


class QUANCollectionClosed(Exception):
    """New questionnaire work was asked for after data collection closed."""

    code = "quan_closed"

    def __init__(self, message: str | None = None):
        super().__init__(message or closed_message())


def closure():
    from .models import QUANCollectionClosure

    return QUANCollectionClosure.objects.order_by("closed_at").first()


def is_closed() -> bool:
    return closure() is not None


def status() -> dict | None:
    """What the RA screens show once closed; None while questionnaires are open."""
    c = closure()
    if c is None:
        return None
    day = timezone.localtime(c.closed_at)
    return {"closed_at": c.closed_at.isoformat(), "message": CLOSED_MESSAGE.format(day=f"{day.day} {day:%B %Y}")}


def closed_message() -> str:
    info = status()
    return info["message"] if info else ""


def had_a_link(sample_case) -> bool:
    """Whether this case was ever issued a personal link: after closing, only they may still take part."""
    from apps.invitations.models import InvitationToken

    return InvitationToken.objects.filter(sample_case=sample_case).exists()


def refuses_new_respondent(sample_case) -> bool:
    """True once closed, for a case that never held a link."""
    return is_closed() and not had_a_link(sample_case)


def refuse_assignment(to_user) -> None:
    """No questionnaire case goes on an RA's list once closed. Taking cases off a list (to_user None) is still allowed."""
    if to_user is not None and is_closed():
        raise QUANCollectionClosed(closed_message() + " Cases can no longer be given to a research assistant.")


def after_close(submitted_at) -> bool:
    """True for a questionnaire that arrived after data collection closed."""
    c = closure()
    return c is not None and submitted_at is not None and submitted_at > c.closed_at


@transaction.atomic
def close_collection(*, user, reason: str, preview: bool = False) -> dict:
    """Close questionnaire data collection now. Takes every open case off its RA's list. PI only; once."""
    from collections import defaultdict

    from django.db.models import Exists, OuterRef

    from apps.accounts.models import Role
    from apps.invitations.models import InvitationToken

    from .models import QUANCollectionClosure, SampleCase

    if getattr(getattr(user, "role", None), "name", None) != Role.PI_ADMIN or not user.is_active:
        raise ValueError("Only the PI closes questionnaire data collection.")
    if not (reason or "").strip():
        raise ValueError("Record why (the PI's decision).")
    if QUANCollectionClosure.objects.select_for_update().exists():
        raise ValueError("Questionnaire data collection is already closed.")
    # Every case still on an RA's list whose questionnaire was not submitted: open, refused, nonresponse, held
    # duplicates alike. A submitted one stays where it is, as the record of who worked on it.
    submitted = InvitationToken.objects.filter(sample_case=OuterRef("pk"), status__in=["SUBMITTED", "QA_PASSED"])
    open_cases = (SampleCase.objects.exclude(assigned_ra=None).exclude(workflow_status__in=SUBMITTED_WORKFLOW)
                  .exclude(Exists(submitted)).select_related("assigned_ra"))
    by_ra = defaultdict(list)
    for case in open_cases.order_by("sample_id"):
        by_ra[case.assigned_ra.username].append(case.sample_id)
    result = {"unassigned": sum(len(v) for v in by_ra.values()), "by_ra": {k: len(v) for k, v in sorted(by_ra.items())}}
    if preview:
        return result
    ids = [i for v in by_ra.values() for i in v]
    SampleCase.objects.filter(sample_id__in=ids).update(assigned_ra=None, updated_at=timezone.now())
    c = QUANCollectionClosure.objects.create(closed_at=timezone.now(), reason=reason.strip(), unassigned=len(ids),
                                             closed_by=user)
    for username, sample_ids in sorted(by_ra.items()):
        log_action("ra.assigned", c, {"study": "QUAN", "from": username, "to": "unassigned", "sample_ids": sample_ids,
                                      "reason": "Questionnaire data collection closed by the PI: " + reason.strip()},
                   user=user)
    log_action("quan.collection_closed", c, {"reason": reason.strip(), "unassigned": len(ids), "by_ra": result["by_ra"],
                                             "user_id": user.id}, user=user)
    return result
