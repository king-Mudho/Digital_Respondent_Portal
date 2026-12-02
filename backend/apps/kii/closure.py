"""KII recruitment closes once the target is reached (PI, 2 Dec 2026).

The PI's rule: when `settings.KII_TARGET` KII interviews have passed QA, the key informant interviews are closed and
the RAs' effort goes to the Main-400 questionnaires.

- No new informant is introduced (`messaging.outreach.send_kii_introduction`, the intro reminders) or given a first
  link (`kii.services.issue_kii_invitation` refuses a PROSPECT). An informant who already holds a link can still
  finish and submit it.
- At the moment of closing, every open KII record leaves its RA's list (audited `ra.assigned`), so the RAs no longer
  see KIIs on Calls, and new links are never put on an RA's list.
- A KII Guide that arrives after closing still makes the interview COMPLETED, is shown as "submitted after the target
  was reached", and is credited to no RA (`ra.credit.refresh`).

Closing is automatic: `record_kii_qa()` calls `close_if_target_reached()` after every QA pass.
"""

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit.utils import log_action

CLOSED_MESSAGE = ("Key informant interviews are closed: the study reached its target of {target} on {day}. "
                  "No new informants are being invited.")


class KIIRecruitmentClosed(Exception):
    """A new KII informant cannot be invited or introduced: the target has been reached."""

    code = "kii_closed"

    def __init__(self, message: str | None = None):
        super().__init__(message or closed_message())


def closure():
    from .models import KIIRecruitmentClosure

    return KIIRecruitmentClosure.objects.order_by("closed_at").first()


def is_closed() -> bool:
    return closure() is not None


def closed_message() -> str:
    info = status()
    return info["message"] if info else ""


def status() -> dict | None:
    """What the RA screens show once closed; None while KIIs are open."""
    c = closure()
    if c is None:
        return None
    day = timezone.localtime(c.closed_at)
    return {"closed_at": c.closed_at.isoformat(), "target": c.target, "passed_at_close": c.passed_at_close,
            "message": CLOSED_MESSAGE.format(target=c.target, day=f"{day.day} {day:%B %Y}")}


def had_a_link(record) -> bool:
    """Whether this informant was ever issued a personal link: after closing, only they may still take part."""
    from .models import KIIInvitationToken

    return KIIInvitationToken.objects.filter(kii_record=record).exists()


def passed_count() -> int:
    from .models import KIIQAStatus, KIIRecord, KIIStatus

    return KIIRecord.objects.filter(status=KIIStatus.COMPLETED, qa_status=KIIQAStatus.QA_PASSED).count()


def first_submitted_at(record):
    from apps.kobo.models import KoboFormSubmission

    row = (KoboFormSubmission.objects.filter(form_key="kii", record=record.kii_id).exclude(submitted_at=None)
           .order_by("submitted_at").first())
    return row.submitted_at if row else None


def after_target(record, submitted_at=None) -> bool:
    """True for a completed interview whose KII Guide first arrived after KII recruitment closed."""
    c = closure()
    if c is None or record.status != "COMPLETED":
        return False
    at = submitted_at or first_submitted_at(record)
    return at is not None and at > c.closed_at


def close_if_target_reached(*, user=None):
    """Close KII recruitment the first time `settings.KII_TARGET` interviews have passed QA. Returns the closure, or
    None if it is not (yet) due or was already closed. Idempotent."""
    from collections import defaultdict

    from .models import KIIRecord, KIIRecruitmentClosure, KIIStatus

    target = int(settings.KII_TARGET)
    if is_closed() or passed_count() < target:
        return None
    with transaction.atomic():
        if KIIRecruitmentClosure.objects.select_for_update().exists():
            return None
        open_records = (KIIRecord.objects.exclude(status__in=[KIIStatus.COMPLETED, KIIStatus.DECLINED])
                        .exclude(assigned_ra=None).select_related("assigned_ra"))
        by_ra = defaultdict(list)
        for r in open_records:
            by_ra[r.assigned_ra.username].append(r.kii_id)
        moved = open_records.update(assigned_ra=None, updated_at=timezone.now())
        c = KIIRecruitmentClosure.objects.create(closed_at=timezone.now(), target=target, passed_at_close=passed_count(),
                                                 unassigned=moved, closed_by=user)
        for username, ids in sorted(by_ra.items()):
            log_action("ra.assigned", c, {"study": "KII", "from": username, "to": "unassigned", "kii_ids": ids,
                                          "reason": f"KII target of {target} reached: KIIs are closed and the RAs "
                                                    "work on the Main-400 questionnaires (PI, 2 Dec 2026)"}, user=user)
        log_action("kii.target_reached", c, {"target": target, "passed": c.passed_at_close, "unassigned": moved,
                                             "automatic": True}, user=user)
    return c
