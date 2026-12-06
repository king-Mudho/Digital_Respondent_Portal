from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import generics
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from api.permissions import CanViewSampleCases, IsFieldCoordinatorOrAdmin
from api.phone_search import PhoneSearchFilter

from .models import Organisation, SampleCase, SampleType
from .serializers import (
    OrganisationSerializer,
    OrganisationUpdateSerializer,
    ReserveActivationSerializer,
    SampleCaseSerializer,
    WorkflowTransitionSerializer,
)
from .services import (
    InvalidAssignment,
    InvalidMatchedCase,
    InvalidWorkflowTransition,
    activate_reserve,
    available_reserves_for,
    bulk_assign_cases,
    bulk_transition_workflow_status,
    create_organisation,
    create_sample_case,
    resolve_stratum_for_organisation,
    set_matched_case,
    transition_workflow_status,
)


def _scope_to_assigned_cases_for_contact_ra(request, queryset):
    """Contact RA's "assigned cases" grant (docs/18) -- every other role
    that reaches this point (Field Coordinator/Admin/Supervisor) sees the
    unfiltered queryset; CanViewSampleCases has already refused write
    access for Contact RA, this only narrows *which* cases it can read."""
    from apps.ra.roles import assigned_cases_only

    if assigned_cases_only(request.user):  # Contact RA, and Research Assistant (calls) since 2026-11-08
        return queryset.filter(assigned_ra=request.user)
    return queryset


class SampleCaseListCreateView(generics.ListCreateAPIView):
    """GET/POST /api/v1/sample-cases/ -- list / import Main-400 & Reserve-400
    (docs/06_API_ARCHITECTURE.md). CanViewSampleCases: Contact RA and
    Supervisor get read-only (GET) access; only Field Coordinator/Admin can
    POST. Contact RA's GET is further scoped to its assigned cases only."""

    permission_classes = [CanViewSampleCases]
    serializer_class = SampleCaseSerializer
    filterset_fields = ["sample_type", "status", "workflow_status", "stratum__province"]
    search_fields = ["sample_id", "organisation__name", "organisation__master_id"]
    filter_backends = [DjangoFilterBackend, PhoneSearchFilter]
    phone_search_fields = ["respondents__phone", "respondents__whatsapp_number"]

    def get_queryset(self):
        # Everything SampleCaseSerializer reads; this list ran 2 extra queries per row.
        queryset = SampleCase.objects.select_related(
            "organisation", "stratum", "assigned_ra", "matched_case__organisation"
        ).order_by("sample_id")
        return _scope_to_assigned_cases_for_contact_ra(self.request, queryset)

    def create(self, request, *args, **kwargs):
        # A "stratum" is a derived grouping of the organisation's own
        # province/actor_family/size_class, not something worth
        # asking an admin to pick separately -- auto-resolve it (get-or-
        # create) when the caller doesn't supply one, so the "register
        # organisation + sample case" admin UI can skip that step entirely.
        data = dict(request.data)
        organisation_id = data.get("organisation")
        # One sample case per organisation (22 Nov 2026): the Organisations screen offered "Create sample case" on every
        # row, including the 875 organisations already in the sample, so one click made a second questionnaire case
        # for the same organisation. Main and Reserve are different organisations, never two cases of one.
        org_ref = str(request.data.get("organisation") or "")
        existing = SampleCase.objects.filter(organisation_id=org_ref).values_list("sample_id", flat=True).first()             if org_ref.isdigit() else None
        if existing:
            return Response({"error": {"code": "already_sampled", "message": (
                f"This organisation already has sample case {existing}. Open that case instead of creating another."),
                "field_errors": {}}}, status=409)
        if not data.get("stratum") and organisation_id:
            organisation = get_object_or_404(Organisation, pk=organisation_id)
            data["stratum"] = resolve_stratum_for_organisation(organisation).id
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        # Sample_id/status/workflow_status must come from create_sample_case()
        # (docs/09_IDENTIFIER_AND_SAMPLING_CONTROL.md) -- ModelSerializer's
        # default .create() would leave sample_id unset since it's read-only.
        case = create_sample_case(
            organisation=serializer.validated_data["organisation"],
            stratum=serializer.validated_data["stratum"],
            sample_type=serializer.validated_data["sample_type"],
            year=int(data["year"]) if data.get("year") else None,
        )
        return Response(SampleCaseSerializer(case).data, status=201)


class SampleCaseDetailView(generics.RetrieveUpdateAPIView):
    """GET/PATCH /api/v1/sample-cases/{sample_id}/. Contact RA's GET is
    scoped to its assigned cases -- a case assigned to someone else 404s
    rather than 403s, so its existence isn't leaked either."""

    permission_classes = [CanViewSampleCases]
    serializer_class = SampleCaseSerializer
    lookup_field = "sample_id"

    def get_queryset(self):
        queryset = SampleCase.objects.select_related("organisation", "stratum", "assigned_ra", "matched_case__organisation")
        return _scope_to_assigned_cases_for_contact_ra(self.request, queryset)

    def perform_update(self, serializer):
        # matched_case must go through set_matched_case(), which validates
        # the pairing and writes the audit entry. A bare PATCH would let a
        # caller pair a Main to another Main, or hand one Reserve to two
        # Main cases -- silently breaking the reserve lock.
        if "matched_case" in serializer.validated_data:
            try:
                set_matched_case(
                    serializer.instance,
                    serializer.validated_data.pop("matched_case"),
                    changed_by=self.request.user,
                )
            except InvalidMatchedCase as exc:
                raise DRFValidationError({"matched_case": [str(exc)]}) from exc
        # organisation/stratum/sample_type can't be read-only on the serializer
        # itself (SampleCaseListCreateView.create() needs them writable to build
        # a case at all) -- found 2026-10-01 while adding the case-edit screen: a
        # bare PATCH here had no handling at all, unlike matched_case above, so it
        # could silently reassign a Sample ID to a different organisation or flip
        # a case between MAIN and RESERVE, with no validation and no audit trail.
        # Dropped on update the same way matched_case is popped out above --
        # correcting an organisation's own details goes through
        # OrganisationDetailView instead, never through this endpoint.
        for locked_field in ("organisation", "stratum", "sample_type"):
            serializer.validated_data.pop(locked_field, None)
        # A case an RA found stays with them (PI, 23 Nov 2026), on this page as in every bulk move.
        finder = serializer.instance.found_by
        if serializer.validated_data.get("assigned_ra") is not None:
            from .closure import QUANCollectionClosed, refuse_assignment

            try:
                refuse_assignment(serializer.validated_data["assigned_ra"])
            except QUANCollectionClosed as exc:
                raise DRFValidationError({"assigned_ra": [str(exc)]}) from exc
        if "assigned_ra" in serializer.validated_data and finder is not None and serializer.validated_data["assigned_ra"] != finder:
            raise DRFValidationError({"assigned_ra": [
                f"{finder.get_full_name() or finder.username} found this organisation, so it stays with them."]})
        serializer.save()


class AvailableReservesView(APIView):
    """GET /api/v1/sample-cases/{sample_id}/available-reserves/ -- the
    Reserve cases this Main case may be paired with (still LOCKED, not
    already claimed by another Main), same stratum first. Backs the
    "Matched Reserve case" picker on the case detail page."""

    permission_classes = [IsFieldCoordinatorOrAdmin]

    def get(self, request, sample_id):
        main_case = get_object_or_404(
            SampleCase.objects.select_related("stratum"), sample_id=sample_id
        )
        if main_case.sample_type != SampleType.MAIN:
            return Response(
                {"error": {"code": "not_a_main_case", "message": "Only a MAIN case has a matched Reserve.", "field_errors": {}}},
                status=400,
            )

        candidates = available_reserves_for(main_case)[:200]
        return Response({"results": [
            {
                "id": c.id,
                "sample_id": c.sample_id,
                "organisation_name": c.organisation.name,
                "stratum_code": c.stratum.code,
                "same_stratum": c.stratum_id == main_case.stratum_id,
            }
            for c in candidates
        ]})


class OrganisationListCreateView(generics.ListCreateAPIView):
    """GET/POST /api/v1/organisations/ -- register a new organisation
    (Master_ID generated server-side, never user-entered) and list existing
    ones, e.g. for the "register organisation + sample case" admin UI."""

    permission_classes = [CanViewSampleCases]
    serializer_class = OrganisationSerializer
    filterset_fields = ["province", "actor_family", "size_class", "verification_status"]
    search_fields = ["name", "master_id", "district"]
    filter_backends = [DjangoFilterBackend, PhoneSearchFilter]
    phone_search_fields = ["sample_cases__respondents__phone", "sample_cases__respondents__whatsapp_number"]

    def get_queryset(self):
        return Organisation.objects.prefetch_related("sample_cases").order_by("name")

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        organisation = create_organisation(**serializer.validated_data)
        return Response(OrganisationSerializer(organisation).data, status=201)


class OrganisationDetailView(generics.RetrieveUpdateAPIView):
    """GET/PATCH /api/v1/organisations/{id}/ -- correcting an already-saved
    organisation's own details (e.g. its name), same CanViewSampleCases
    permission as the list/create view. PATCH uses the narrower
    OrganisationUpdateSerializer (see its docstring for why province/
    actor_family/size_class aren't writable here); GET still returns every
    field via OrganisationSerializer so the screen can show them."""

    permission_classes = [CanViewSampleCases]
    queryset = Organisation.objects.all()

    def get_serializer_class(self):
        return OrganisationSerializer if self.request.method == "GET" else OrganisationUpdateSerializer

    EDITABLE = ("name", "entity_type", "district", "value_chain")

    def update(self, request, *args, **kwargs):
        from django.utils import timezone

        from apps.audit.utils import log_action

        organisation = self.get_object()
        before = {f: getattr(organisation, f) for f in self.EDITABLE}
        super().update(request, *args, **kwargs)
        organisation.refresh_from_db()
        changed = [f for f in self.EDITABLE if getattr(organisation, f) != before[f]]
        if changed:
            # Until 20 Nov 2026 an edit here left no trace, so a register organisation could be renamed with nobody able
            # to say who did it or what it was called. The old name is now kept on the record, and every change audited.
            if "name" in changed:
                meta = dict(organisation.metadata or {})
                meta.setdefault("former_names", []).append(
                    {"name": before["name"], "until": timezone.now().isoformat(), "by": request.user.username})
                organisation.metadata = meta
                organisation.save(update_fields=["metadata", "updated_at"])
            log_action("sampling.organisation_updated", organisation, {
                "master_id": organisation.master_id, "fields": changed, "user_id": request.user.id,
                **({"from": before["name"], "to": organisation.name} if "name" in changed else {}),
            }, user=request.user)
        # Always answer with the full read shape, including the fields the
        # update serializer deliberately left out -- the screen re-renders
        # from this response and needs province/actor_family/size_class to
        # keep showing them.
        return Response(OrganisationSerializer(organisation).data)


class ReserveActivateView(APIView):
    """POST /api/v1/sample-cases/{sample_id}/activate-reserve/ -- requires
    activation_reason (docs/06_API_ARCHITECTURE.md)."""

    permission_classes = [IsFieldCoordinatorOrAdmin]

    def post(self, request, sample_id):
        try:
            reserve_case = SampleCase.objects.get(sample_id=sample_id)
        except SampleCase.DoesNotExist:
            return Response({"error": {"code": "not_found", "message": "No such SampleCase.", "field_errors": {}}}, status=404)

        serializer = ReserveActivationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            activated = activate_reserve(
                reserve_case,
                reason=serializer.validated_data["activation_reason"],
                activated_by=request.user,
                evidence_note=serializer.validated_data.get("activation_evidence_note", ""),
            )
        except ValueError as exc:
            return Response({"error": {"code": "activation_failed", "message": str(exc), "field_errors": {}}}, status=400)
        except ValidationError as exc:
            return Response({"error": {"code": "invalid_reason", "message": str(exc), "field_errors": {}}}, status=400)

        return Response(SampleCaseSerializer(activated).data)


class WorkflowTransitionView(APIView):
    """POST /api/v1/sample-cases/{sample_id}/transition/ -- the only sanctioned
    way to change a MAIN case's workflow_status. Routes through
    sampling.services.transition_workflow_status(), which validates the
    S00-S16 state machine and audit-logs a rejected attempt
    (docs/09_IDENTIFIER_AND_SAMPLING_CONTROL.md, AGENTS.md ground rule 4).
    """

    permission_classes = [IsFieldCoordinatorOrAdmin]

    def post(self, request, sample_id):
        sample_case = get_object_or_404(SampleCase, sample_id=sample_id)
        serializer = WorkflowTransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            updated = transition_workflow_status(
                sample_case, serializer.validated_data["workflow_status"], user=request.user
            )
        except InvalidWorkflowTransition as exc:
            return Response({"error": {"code": "invalid_transition", "message": str(exc), "field_errors": {}}}, status=400)

        return Response(SampleCaseSerializer(updated).data)


class BulkWorkflowTransitionView(APIView):
    """POST /api/v1/sample-cases/bulk-transition/ {from_status, sample_ids?}
    -- moves Main cases one verification step (S00->S01->S02->S03) at once."""

    permission_classes = [IsFieldCoordinatorOrAdmin]

    def post(self, request):
        sample_ids = request.data.get("sample_ids")
        if sample_ids is not None and not isinstance(sample_ids, list):
            return Response({"error": {"code": "invalid_input", "message": "sample_ids must be a list.", "field_errors": {}}}, status=400)
        try:
            moved = bulk_transition_workflow_status(
                from_status=request.data.get("from_status", ""), sample_ids=sample_ids, user=request.user,
            )
        except InvalidWorkflowTransition as exc:
            return Response({"error": {"code": "invalid_transition", "message": str(exc), "field_errors": {}}}, status=400)
        return Response({"moved": len(moved), "sample_ids": moved})


class BulkAssignmentView(APIView):
    """POST /api/v1/sample-cases/bulk-assign/
    {to_ra: id|null, from: "any"|"unassigned"|id, province?, limit?, sample_ids?, preview?}
    -- hand Main cases to a Contact RA in bulk. `preview: true` returns the
    count that would move without moving anything."""

    permission_classes = [IsFieldCoordinatorOrAdmin]

    def post(self, request):
        from apps.accounts.models import User

        def bad(message):
            return Response({"error": {"code": "invalid_input", "message": message, "field_errors": {}}}, status=400)

        data = request.data
        try:
            to_user = None if data.get("to_ra") in (None, "") else User.objects.get(pk=int(data["to_ra"]))
            source = data.get("from", "any")
            from_user = None if source in ("any", "unassigned", None, "") else User.objects.get(pk=int(source))
            limit = None if data.get("limit") in (None, "") else int(data["limit"])
        except (User.DoesNotExist, TypeError, ValueError):
            return bad("Unknown account or an invalid number.")
        sample_ids = data.get("sample_ids")
        if sample_ids is not None and not isinstance(sample_ids, list):
            return bad("sample_ids must be a list.")
        try:
            ids = bulk_assign_cases(
                to_user=to_user, from_user=from_user, from_unassigned=source == "unassigned",
                province=data.get("province") or None, sample_ids=sample_ids, limit=limit,
                preview=bool(data.get("preview")), user=request.user,
            )
        except InvalidAssignment as exc:
            return bad(str(exc))
        return Response({"count": len(ids), "moved": 0 if data.get("preview") else len(ids), "sample_ids": ids})


class RecordWithdrawalView(APIView):
    """POST /api/v1/sample-cases/{sample_id}/withdraw/ {reason, method?} --
    a participant withdrew by phone, WhatsApp or in person."""

    permission_classes = [IsFieldCoordinatorOrAdmin]

    def post(self, request, sample_id):
        from apps.consent.models import ConsentMethod
        from apps.consent.withdrawal import AlreadyWithdrawn, record_withdrawal

        sample_case = get_object_or_404(SampleCase, sample_id=sample_id)
        method = request.data.get("method") or ConsentMethod.VERBAL_RA_RECORDED
        if method not in ConsentMethod.values:
            return Response({"error": {"code": "invalid_input", "message": "Unknown method.", "field_errors": {}}}, status=400)
        try:
            summary = record_withdrawal(
                sample_case, reason=request.data.get("reason", ""), method=method, recorded_by=request.user,
            )
        except AlreadyWithdrawn as exc:
            return Response({"error": {"code": "already_withdrawn", "message": str(exc), "field_errors": {}}}, status=409)
        except ValueError as exc:
            return Response({"error": {"code": "invalid_input", "message": str(exc), "field_errors": {}}}, status=400)
        return Response(summary, status=201)


# --- Automatic Reserve replacement (apps/sampling/replacement.py, 2026-10-12) ---------------------------------------

def _replacement_state(reserve) -> dict:
    """Where contact with an automatically activated Reserve stands, in words for the Reserve screen."""
    from apps.messaging.models import OutreachStatus

    from .replacement import META_KEY

    labels = {
        OutreachStatus.INTRO_SENT: "Introduced on WhatsApp, waiting for a reply",
        OutreachStatus.REMINDED: "Introduced and reminded, waiting for a reply",
        OutreachStatus.ACCEPTED: "Said yes: invitation link sent",
        OutreachStatus.DECLINED: "Said no",
        OutreachStatus.NO_REPLY: "No reply: phone them",
        OutreachStatus.NOT_DELIVERED: "Introduction could not be delivered",
    }
    outreach = reserve.outreaches.order_by("-intro_sent_at").first()
    note = (reserve.metadata or {}).get(META_KEY, {}).get("contact_note", "")
    if outreach:
        return {"state": outreach.status, "label": labels.get(outreach.status, outreach.get_status_display()), "note": ""}
    if note.startswith("No mobile"):
        return {"state": "NEEDS_CONTACT", "label": "Needs contact details", "note": note}
    return {"state": "WAITING", "label": "Waiting to be introduced", "note": note}


class ReplacementView(APIView):
    """GET /api/v1/reserve-replacement/ -- the automatic replacement policy, how many Main cases it would replace now,
    and the Reserves it activated. PI, Field Coordinator; Supervisor reads.
    PUT {enabled, triggers, daily_max} -- PI only. Switching it on records the PI as the standing authoriser named on
    every automatic activation (AGENTS.md rule 4); every change is audited."""

    def get_permissions(self):
        from api.permissions import IsAdminOnly

        return [IsAdminOnly()] if self.request.method == "PUT" else [IsFieldCoordinatorOrAdmin()]

    def _payload(self):
        from .models import ReplacementPolicy, ReplacementTrigger, ReserveStatus
        from .replacement import META_KEY, due

        policy = ReplacementPolicy.current()
        reserves = (SampleCase.objects.filter(sample_type=SampleType.RESERVE, status=ReserveStatus.ACTIVATED, metadata__has_key=META_KEY)
                    .select_related("organisation", "activated_by").order_by("-activated_at")[:300])
        by = policy.enabled_by
        return {
            "policy": {
                "enabled": policy.enabled, "triggers": policy.triggers, "daily_max": policy.daily_max,
                "enabled_by": (by.get_full_name() or by.username) if by else "", "enabled_at": policy.enabled_at,
            },
            "trigger_choices": [{"value": v, "label": label} for v, label in ReplacementTrigger.choices],
            # What the next morning run would replace if these triggers were on -- shown even while off.
            "due_now": len(due(policy)) if policy.triggers else 0,
            "replacements": [{
                "reserve": r.sample_id, "organisation": r.organisation.name, "replaces": r.metadata[META_KEY].get("replaces", ""),
                "trigger": r.metadata[META_KEY].get("trigger", ""), "reason": r.get_activation_reason_display(),
                "activated_at": r.activated_at, "evidence": r.activation_evidence_note, **_replacement_state(r),
            } for r in reserves],
        }

    def get(self, request):
        return Response(self._payload())

    def put(self, request):
        from django.utils import timezone

        from apps.audit.utils import log_action

        from .models import ReplacementPolicy, ReplacementTrigger

        policy = ReplacementPolicy.current()
        triggers = request.data.get("triggers", policy.triggers)
        if not isinstance(triggers, list) or any(t not in ReplacementTrigger.values for t in triggers):
            return Response({"error": {"code": "bad_triggers", "message": "Choose triggers from the list.", "field_errors": {}}}, status=400)
        try:
            daily_max = int(request.data.get("daily_max", policy.daily_max))
        except (TypeError, ValueError):
            daily_max = -1
        if not 1 <= daily_max <= 100:
            return Response({"error": {"code": "bad_daily_max", "message": "The daily limit must be between 1 and 100.", "field_errors": {}}}, status=400)
        enabled = bool(request.data.get("enabled", policy.enabled))
        if enabled and not triggers:
            return Response({"error": {"code": "no_triggers", "message": "Tick at least one outcome before switching it on.", "field_errors": {}}}, status=400)
        before = {"enabled": policy.enabled, "triggers": policy.triggers, "daily_max": policy.daily_max,
                  "enabled_by_id": policy.enabled_by_id}
        if enabled and not policy.enabled:
            policy.enabled_by, policy.enabled_at = request.user, timezone.now()
        policy.enabled, policy.triggers, policy.daily_max = enabled, sorted(set(triggers)), daily_max
        policy.save()
        log_action("reserve.auto_policy_changed", policy, {
            "before": before, "after": {"enabled": policy.enabled, "triggers": policy.triggers, "daily_max": policy.daily_max,
                                        "enabled_by_id": policy.enabled_by_id},
        }, user=request.user)
        return Response(self._payload())
