"""
KII scheduling, consent gating and status-flow transitions
(docs/13_KII_MODULE.md). Status flow: PROSPECT (identified in the sampling
frame, not yet approached) -> INVITED -> SCHEDULED -> COMPLETED (or
DECLINED/NO_SHOW), independent of transcript_status and coding_status,
which progress after the interview itself is complete. INVITED -> COMPLETED
directly is also allowed (2026-10-01), for a self-administered interview
with no call to schedule -- see the KII self-service invitation section
below.
"""

import hashlib
import hmac
import secrets
import string
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit.utils import log_action
from apps.consent.models import ConsentType
from apps.consent.services import has_given_consent
from apps.invitations.models import Channel
from apps.sampling.services import next_sequence

from .models import (
    CodingStatus,
    KIIInvitationToken,
    KIIInvitationTokenStatus,
    KIIRecord,
    KIIStatus,
    TranscriptStatus,
)


def generate_kii_id() -> str:
    """KII-<sequence(4)>, e.g. KII-0042. System-generated, never user-entered,
    same DB-sequence approach as Master_ID/Sample_ID (docs/09_IDENTIFIER_
    AND_SAMPLING_CONTROL.md)."""
    seq = next_sequence("KII_ID")
    return f"KII-{seq:04d}"


def create_kii_record(**fields) -> KIIRecord:
    record = KIIRecord(kii_id=generate_kii_id(), **fields)
    record.full_clean()
    record.save()
    return record


KII_STATUS_TRANSITIONS = {
    # COMPLETED direct from INVITED: a self-administered interview (see
    # KIIInvitationToken below) has no call to schedule -- an RA marks it
    # completed once the KoboToolbox submission arrives, the same COMPLETED
    # button as the interviewer-administered path, just not forced through
    # SCHEDULED first.
    KIIStatus.PROSPECT: {KIIStatus.INVITED, KIIStatus.DECLINED},
    KIIStatus.INVITED: {KIIStatus.SCHEDULED, KIIStatus.DECLINED, KIIStatus.COMPLETED},
    KIIStatus.SCHEDULED: {KIIStatus.COMPLETED, KIIStatus.NO_SHOW, KIIStatus.DECLINED},
    KIIStatus.COMPLETED: set(),
    KIIStatus.DECLINED: set(),
    KIIStatus.NO_SHOW: {KIIStatus.SCHEDULED},  # can be rescheduled
}


class InvalidKIITransition(Exception):
    pass


class KIIRecordingConsentRequired(Exception):
    pass


def transition_kii_status(record: KIIRecord, new_status: str) -> KIIRecord:
    allowed = KII_STATUS_TRANSITIONS.get(record.status, set())
    if new_status not in allowed:
        raise InvalidKIITransition(f"Cannot transition {record.status} -> {new_status}.")
    record.status = new_status
    record.save(update_fields=["status"])
    log_action("kii.status_changed", record, {"new_status": new_status})
    return record


def mark_completed(record: KIIRecord, *, with_recording: bool) -> KIIRecord:
    """Recording consent is always a separate, explicit decision from
    participation consent (AGENTS.md ground rule 6) -- a KII cannot be
    marked completed with a recording unless that separate consent was
    given."""
    if with_recording and not has_given_consent(record, ConsentType.KII_RECORDING):
        raise KIIRecordingConsentRequired("Recording consent was not given for this KII.")

    return transition_kii_status(record, KIIStatus.COMPLETED)


# --- Self-service: the record follows the informant (PI request, 2026-10-13) --------------------------------------
# An informant using their own link was recorded only as far as the link itself: the record stayed PROSPECT when
# invited, kept its status when they declined online, and never became COMPLETED when their KII Guide arrived from
# KoboToolbox. With 154 records, someone had to remember each one by hand.

SELF_SERVICE_INVITED, SELF_SERVICE_DECLINED, SELF_SERVICE_SUBMITTED = "invited", "declined", "submitted"


def advance_on_self_service(record: KIIRecord, event: str) -> KIIRecord:
    """Moves a KII record forward when its informant acts: invited -> INVITED (from PROSPECT), declined online ->
    DECLINED (from PROSPECT or INVITED), KII Guide received -> COMPLETED. A COMPLETED record never moves again. The
    latest consent decides: an informant who declined, then changed their mind, consented and sent the KII Guide is
    COMPLETED -- that interview happened. A KII Guide whose informant has not given participation consent is not
    counted (AGENTS.md rule 6); it is audited for a person to look at."""
    from .models import KIIStatus

    before = record.status
    if event == SELF_SERVICE_INVITED and record.status == KIIStatus.PROSPECT:
        record.status = KIIStatus.INVITED
    elif event == SELF_SERVICE_DECLINED and record.status in (KIIStatus.PROSPECT, KIIStatus.INVITED):
        record.status = KIIStatus.DECLINED
    elif event == SELF_SERVICE_SUBMITTED:
        if not has_given_consent(record, ConsentType.PARTICIPATION):
            log_action("kii.submission_without_consent", record, {"kii_id": record.kii_id, "status": record.status})
            return record
        if record.status == KIIStatus.NO_SHOW:
            return record
        record.status = KIIStatus.COMPLETED
    if record.status == before:
        return record
    record.save(update_fields=["status"])
    log_action("kii.status_changed", record, {"new_status": record.status, "from": before, "automatic": True, "because": event})
    return record


def complete_coding_if_settled(record: KIIRecord) -> bool:
    """Coding completes by itself once the informant's interview is in and every verified fact is settled (a plain
    confirmation needs nobody; a correction waits for a researcher's reconciled value). Returns True if it moved."""
    from .models import CodingStatus, KIIStatus

    if record.coding_status == CodingStatus.COMPLETE or record.status != KIIStatus.COMPLETED:
        return False
    try:
        advance_coding_status(record, CodingStatus.COMPLETE)
    except InvalidKIITransition:
        return False
    log_action("kii.coding_completed_from_kobo", record, {"kii_id": record.kii_id, "automatic": True})
    return True


def advance_transcript_status(record: KIIRecord, new_status: str) -> KIIRecord:
    order = [TranscriptStatus.NOT_STARTED, TranscriptStatus.IN_PROGRESS, TranscriptStatus.VERIFIED, TranscriptStatus.ANONYMISED]
    if order.index(new_status) < order.index(record.transcript_status):
        raise InvalidKIITransition("Transcript status cannot move backwards.")
    record.transcript_status = new_status
    record.save(update_fields=["transcript_status"])
    return record


def advance_coding_status(record: KIIRecord, new_status: str) -> KIIRecord:
    order = [CodingStatus.NOT_STARTED, CodingStatus.IN_PROGRESS, CodingStatus.COMPLETE]
    if order.index(new_status) < order.index(record.coding_status):
        raise InvalidKIITransition("Coding status cannot move backwards.")
    if new_status == CodingStatus.COMPLETE and record.coding_status != CodingStatus.COMPLETE:
        # Coding is complete only once the pre-interview profile (if the interview had one) is reconciled.
        from apps.proit.services import reconciliation_blocker

        blocker = reconciliation_blocker(kii_record=record)
        if blocker:
            raise InvalidKIITransition(blocker)
    record.coding_status = new_status
    record.save(update_fields=["coding_status"])
    return record


# --- KoboToolbox KII Guide: prefilled interview link ------------------------

def record_kii_qa(record: KIIRecord, qa_status: str, *, note: str = "", user) -> KIIRecord:
    """The PI's QA decision on a completed interview (PI, 23 Nov 2026). Only a COMPLETED record is checked; a query or
    a rejection says why. Audited. The RA's commission for it follows (apps/ra/credit.py payable())."""
    from .models import KIIQAStatus

    note = (note or "").strip()[:500]
    if record.status != KIIStatus.COMPLETED:
        raise InvalidKIITransition("Only a completed interview goes through QA.")
    if qa_status not in KIIQAStatus.values:
        raise InvalidKIITransition("Choose Pending, Query, QA passed or Rejected.")
    if qa_status in (KIIQAStatus.QUERY, KIIQAStatus.REJECTED) and not note:
        raise InvalidKIITransition("Write what needs looking at, or why it is rejected.")
    before = record.qa_status
    record.qa_status, record.qa_note = qa_status, note
    record.qa_by, record.qa_at = user, timezone.now()
    record.save(update_fields=["qa_status", "qa_note", "qa_by", "qa_at", "updated_at"])
    log_action("kii.qa_decided", record, {"kii_id": record.kii_id, "from": before, "to": qa_status, "note": note},
               user=user)
    if qa_status == KIIQAStatus.QA_PASSED:  # the pass that reaches the target closes KII recruitment (PI, 2 Dec 2026)
        from .closure import close_if_target_reached

        close_if_target_reached(user=user)
    return record


# --- One personal link, several organisations (PI, 1 Dec 2026) ---------------------------------------------------------
# KII-0271's link was forwarded and used for 15 forms from 14 organisations, none naming the informant; it counted as one
# completed, QA-passed interview and nobody noticed for two days. A KII link is one informant's consent and one KII ID.

KII_ORG_FIELD = "part_a/org_represented"


def _org_key(value) -> str:
    return " ".join("".join(ch if ch.isalnum() else " " for ch in str(value or "").lower()).split())


def flag_shared_link(record: KIIRecord) -> bool:
    """When a KII's live KoboToolbox forms name more than one organisation, put its QA on Query with a note so the PI
    sees it before it is counted or paid. Once per set of organisations: a PI who has looked and passed it is not
    overruled again unless a further organisation appears. Audited as automatic. Returns True if it flagged."""
    from apps.kobo.models import KoboFormSubmission

    from .models import KIIQAStatus

    names = {}
    for payload in KoboFormSubmission.objects.filter(form_key="kii", record=record.kii_id, removed_at__isnull=True)             .order_by("submitted_at").values_list("payload", flat=True):
        key = _org_key((payload or {}).get(KII_ORG_FIELD))
        if key:
            names.setdefault(key, str(payload.get(KII_ORG_FIELD)).strip())
    if len(names) < 2:
        return False
    seen = set((record.metadata or {}).get("shared_link_orgs") or [])
    if set(names) <= seen:
        return False
    record.metadata = {**(record.metadata or {}), "shared_link_orgs": sorted(set(names) | seen)}
    record.save(update_fields=["metadata", "updated_at"])
    shown = ", ".join(list(names.values())[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
    note = (f"Flagged automatically: this one personal link has KII Guide forms from {len(names)} organisations "
            f"({shown}). Check which is the invited informant's, and give anyone else their own link.")[:500]
    # A query or rejection already on it (the PI's own note) is left as the PI wrote it.
    if record.status == KIIStatus.COMPLETED and record.qa_status not in (KIIQAStatus.QUERY, KIIQAStatus.REJECTED):
        before = record.qa_status
        record.qa_status, record.qa_note = KIIQAStatus.QUERY, note
        record.qa_by, record.qa_at = None, timezone.now()
        record.save(update_fields=["qa_status", "qa_note", "qa_by", "qa_at", "updated_at"])
        log_action("kii.qa_decided", record, {"kii_id": record.kii_id, "from": before, "to": KIIQAStatus.QUERY,
                                              "note": note, "automatic": True}, user=None)
    log_action("kii.shared_link_flagged", record, {"kii_id": record.kii_id, "organisations": list(names.values()),
                                                    "automatic": True}, user=None)
    return True


def kii_form_is_configured() -> bool:
    return bool((settings.KOBO_KII_FORM_URL or "").strip())


# What a self-completed interview carries as its "Interviewer code" (2026-10-15): there is no interviewer.
SELF_COMPLETED_CODE = "SELF"


def build_kii_coding_url(record: KIIRecord, *, self_completed: bool = False) -> str | None:
    """Prefills the KoboToolbox Main Study KII Guide with this record's
    KII-ID, so a KII RA doesn't retype it and a typo can't make the
    completed interview fail to match back up with this record
    (docs/13_KII_MODULE.md), the same ?d[<data column>]=value mechanism as
    the other two forms (apps/kobo/services.py, apps/evidence/services.py).

    Also the organisation represented, and -- on the informant's own link (`self_completed`) -- an interviewer code of
    SELF and today's date (PI request 2026-10-15): an informant completing it alone on a phone was asked for an
    "Interviewer code" they could not have and their organisation, and had to leave the form to find them. The
    organisation went into the URL only from then on; the person stays out of it -- participant_name and role never
    go into the URL. And unlike a document,
    the link is withheld entirely until participation consent is GIVEN --
    there is no legitimate reason to open the interview instrument on
    someone before they have consented to take part.

    Returns None when KOBO_KII_FORM_URL isn't set, or when participation
    consent hasn't been given yet.
    """
    if not kii_form_is_configured():
        return None
    if not has_given_consent(record, ConsentType.PARTICIPATION):
        return None
    form_url = settings.KOBO_KII_FORM_URL.strip().rstrip("/")
    from apps.contacts.kii_finder import organisation_name

    fields = {"part_a/KII_ID": record.kii_id}
    if self_completed:
        fields["part_a/interviewer_code"] = SELF_COMPLETED_CODE
    elif record.interviewer_id and record.interviewer.username:
        fields["part_a/interviewer_code"] = record.interviewer.username
    if record.interview_date:
        fields["part_a/interview_date"] = record.interview_date.isoformat()
    elif self_completed:
        fields["part_a/interview_date"] = timezone.localdate().isoformat()
    fields["part_a/org_represented"] = organisation_name(record)
    query = "&".join(f"d[{key}]={quote(str(value), safe='')}" for key, value in fields.items() if value)
    separator = "&" if "?" in form_url else "?"
    return f"{form_url}{separator}{query}"


# --- KII self-service invitation link (2026-10-01) ---------------------------
#
# A KII informant's own personal link, opened unsupervised (WhatsApp/email), the
# same way a Main-400 respondent already can. Mirrors apps.invitations.services'
# crypto/lifecycle pattern (32-byte CSPRNG token, salted-SHA256-hash-only
# storage, supersession on reissue, monotonic status) but as a dedicated model
# (KIIInvitationToken) and dedicated functions, not a shared import -- see
# KIIInvitationToken's docstring for why. The raw token is never persisted and
# must never be logged, same rule as the Main-400 token.

MANUAL_CODE_ALPHABET = string.ascii_uppercase + string.digits
MANUAL_CODE_LENGTH = 8


class KIITokenValidationError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _hash_secret(raw: str) -> str:
    """Salted SHA-256, stored as "<salt_hex>$<digest_hex>" -- same scheme as
    apps.invitations.services._hash_secret, duplicated rather than imported
    (that function is private to its own module)."""
    salt = secrets.token_hex(16)
    digest = hashlib.sha256((salt + raw).encode("utf-8")).hexdigest()
    return f"{salt}${digest}"


def _verify_secret(raw: str, stored_hash: str) -> bool:
    try:
        salt, digest = stored_hash.split("$", 1)
    except ValueError:
        return False
    expected = hashlib.sha256((salt + raw).encode("utf-8")).hexdigest()
    return hmac.compare_digest(expected, digest)


def _generate_manual_code() -> str:
    return "".join(secrets.choice(MANUAL_CODE_ALPHABET) for _ in range(MANUAL_CODE_LENGTH))


@transaction.atomic
def issue_kii_invitation(
    kii_record: KIIRecord,
    *,
    channel: str = Channel.WHATSAPP,
    issued_by=None,
) -> tuple[str, str, KIIInvitationToken]:
    """Issue a new self-service token for a KII record, superseding any
    still-open prior token for the same record. Returns (raw_token,
    raw_manual_code, KIIInvitationToken) -- the raw values exist only in this
    return value and the message sent to the informant; never store or log
    them.

    Once KII recruitment has closed (apps/kii/closure.py, PI 2 Dec 2026) an informant who has never had a link is not
    given one; one who already had a link may be sent a fresh one, so they can still finish."""
    from .closure import KIIRecruitmentClosed, had_a_link, is_closed

    if is_closed() and not had_a_link(kii_record):
        raise KIIRecruitmentClosed()
    KIIInvitationToken.objects.filter(
        kii_record=kii_record,
        status__in=[
            KIIInvitationTokenStatus.GENERATED, KIIInvitationTokenStatus.SENT,
            KIIInvitationTokenStatus.OPENED, KIIInvitationTokenStatus.CONSENTED,
            KIIInvitationTokenStatus.STARTED,
        ],
    ).update(status=KIIInvitationTokenStatus.EXPIRED)

    token_bytes = getattr(settings, "INVITATION_TOKEN_BYTES", 32)
    expiry_days = getattr(settings, "INVITATION_TOKEN_EXPIRY_DAYS", 14)

    raw_token = secrets.token_urlsafe(token_bytes)
    raw_manual_code = _generate_manual_code()
    now = timezone.now()

    token = KIIInvitationToken.objects.create(
        kii_record=kii_record,
        token_hash=_hash_secret(raw_token),
        manual_code_hash=_hash_secret(raw_manual_code),
        status=KIIInvitationTokenStatus.SENT,
        channel=channel,
        issued_at=now,
        expires_at=now + timedelta(days=expiry_days),
    )
    log_action(
        "kii_invitation.issued",
        token,
        {"kii_id": kii_record.kii_id, "channel": channel, "issued_by_id": getattr(issued_by, "id", None)},
        user=issued_by,
    )
    advance_on_self_service(kii_record, SELF_SERVICE_INVITED)
    # Everyone given a link goes on the calling RA's list (PI, 12 Nov 2026); off unless RA_NEW_LINK_ASSIGNEE is set.
    from apps.ra.assignment import assign_on_link

    assign_on_link(kii_record, issued_by=issued_by)
    return raw_token, raw_manual_code, token


def _validate_kii_common(token: KIIInvitationToken) -> None:
    if token.status == KIIInvitationTokenStatus.REVOKED:
        raise KIITokenValidationError("token_revoked", "This invitation has been revoked.")
    if token.status == KIIInvitationTokenStatus.EXPIRED or token.expires_at <= timezone.now():
        raise KIITokenValidationError("token_expired", "This invitation has expired.")
    _advance_kii_token_status(token, KIIInvitationTokenStatus.OPENED)


def validate_kii_token(raw_token: str) -> KIIInvitationToken:
    """Resolve and validate a raw KII self-service token. Never lists or
    exposes any other record -- same linear-scan-over-hashes approach as
    apps.invitations.services.validate_token, acceptable at the same small
    scale (a KII informant pool is smaller still)."""
    for token_id, token_hash in KIIInvitationToken.objects.values_list("id", "token_hash").iterator():
        if _verify_secret(raw_token, token_hash):
            token = KIIInvitationToken.objects.select_related("kii_record").get(pk=token_id)
            _validate_kii_common(token)
            return token
    raise KIITokenValidationError("token_invalid", "This invitation link is not valid.")


def validate_kii_manual_code(raw_code: str) -> KIIInvitationToken:
    rows = KIIInvitationToken.objects.filter(manual_code_hash__isnull=False).values_list("id", "manual_code_hash")
    for token_id, code_hash in rows.iterator():
        if _verify_secret(raw_code.upper(), code_hash):
            token = KIIInvitationToken.objects.select_related("kii_record").get(pk=token_id)
            _validate_kii_common(token)
            return token
    raise KIITokenValidationError("token_invalid", "This invitation code is not valid.")


def revoke_kii_invitation(token: KIIInvitationToken, reason: str, *, revoked_by=None) -> KIIInvitationToken:
    token.status = KIIInvitationTokenStatus.REVOKED
    token.revoked_at = timezone.now()
    token.revoked_reason = reason
    token.save(update_fields=["status", "revoked_at", "revoked_reason"])
    log_action(
        "kii_invitation.revoked",
        token,
        {"reason": reason, "revoked_by_id": getattr(revoked_by, "id", None)},
    )
    return token


# EXPIRED/REVOKED excluded -- set only by issue_kii_invitation's supersession
# and revoke_kii_invitation(), never through this function.
_KII_TOKEN_STATUS_ORDER = [
    KIIInvitationTokenStatus.GENERATED,
    KIIInvitationTokenStatus.SENT,
    KIIInvitationTokenStatus.OPENED,
    KIIInvitationTokenStatus.CONSENTED,
    KIIInvitationTokenStatus.STARTED,
]


def _advance_kii_token_status(token: KIIInvitationToken, new_status: str) -> KIIInvitationToken:
    """Monotonic, same reasoning as apps.invitations.services.advance_token_status:
    never moves backward, never off a terminal EXPIRED/REVOKED status."""
    if token.status in (KIIInvitationTokenStatus.EXPIRED, KIIInvitationTokenStatus.REVOKED):
        return token
    try:
        current_index = _KII_TOKEN_STATUS_ORDER.index(token.status)
        new_index = _KII_TOKEN_STATUS_ORDER.index(new_status)
    except ValueError:
        current_index = new_index = None
    if current_index is not None and new_index is not None and new_index <= current_index:
        return token
    token.status = new_status
    fields = ["status"]
    if token.first_opened_at is None and new_index is not None and new_index >= _KII_TOKEN_STATUS_ORDER.index(KIIInvitationTokenStatus.OPENED):
        token.first_opened_at = timezone.now()
        fields.append("first_opened_at")
    token.save(update_fields=fields)
    return token
