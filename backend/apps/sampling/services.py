"""
Identifier generation and Main-400/Reserve-400 integrity enforcement.

docs/09_IDENTIFIER_AND_SAMPLING_CONTROL.md is the spec. AGENTS.md ground
rule 4: every invitation-issuing code path must call is_invitable() rather
than checking SampleCase.status inline elsewhere.
"""

from django.db import models, transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from apps.audit.utils import log_action

from .models import (
    ActivationReason,
    PROVINCE_CODE,
    IdentifierSequence,
    Organisation,
    ReserveStatus,
    SampleCase,
    SampleType,
    StratumDefinition,
    WorkflowStatus,
)

# Used only the first time a given province/actor_family/value_chain/
# size_class combination is seen -- an existing StratumDefinition's
# target_count is never overwritten by resolve_stratum_for_organisation().
DEFAULT_STRATUM_TARGET_COUNT = 10

# S00-S16 state-transition table (docs/09_IDENTIFIER_AND_SAMPLING_CONTROL.md).
# S12-S15 -> S16 represents "approved follow-up sequence exhausted"; the
# messaging app's reminder-sequence exhaustion check (Phase 7,
# docs/12_CONTACT_CRM_AND_MESSAGING.md) gates *when* that transition is
# offered in the UI/service layer, not whether it is structurally valid --
# this table only encodes structural validity.
WORKFLOW_TRANSITIONS: dict[str, set[str]] = {
    WorkflowStatus.S00_SELECTED_MAIN: {WorkflowStatus.S01_VERIFICATION_REQUIRED},
    WorkflowStatus.S01_VERIFICATION_REQUIRED: {
        WorkflowStatus.S02_ORGANISATION_VERIFIED,
        WorkflowStatus.S15_DUPLICATE_INACTIVE,
    },
    WorkflowStatus.S02_ORGANISATION_VERIFIED: {
        WorkflowStatus.S03_ELIGIBLE_RESPONDENT_IDENTIFIED,
        WorkflowStatus.S14_INELIGIBLE,
        WorkflowStatus.S15_DUPLICATE_INACTIVE,
    },
    # S12 from S03/S04 (PI decision, 2026-10-07): an organisation that answers NO to the "ask first" introduction
    # (apps/messaging/outreach.py) has refused before any invitation was sent. Until then a refusal had no status
    # before S05.
    # S13 from S03/S04 (PI decision, 2026-10-12): asked first, reminded, and no reply at all
    # (apps/sampling/replacement.py) -- nonresponse before any invitation was sent.
    WorkflowStatus.S03_ELIGIBLE_RESPONDENT_IDENTIFIED: {
        WorkflowStatus.S04_INVITATION_PREPARED,
        WorkflowStatus.S12_REFUSED,
        WorkflowStatus.S13_NONRESPONSE,
        WorkflowStatus.S14_INELIGIBLE,
    },
    WorkflowStatus.S04_INVITATION_PREPARED: {
        WorkflowStatus.S05_INVITATION_SENT,
        WorkflowStatus.S12_REFUSED,
        WorkflowStatus.S13_NONRESPONSE,
    },
    WorkflowStatus.S05_INVITATION_SENT: {
        WorkflowStatus.S06_INVITATION_OPENED,
        WorkflowStatus.S12_REFUSED,
        WorkflowStatus.S13_NONRESPONSE,
    },
    WorkflowStatus.S06_INVITATION_OPENED: {
        WorkflowStatus.S07_SURVEY_STARTED,
        WorkflowStatus.S12_REFUSED,
        WorkflowStatus.S13_NONRESPONSE,
    },
    WorkflowStatus.S07_SURVEY_STARTED: {
        WorkflowStatus.S08_SURVEY_SUBMITTED,
        WorkflowStatus.S12_REFUSED,
        WorkflowStatus.S13_NONRESPONSE,
    },
    WorkflowStatus.S08_SURVEY_SUBMITTED: {
        WorkflowStatus.S09_QA_QUERY,
        WorkflowStatus.S10_QA_PASSED,
    },
    WorkflowStatus.S09_QA_QUERY: {WorkflowStatus.S10_QA_PASSED},
    WorkflowStatus.S10_QA_PASSED: {WorkflowStatus.S11_COMPLETED},
    WorkflowStatus.S11_COMPLETED: set(),
    WorkflowStatus.S12_REFUSED: {WorkflowStatus.S16_RESERVE_ELIGIBLE},
    WorkflowStatus.S13_NONRESPONSE: {WorkflowStatus.S16_RESERVE_ELIGIBLE},
    WorkflowStatus.S14_INELIGIBLE: {WorkflowStatus.S16_RESERVE_ELIGIBLE},
    WorkflowStatus.S15_DUPLICATE_INACTIVE: {WorkflowStatus.S16_RESERVE_ELIGIBLE},
    WorkflowStatus.S16_RESERVE_ELIGIBLE: set(),
}


class InvalidWorkflowTransition(Exception):
    pass


def transition_workflow_status(sample_case: SampleCase, new_status: str, *, user=None) -> SampleCase:
    """Apply a validated S00-S16 transition; reject and audit-log an invalid
    one rather than silently applying it (docs/09_IDENTIFIER_AND_SAMPLING_
    CONTROL.md)."""
    if sample_case.sample_type != SampleType.MAIN:
        raise InvalidWorkflowTransition("Only MAIN cases have a workflow_status.")

    current = sample_case.workflow_status
    allowed = WORKFLOW_TRANSITIONS.get(current, set())
    if new_status not in allowed:
        log_action(
            "sampling.invalid_workflow_transition",
            sample_case,
            {"from": current, "attempted": new_status, "user_id": getattr(user, "id", None)},
        )
        raise InvalidWorkflowTransition(f"Cannot transition {current} -> {new_status}.")

    sample_case.workflow_status = new_status
    sample_case.status = new_status
    sample_case.full_clean()
    sample_case.save(update_fields=["workflow_status", "status", "updated_at"])
    if new_status == WorkflowStatus.S03_ELIGIBLE_RESPONDENT_IDENTIFIED:
        catch_up_respondent_path(sample_case, user=user)
    return sample_case


# The verification stretch a Field Coordinator may apply to many cases at once.
BULK_TRANSITIONS = {
    WorkflowStatus.S00_SELECTED_MAIN: WorkflowStatus.S01_VERIFICATION_REQUIRED,
    WorkflowStatus.S01_VERIFICATION_REQUIRED: WorkflowStatus.S02_ORGANISATION_VERIFIED,
    WorkflowStatus.S02_ORGANISATION_VERIFIED: WorkflowStatus.S03_ELIGIBLE_RESPONDENT_IDENTIFIED,
}


@transaction.atomic
def bulk_transition_workflow_status(*, from_status: str, sample_ids=None, user=None) -> list[str]:
    """Move every MAIN case at `from_status` (or just `sample_ids` among
    them) one verification step forward, each through
    transition_workflow_status() so each case keeps its own audit trail.

    Only S00 -> S01 -> S02 -> S03. All 400 imported Main cases start at S00
    and the respondent-driven statuses (S04 onward) only begin from S03;
    one at a time that was three clicks per case, around 1,200 for the
    study. Later statuses stay per-case decisions.
    """
    to_status = BULK_TRANSITIONS.get(from_status)
    if to_status is None:
        raise InvalidWorkflowTransition(f"Bulk changes are only allowed from S00, S01 or S02, not {from_status}.")
    cases = SampleCase.objects.select_for_update().filter(sample_type=SampleType.MAIN, workflow_status=from_status)
    if sample_ids is not None:
        cases = cases.filter(sample_id__in=sample_ids)
    moved = []
    for case in cases.order_by("sample_id"):
        transition_workflow_status(case, to_status, user=user)
        moved.append(case.sample_id)
    log_action("sampling.bulk_workflow_transition", _BulkStub(f"{from_status}->{to_status}"), {
        "from": from_status, "to": to_status, "count": len(moved), "user_id": getattr(user, "id", None),
    }, user=user)
    return moved


class _BulkStub:
    """The audited "object" of a bulk change: the step itself, e.g. S00->S01."""

    def __init__(self, step):
        self.pk = step


# The stretch of the workflow a respondent moves through themselves, in order.
# Every consecutive pair is a legal transition in WORKFLOW_TRANSITIONS.
RESPONDENT_PATH = [
    WorkflowStatus.S03_ELIGIBLE_RESPONDENT_IDENTIFIED,
    WorkflowStatus.S04_INVITATION_PREPARED,
    WorkflowStatus.S05_INVITATION_SENT,
    WorkflowStatus.S06_INVITATION_OPENED,
    WorkflowStatus.S07_SURVEY_STARTED,
    WorkflowStatus.S08_SURVEY_SUBMITTED,
]


def advance_case_on_respondent_event(sample_case: SampleCase, target: str) -> SampleCase:
    """Move a MAIN case forward to `target` when its respondent opens the
    link (S06), starts the questionnaire (S07) or submits it (S08).

    Until 2026-09-14 nothing did: a case reached S05 on invitation and sat
    there, so reminders kept targeting respondents who had already
    submitted, and the case page never showed progress. Steps are walked one
    legal transition at a time (a Collect submission for a case still at
    S05 passes through S06 and S07, which it genuinely did). Forward only,
    and only within the respondent path: a case not yet at S04 (verification
    steps are a researcher's call, never inferred) or already past S08 is
    left exactly as it is.
    """
    if sample_case.sample_type != SampleType.MAIN:
        return sample_case
    current = sample_case.workflow_status
    if current not in RESPONDENT_PATH or target not in RESPONDENT_PATH:
        return sample_case
    for status in RESPONDENT_PATH[RESPONDENT_PATH.index(current) + 1: RESPONDENT_PATH.index(target) + 1]:
        transition_workflow_status(sample_case, status)
    return sample_case


# How far an invitation link shows the respondent got. A revoked link proves nothing; an expired one was still sent.
_TOKEN_REACHED = {
    "GENERATED": WorkflowStatus.S05_INVITATION_SENT, "SENT": WorkflowStatus.S05_INVITATION_SENT,
    "EXPIRED": WorkflowStatus.S05_INVITATION_SENT, "OPENED": WorkflowStatus.S06_INVITATION_OPENED,
    "ELIGIBILITY_PASSED": WorkflowStatus.S06_INVITATION_OPENED, "CONSENTED": WorkflowStatus.S06_INVITATION_OPENED,
    "SURVEY_STARTED": WorkflowStatus.S07_SURVEY_STARTED, "SUBMITTED": WorkflowStatus.S08_SURVEY_SUBMITTED,
    "QA_PASSED": WorkflowStatus.S08_SURVEY_SUBMITTED,
}


def catch_up_respondent_path(sample_case: SampleCase, *, user=None) -> SampleCase:
    """Bring a verified Main case (S03 onwards) up to what its respondent has already done (2026-10-12).

    A case invited before it was verified stays where it is -- verification is a researcher's decision, never inferred
    (test_verification_is_never_inferred_from_respondent_activity). But once a researcher does verify it, its status
    must follow its invitation links. Until now it did not: hand-registered organisations invited at S00 and then moved
    to S03 by bulk verification sat at S03 holding sent, opened and even QA-passed links -- miscounted, and offered
    again to batches and "ask first" introductions as if never contacted. Only the respondent path is walked (S03-S08,
    then S10 when QA passed); never backwards, never out of S12-S16."""
    from apps.invitations.models import InvitationToken

    if sample_case.sample_type != SampleType.MAIN or sample_case.workflow_status not in RESPONDENT_PATH:
        return sample_case
    reached = [_TOKEN_REACHED[s] for s in InvitationToken.objects.filter(sample_case=sample_case)
               .exclude(status="REVOKED").values_list("status", flat=True) if s in _TOKEN_REACHED]
    if not reached:
        return sample_case
    before = sample_case.workflow_status
    advance_case_on_respondent_event(sample_case, max(reached, key=RESPONDENT_PATH.index))
    if InvitationToken.objects.filter(sample_case=sample_case, status="QA_PASSED").exists():
        advance_case_on_qa_outcome(sample_case, passed=True)
    if sample_case.workflow_status != before:
        log_action("sampling.status_caught_up", sample_case, {
            "sample_id": sample_case.sample_id, "from": before, "to": sample_case.workflow_status,
            "user_id": getattr(user, "id", None),
        }, user=user)
    return sample_case


def advance_case_on_qa_outcome(sample_case: SampleCase, *, passed: bool) -> SampleCase:
    """S08 -> S09 when QA queries a submission; S08/S09 -> S10 when a human
    accepts it. Never moves a case backwards or out of a terminal state."""
    if sample_case.sample_type != SampleType.MAIN:
        return sample_case
    current = sample_case.workflow_status
    if passed and current in (WorkflowStatus.S08_SURVEY_SUBMITTED, WorkflowStatus.S09_QA_QUERY):
        transition_workflow_status(sample_case, WorkflowStatus.S10_QA_PASSED)
    elif not passed and current == WorkflowStatus.S08_SURVEY_SUBMITTED:
        transition_workflow_status(sample_case, WorkflowStatus.S09_QA_QUERY)
    return sample_case


@transaction.atomic
def activate_reserve(reserve_case: SampleCase, *, reason: str, activated_by, evidence_note: str = "",
                     audit_extra: dict | None = None) -> SampleCase:
    """Reserve activation always requires an authorised reason, records the
    authoriser, and writes an AuditEvent in the same transaction -- never as
    separate, potentially-skipped steps (docs/09_IDENTIFIER_AND_SAMPLING_
    CONTROL.md). No "swap" escape hatch: `reason` must be one of the five
    authorised ActivationReason values, enforced by SampleCase.clean() via
    full_clean() below.
    """
    if reserve_case.sample_type != SampleType.RESERVE:
        raise ValueError("Only a RESERVE case can be activated.")
    if reserve_case.status == ReserveStatus.ACTIVATED:
        raise ValueError("This reserve case is already activated.")
    from .closure import closed_message, is_closed

    if is_closed():  # questionnaires closed: no one new is drawn in (PI, 6 Dec 2026)
        raise ValueError(closed_message() + " No Reserve is activated.")

    reserve_case.status = ReserveStatus.ACTIVATED
    reserve_case.activation_reason = reason
    reserve_case.activated_by = activated_by
    reserve_case.activated_at = timezone.now()
    reserve_case.activation_evidence_note = evidence_note
    reserve_case.full_clean()
    reserve_case.save()

    log_action(
        "reserve.activated",
        reserve_case,
        {"reason": reason, "activated_by_id": getattr(activated_by, "id", None), "sample_id": reserve_case.sample_id,
         **(audit_extra or {})},
    )
    return reserve_case


ALONGSIDE_KEY = "activated_alongside_main"
OPEN_MAIN_STATES = {"S00", "S01", "S02", "S03", "S04", "S05", "S06", "S07", None, ""}


@transaction.atomic
def activate_reserve_alongside_main(reserve_case: SampleCase, *, authorised_by, note: str) -> SampleCase:
    """Activate a Reserve while its paired Main stays open (PI decision, 27 Nov 2026).

    Four days before data lock the PI chose to contact the Reserves of Main cases that had not finished, alongside
    those Main cases rather than instead of them, to reach more completions. It is a change to the sample design, so it
    is kept apart from replacement: its own recorded reason, the PI named as authoriser, an audit entry, and a flag on
    the Reserve (ALONGSIDE_KEY) naming the Main it runs beside, so the analysis can tell a pair where both completed.
    The Main case is not touched. Refused unless: the authoriser is the PI, the Reserve is LOCKED and is the Main's own
    matched Reserve, the Main is still open (a completed or closed Main needs no Reserve), and neither is a held
    duplicate.
    """
    from apps.accounts.models import Role

    if getattr(getattr(authorised_by, "role", None), "name", None) != Role.PI_ADMIN or not authorised_by.is_active:
        raise ValueError("Only the PI authorises activating a Reserve alongside its Main.")
    if not (note or "").strip():
        raise ValueError("Record why (the PI's decision) in the note.")
    reserve = SampleCase.objects.select_for_update().get(pk=reserve_case.pk)
    if reserve.sample_type != SampleType.RESERVE or reserve.status != ReserveStatus.LOCKED:
        raise ValueError(f"{reserve.sample_id} is not a locked Reserve.")
    main = SampleCase.objects.select_for_update().filter(sample_type=SampleType.MAIN, matched_case=reserve).first()
    if main is None:
        raise ValueError(f"{reserve.sample_id} is not the matched Reserve of any Main case.")
    if main.workflow_status not in OPEN_MAIN_STATES:
        raise ValueError(f"{main.sample_id} is no longer open ({main.workflow_status}); its Reserve is not needed alongside it.")
    if "duplicate_of" in (reserve.metadata or {}) or "duplicate_of" in (main.metadata or {}):
        raise ValueError("A held duplicate is never activated.")
    main_before = (main.workflow_status, main.status, main.assigned_ra_id)
    activate_reserve(reserve, reason=ActivationReason.PI_ALONGSIDE_MAIN, activated_by=authorised_by,
                     evidence_note=f"Alongside {main.sample_id} ({main.organisation.name}), which stays open. {note}",
                     audit_extra={"alongside": main.sample_id, "main_workflow_status": main.workflow_status})
    reserve.metadata = {**(reserve.metadata or {}), ALONGSIDE_KEY: {
        "main": main.sample_id, "main_workflow_status": main.workflow_status, "at": timezone.now().isoformat(),
        "authorised_by": authorised_by.username,
    }}
    reserve.save(update_fields=["metadata", "updated_at"])
    main.refresh_from_db()
    assert (main.workflow_status, main.status, main.assigned_ra_id) == main_before  # the Main is never touched
    return reserve


class InvalidMatchedCase(ValueError):
    """Raised when a Main<->Reserve pairing would break the sample design."""


@transaction.atomic
def set_matched_case(main_case: SampleCase, reserve_case, *, changed_by) -> SampleCase:
    """Pair a Main case with the Reserve case that replaces it if it drops
    out, or clear that pairing when `reserve_case` is None.

    The 400 pairs loaded by `import_quan_register` were wired directly in
    that command; this is the path for an organisation added afterwards.
    Until Sep 2026 there was no path at all short of Django admin, and
    `matched_case` was a bare FK with no validation, so the API would
    happily pair a Main case to another Main case, or hand the same
    Reserve to two different Main cases -- which silently breaks the
    reserve lock, since activating that Reserve would appear to cover
    both.

    Enforced here rather than in the serializer so every caller goes
    through the same checks and the same audit entry.
    """
    if main_case.sample_type != SampleType.MAIN:
        raise InvalidMatchedCase("Only a MAIN case can be given a matched Reserve.")

    if reserve_case is None:
        previous = main_case.matched_case
        if previous is None:
            return main_case
        main_case.matched_case = None
        main_case.save(update_fields=["matched_case"])
        log_action(
            "sample_case.match_cleared",
            main_case,
            {
                "sample_id": main_case.sample_id,
                "previous_matched_sample_id": previous.sample_id,
                "changed_by_id": getattr(changed_by, "id", None),
            },
        )
        return main_case

    if reserve_case.sample_type != SampleType.RESERVE:
        raise InvalidMatchedCase("A matched case must be a RESERVE case.")
    if reserve_case.pk == main_case.pk:
        raise InvalidMatchedCase("A case cannot be matched to itself.")
    if reserve_case.status == ReserveStatus.ACTIVATED:
        raise InvalidMatchedCase(
            "That Reserve case has already been activated and cannot be assigned as a new match."
        )

    claimed_by = (
        SampleCase.objects.filter(matched_case=reserve_case)
        .exclude(pk=main_case.pk)
        .first()
    )
    if claimed_by is not None:
        raise InvalidMatchedCase(
            f"That Reserve case is already the match for {claimed_by.sample_id}."
        )

    main_case.matched_case = reserve_case
    main_case.save(update_fields=["matched_case"])

    log_action(
        "sample_case.matched",
        main_case,
        {
            "sample_id": main_case.sample_id,
            "matched_sample_id": reserve_case.sample_id,
            # Recorded because a cross-stratum pairing weakens the
            # stratified design -- allowed (there may be no same-stratum
            # Reserve left) but never silent.
            "same_stratum": main_case.stratum_id == reserve_case.stratum_id,
            "changed_by_id": getattr(changed_by, "id", None),
        },
    )
    return main_case


def available_reserves_for(main_case: SampleCase):
    """Reserve cases that `main_case` could legitimately be paired with:
    still LOCKED, and not already claimed by another Main case. Ordered
    same-stratum first, since a replacement is meant to preserve the
    stratified design."""
    return (
        SampleCase.objects.filter(
            sample_type=SampleType.RESERVE, status=ReserveStatus.LOCKED
        )
        .filter(Q(matched_by__isnull=True) | Q(matched_by=main_case))
        .select_related("organisation", "stratum")
        .annotate(
            same_stratum=Case(
                When(stratum_id=main_case.stratum_id, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("same_stratum", "sample_id")
        .distinct()
    )


def is_invitable(sample_case: SampleCase) -> bool:
    """The single enforcement point for the Main-400/Reserve-400 integrity
    rule (AGENTS.md ground rule 4). Every invitation-issuing code path must
    call this -- never check SampleCase.status inline elsewhere.
    """
    if sample_case.sample_type == SampleType.RESERVE:
        return sample_case.status == ReserveStatus.ACTIVATED
    return True


# Main cases contact may begin with: verified, an eligible respondent identified (S03) or an invitation prepared (S04).
CONTACT_READY_STATUSES = [WorkflowStatus.S03_ELIGIBLE_RESPONDENT_IDENTIFIED, WorkflowStatus.S04_INVITATION_PREPARED]


def contactable_cases():
    """Cases contact may begin with (2026-10-12): Main cases at S03/S04, and activated Reserves not yet invited and not
    having said no. The single place batches, the WhatsApp queue and "ask first" introductions choose from.

    A Reserve has no workflow status (SampleCase.clean() forbids one), so until 2026-10-12 every one of these filtered on
    S03/S04 and an activated Reserve could never be batched or introduced -- only invited one at a time from its case
    page. A Main case leaves S03/S04 when invited or when it refuses; a Reserve has no status to leave, so "already
    invited" (any invitation ever issued) and "said no" (a declined introduction) stand in for it. A LOCKED Reserve is
    never included (AGENTS.md rule 4)."""
    from django.db.models import Exists, OuterRef

    from apps.invitations.models import InvitationToken
    from apps.messaging.models import Outreach, OutreachStatus

    invited = InvitationToken.objects.filter(sample_case=OuterRef("pk"))
    declined = Outreach.objects.filter(sample_case=OuterRef("pk"), status=OutreachStatus.DECLINED)
    completed = InvitationToken.objects.filter(sample_case=OuterRef("pk"), status__in=["SUBMITTED", "QA_PASSED"])
    reserve = Q(sample_type=SampleType.RESERVE, status=ReserveStatus.ACTIVATED) & ~Q(Exists(invited)) & ~Q(Exists(declined))
    # A respondent who has submitted is never offered for contact again, whatever the case status says.
    return (SampleCase.objects.filter(Q(sample_type=SampleType.MAIN, workflow_status__in=CONTACT_READY_STATUSES) | reserve)
            .exclude(Exists(completed)))


def is_contactable(sample_case: SampleCase) -> bool:
    return is_invitable(sample_case) and contactable_cases().filter(pk=sample_case.pk).exists()


@transaction.atomic
def next_sequence(key: str) -> int:
    seq, _ = IdentifierSequence.objects.select_for_update().get_or_create(key=key)
    seq.last_value = models.F("last_value") + 1
    seq.save(update_fields=["last_value"])
    seq.refresh_from_db(fields=["last_value"])
    return seq.last_value


def generate_master_id(province: str) -> str:
    """MID-<province-code(2)>-<sequence(6)>, e.g. MID-HA-000418. DB-generated,
    unique within the province code -- collision structurally impossible."""
    code = PROVINCE_CODE[province]
    seq = next_sequence(f"MASTER_ID:{code}")
    return f"MID-{code}-{seq:06d}"


def generate_sample_id(year: int) -> str:
    """SID-<year(4)>-<sequence(6)>, e.g. SID-2026-000418."""
    seq = next_sequence(f"SAMPLE_ID:{year}")
    return f"SID-{year}-{seq:06d}"


def create_organisation(*, province: str, **fields) -> Organisation:
    """The only sanctioned way to create an Organisation -- generates and
    assigns master_id, which is never user-entered
    (docs/09_IDENTIFIER_AND_SAMPLING_CONTROL.md)."""
    org = Organisation(master_id=generate_master_id(province), province=province, **fields)
    org.full_clean()
    org.save()
    return org


def resolve_stratum_for_organisation(organisation: Organisation) -> StratumDefinition:
    """Get-or-create the StratumDefinition matching this organisation's own
    province/actor_family/size_class -- the approved sampling register's own
    "Stratum Allocation" sheet stratifies on exactly these three fields, not
    value_chain (2026-09-12; see StratumDefinition's docstring). A stratum is
    a derived grouping, not something an admin authors independently -- this
    lets the "register organisation + sample case" admin UI skip a separate
    stratum-picking step (and can't produce a mismatched stratum the way
    manual selection could)."""
    code = "-".join([organisation.province, organisation.actor_family, organisation.size_class])
    stratum, _ = StratumDefinition.objects.get_or_create(
        province=organisation.province,
        actor_family=organisation.actor_family,
        size_class=organisation.size_class,
        defaults={"code": code, "target_count": DEFAULT_STRATUM_TARGET_COUNT},
    )
    return stratum


def create_sample_case(
    *, organisation: Organisation, stratum, sample_type: str, year: int | None = None, **fields
) -> SampleCase:
    """The only sanctioned way to create a SampleCase -- generates and
    assigns sample_id and seeds the correct initial status for MAIN
    (S00_SELECTED_MAIN) or RESERVE (LOCKED)."""
    year = year or timezone.now().year
    if sample_type == SampleType.MAIN:
        fields.setdefault("workflow_status", WorkflowStatus.S00_SELECTED_MAIN)
        fields.setdefault("status", WorkflowStatus.S00_SELECTED_MAIN)
    else:
        fields.setdefault("status", ReserveStatus.LOCKED)

    case = SampleCase(
        sample_id=generate_sample_id(year),
        organisation=organisation,
        stratum=stratum,
        sample_type=sample_type,
        **fields,
    )
    case.full_clean()
    case.save()
    return case


class InvalidAssignment(Exception):
    pass


class _AssignmentRun:
    pk = "bulk_assignment"


@transaction.atomic
def bulk_assign_cases(*, to_user, from_user=None, from_unassigned=False, province=None, sample_ids=None,
                      limit=None, preview=False, user=None) -> list[str]:
    """Give Main cases to a Contact RA (or unassign them) in one audited step
    (added 2026-09-15). All 400 Main cases started on one shared account;
    reassigning them one case page at a time was 400 dropdowns.

    Filters narrow which cases move: their current owner (`from_user`, or
    `from_unassigned`), a province, explicit Sample IDs, and `limit` to move
    only the first N by Sample ID -- how a province with more cases than one
    RA can handle (Harare has 252) is split between several. `preview`
    returns the matching Sample IDs without changing anything.
    """
    from apps.ra.roles import ASSIGNED_CASE_ROLES

    if to_user is not None and (getattr(to_user.role, "name", None) not in ASSIGNED_CASE_ROLES or not to_user.is_active):
        raise InvalidAssignment("Cases can only be assigned to an active Contact RA or Research Assistant (calls) account.")
    if limit is not None and limit < 1:
        raise InvalidAssignment("The number of cases to move must be at least 1.")
    from .closure import QUANCollectionClosed, refuse_assignment

    try:
        refuse_assignment(to_user)
    except QUANCollectionClosed as exc:
        raise InvalidAssignment(str(exc)) from exc
    cases = SampleCase.objects.filter(sample_type=SampleType.MAIN)
    if from_unassigned:
        cases = cases.filter(assigned_ra__isnull=True)
    elif from_user is not None:
        cases = cases.filter(assigned_ra=from_user)
    if province:
        cases = cases.filter(organisation__province=province)
    if sample_ids is not None:
        cases = cases.filter(sample_id__in=sample_ids)
    if to_user is not None:
        cases = cases.exclude(assigned_ra=to_user)
    else:
        cases = cases.exclude(assigned_ra__isnull=True)
    from apps.ra.views import keep_with_finder

    cases = keep_with_finder(cases, to_user)  # a case an RA found stays with them (PI, 23 Nov 2026)
    ids = list(cases.order_by("sample_id").values_list("sample_id", flat=True))
    if limit is not None:
        ids = ids[:limit]
    if preview or not ids:
        return ids

    SampleCase.objects.select_for_update().filter(sample_id__in=ids).update(assigned_ra=to_user, updated_at=timezone.now())
    log_action("sampling.bulk_assignment", _AssignmentRun(), {
        "to": getattr(to_user, "username", None),
        "from": "unassigned" if from_unassigned else getattr(from_user, "username", "any"),
        "province": province or "all", "moved": len(ids), "sample_ids": ids, "user_id": getattr(user, "id", None),
    }, user=user)
    return ids
