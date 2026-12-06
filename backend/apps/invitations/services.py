"""
Invitation token lifecycle: generation, hashing, validation, expiry,
single-valid-token supersession, revocation. This is the entire access-
control boundary for the public respondent flow
(docs/10_INVITATION_AND_CONSENT.md, docs/08_BACKEND_ARCHITECTURE.md) --
"a pure, independently unit-testable module, since its correctness is the
entire access-control boundary."

The raw token is never persisted -- only a salted SHA-256 hash
(InvitationToken.token_hash). It must never be logged; callers must not pass
it to logging/audit metadata (see docs/10_INVITATION_AND_CONSENT.md).
"""

import hashlib
import hmac
import secrets
import string
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit.utils import log_action
from apps.sampling.models import SampleCase, SampleType, WorkflowStatus
from apps.sampling.services import advance_case_on_respondent_event, is_invitable, transition_workflow_status

from .models import Channel, InvitationToken, TokenStatus

MANUAL_CODE_ALPHABET = string.ascii_uppercase + string.digits
MANUAL_CODE_LENGTH = 8


class TokenNotInvitable(Exception):
    """Raised when attempting to issue a token for a case that fails
    sampling.services.is_invitable() -- e.g. a locked Reserve case."""


class TokenValidationError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _hash_secret(raw: str) -> str:
    """Salted SHA-256, stored as "<salt_hex>$<digest_hex>"."""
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
def issue_invitation(
    sample_case: SampleCase,
    *,
    channel: str = Channel.WHATSAPP,
    invitation_wave: int = 1,
    issued_by=None,
) -> tuple[str, str, InvitationToken]:
    """Issue a new invitation token for a SampleCase, superseding (expiring)
    any still-open prior token for the same case. Returns
    (raw_token, raw_manual_code, InvitationToken instance) -- the raw values
    exist only in this return value and the message sent to the respondent;
    never store or log them.

    Raises TokenNotInvitable if sampling.services.is_invitable() is False --
    AGENTS.md ground rule 4: every invitation-issuing code path must go
    through is_invitable(), never check SampleCase.status inline.
    """
    if not is_invitable(sample_case):
        log_action(
            "invitations.issue_denied_not_invitable",
            sample_case,
            {"sample_type": sample_case.sample_type, "status": sample_case.status},
        )
        raise TokenNotInvitable(f"SampleCase {sample_case.sample_id} is not invitable.")
    # Questionnaires closed (PI, 6 Dec 2026): only someone who already held a link may be sent one, to finish.
    from apps.sampling.closure import closed_message, refuses_new_respondent

    if refuses_new_respondent(sample_case):
        log_action("invitations.issue_denied_closed", sample_case, {"sample_id": sample_case.sample_id},
                   user=issued_by)
        raise TokenNotInvitable(closed_message())

    # Supersede any still-open prior token for this case (docs/10: "issuing a
    # new token automatically expires any still-open prior token").
    # "Still open" is every status before submission. Until 2026-09-14 only
    # GENERATED/SENT/OPENED were expired, so a link whose respondent had
    # passed eligibility, consented or started the questionnaire stayed live
    # next to the new one -- two working links for one case (found by the
    # go-live pre-flight, check 7).
    InvitationToken.objects.filter(
        sample_case=sample_case,
        status__in=[
            TokenStatus.GENERATED, TokenStatus.SENT, TokenStatus.OPENED, TokenStatus.ELIGIBILITY_PASSED,
            TokenStatus.CONSENTED, TokenStatus.SURVEY_STARTED,
        ],
    ).update(status=TokenStatus.EXPIRED)

    token_bytes = getattr(settings, "INVITATION_TOKEN_BYTES", 32)
    expiry_days = getattr(settings, "INVITATION_TOKEN_EXPIRY_DAYS", 14)

    raw_token = secrets.token_urlsafe(token_bytes)
    raw_manual_code = _generate_manual_code()
    now = timezone.now()

    token = InvitationToken.objects.create(
        sample_case=sample_case,
        token_hash=_hash_secret(raw_token),
        manual_code_hash=_hash_secret(raw_manual_code),
        # Issuing an invitation is what actually sends it in this system --
        # there is no separate "confirm delivery" step (see
        # _advance_to_invitation_sent's docstring below), so a token starts
        # its life at SENT, not GENERATED. Leaving it at GENERATED here was
        # a real bug: nothing anywhere ever advanced a token's status to
        # SENT, so ContactDashboardView's "Invitations Sent"/"Invitations
        # Opened" counts (which filter on status) silently undercounted
        # every issued invitation until it happened to reach CONSENTED.
        status=TokenStatus.SENT,
        channel=channel,
        invitation_wave=invitation_wave,
        issued_at=now,
        expires_at=now + timedelta(days=expiry_days),
    )
    log_action(
        "invitation.issued",
        token,
        {"sample_id": sample_case.sample_id, "channel": channel, "issued_by_id": getattr(issued_by, "id", None)},
        user=issued_by,
    )
    _advance_to_invitation_sent(sample_case)
    # Everyone given a link goes on the calling RA's list (PI, 12 Nov 2026); off unless RA_NEW_LINK_ASSIGNEE is set.
    from apps.ra.assignment import assign_on_link

    assign_on_link(sample_case, issued_by=issued_by)
    return raw_token, raw_manual_code, token


def _advance_to_invitation_sent(sample_case: SampleCase) -> None:
    """Issuing an invitation is what actually sends it, so drive the S00-S16
    workflow status forward to S05 (Invitation sent) -- without this,
    nothing ever moves a case off S03/S04, and the reminder sequence
    (messaging.services) would have no cases to act on. A resend to a case
    already past S05 (opened/started/etc.) must never regress its status,
    so this only acts on MAIN cases still at S03 or S04."""
    if sample_case.sample_type != SampleType.MAIN:
        return
    if sample_case.workflow_status == WorkflowStatus.S03_ELIGIBLE_RESPONDENT_IDENTIFIED:
        transition_workflow_status(sample_case, WorkflowStatus.S04_INVITATION_PREPARED)
    if sample_case.workflow_status == WorkflowStatus.S04_INVITATION_PREPARED:
        transition_workflow_status(sample_case, WorkflowStatus.S05_INVITATION_SENT)


def _validate_common(token: InvitationToken) -> None:
    if token.status == TokenStatus.REVOKED:
        raise TokenValidationError("token_revoked", "This invitation has been revoked.")
    if token.status == TokenStatus.EXPIRED or token.expires_at <= timezone.now():
        raise TokenValidationError("token_expired", "This invitation has expired.")
    # The respondent's link/code just resolved successfully -- mark it
    # opened. Monotonic (see advance_token_status): a respondent revisiting
    # the link after already consenting, or an RA re-checking a manual code,
    # must never regress the token back down to OPENED.
    advance_token_status(token, TokenStatus.OPENED)
    advance_case_on_respondent_event(token.sample_case, WorkflowStatus.S06_INVITATION_OPENED)


def validate_token(raw_token: str) -> InvitationToken:
    """Resolve and validate a raw token from the URL. Never lists or exposes
    any other case (docs/06_API_ARCHITECTURE.md "Security").

    Searches every token, not just currently-active ones, so a revoked or
    expired token still resolves to its own row -- giving the respondent a
    specific, correct reason (token_revoked/token_expired) instead of a
    generic "not found" that would also match a token that never existed.
    At the documented scale ("a few hundred live tokens at any time",
    docs/10_INVITATION_AND_CONSENT.md) a full-table hash comparison is not a
    performance concern.
    """
    for token_id, token_hash in InvitationToken.objects.values_list("id", "token_hash").iterator():
        if _verify_secret(raw_token, token_hash):
            token = InvitationToken.objects.select_related("sample_case").get(pk=token_id)
            _validate_common(token)
            return token
    raise TokenValidationError("token_invalid", "This invitation link is not valid.")


def validate_manual_code(raw_code: str) -> InvitationToken:
    rows = InvitationToken.objects.filter(manual_code_hash__isnull=False).values_list("id", "manual_code_hash")
    for token_id, code_hash in rows.iterator():
        if _verify_secret(raw_code.upper(), code_hash):
            token = InvitationToken.objects.select_related("sample_case").get(pk=token_id)
            _validate_common(token)
            return token
    raise TokenValidationError("token_invalid", "This invitation code is not valid.")


# The newer invitation is still waiting for the respondent: they have not started the questionnaire on it.
_STILL_WAITING = [TokenStatus.GENERATED, TokenStatus.SENT, TokenStatus.OPENED, TokenStatus.ELIGIBILITY_PASSED,
                  TokenStatus.CONSENTED]


def reopen_superseded_invitations(*, apply: bool = False) -> dict:
    """Switch back on the links that were replaced by a newer invitation and are still within their own dates, so a
    respondent can use whichever message they have (PI request, 2026-10-06).

    Until that day the usual way to email an organisation already sent a WhatsApp invitation was a second
    invitation, and issue_invitation() supersedes the first: 72 links already sent (WhatsApp, a few email) then
    said the invitation had expired, while the team followed up expecting them to work. The screens now send one
    invitation on every channel instead, so this repairs what had already happened.

    A link is reopened only when its case's newest invitation is still waiting (not started, submitted, revoked or
    expired) -- a revoked newer invitation was a deliberate decision, and once the questionnaire has begun a second
    working link could only produce a second submission. It returns to SENT with its own original expiry date, and
    each one gets an `invitation.reopened` audit entry. Issuing a new invitation later supersedes all of them again.
    Dry run unless `apply`."""
    now = timezone.now()
    reopened, skipped = [], []
    superseded = (
        InvitationToken.objects.filter(status=TokenStatus.EXPIRED, expires_at__gt=now)
        .select_related("sample_case").order_by("sample_case__sample_id", "issued_at")
    )
    for token in superseded:
        newest = InvitationToken.objects.filter(sample_case=token.sample_case).order_by("-issued_at").first()
        entry = {"sample_id": token.sample_case.sample_id, "token_id": token.pk, "channel": token.channel,
                 "expires_at": token.expires_at, "newest_status": newest.status}
        if newest.pk == token.pk or newest.status not in _STILL_WAITING or newest.expires_at <= now:
            skipped.append(entry)
            continue
        reopened.append(entry)
        if apply:
            with transaction.atomic():
                InvitationToken.objects.filter(pk=token.pk, status=TokenStatus.EXPIRED).update(status=TokenStatus.SENT)
                log_action("invitation.reopened", token, {
                    "sample_id": token.sample_case.sample_id, "channel": token.channel,
                    "newer_invitation": newest.pk, "reason": "replaced by a second invitation sent on another channel",
                })
    return {"reopened": reopened, "skipped": skipped, "applied": apply}


def revoke_token(token: InvitationToken, reason: str, *, revoked_by=None) -> InvitationToken:
    token.status = TokenStatus.REVOKED
    token.revoked_at = timezone.now()
    token.revoked_reason = reason
    token.save(update_fields=["status", "revoked_at", "revoked_reason"])
    log_action(
        "invitation.revoked",
        token,
        {"reason": reason, "revoked_by_id": getattr(revoked_by, "id", None)},
    )
    return token


# Funnel order this function's monotonicity guarantee is measured against.
# EXPIRED/REVOKED are deliberately excluded -- those are set by expiry
# (issue_invitation's supersession, or lazily on read) and revoke_token(),
# never through this function, and a token in either is never advanced
# further regardless of what's requested.
_TOKEN_STATUS_ORDER = [
    TokenStatus.GENERATED,
    TokenStatus.SENT,
    TokenStatus.OPENED,
    TokenStatus.ELIGIBILITY_PASSED,
    TokenStatus.CONSENTED,
    TokenStatus.SURVEY_STARTED,
    TokenStatus.SUBMITTED,
    TokenStatus.QA_PASSED,
]


def advance_token_status(token: InvitationToken, new_status: str) -> InvitationToken:
    """Advance token.status forward through the funnel (e.g. OPENED ->
    ELIGIBILITY_PASSED -> CONSENTED -> ...) as the respondent progresses --
    genuinely monotonic: never moves backward, and never off a terminal
    EXPIRED/REVOKED status. A prior version of this function docstring
    claimed monotonicity but the implementation just overwrote status
    unconditionally; harmless while every call site happened to advance
    forward, but would have silently regressed a token the moment two calls
    raced or _validate_common (below) started marking OPENED on every
    re-validation of an already-further-along token."""
    if token.status in (TokenStatus.EXPIRED, TokenStatus.REVOKED):
        return token
    try:
        current_index = _TOKEN_STATUS_ORDER.index(token.status)
        new_index = _TOKEN_STATUS_ORDER.index(new_status)
    except ValueError:
        current_index = new_index = None
    if current_index is not None and new_index is not None and new_index <= current_index:
        return token
    token.status = new_status
    fields = ["status"]
    if token.first_opened_at is None and new_index is not None and new_index >= _TOKEN_STATUS_ORDER.index(TokenStatus.OPENED):
        token.first_opened_at = timezone.now()
        fields.append("first_opened_at")
    token.save(update_fields=fields)
    return token
