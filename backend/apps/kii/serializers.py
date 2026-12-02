from rest_framework import serializers

from .models import KIIInvitationToken, KIIRecord
from .services import build_kii_coding_url, kii_form_is_configured


class KIIRecordSerializer(serializers.ModelSerializer):
    # Surfaces the current decision (or None if never recorded) so the admin
    # UI can show whether consent was already captured for this KII, rather
    # than the RA having no way to tell short of re-clicking "record" and
    # creating a duplicate ConsentRecord row.
    participation_consent_decision = serializers.CharField(
        source="participation_consent.decision", read_only=True, default=None
    )
    recording_consent_decision = serializers.CharField(
        source="recording_consent.decision", read_only=True, default=None
    )
    # kii_form_configured / coding_url are split so the frontend can tell
    # apart "nobody has set KOBO_KII_FORM_URL yet" from "it's set up, but
    # this person hasn't consented yet" -- two different messages, two
    # different people who can fix it.
    kii_form_configured = serializers.SerializerMethodField()
    coding_url = serializers.SerializerMethodField()
    # Who phones them, and the PI's QA of the interview (23 Nov 2026): shown here, changed only through
    # /ra/assign-kii/ and /kii/{id}/qa/, never by a PATCH to the record.
    assigned_ra_name = serializers.SerializerMethodField()
    found_by_name = serializers.SerializerMethodField()
    qa_by_name = serializers.SerializerMethodField()
    # "Submitted after the target was reached" (PI, 2 Dec 2026): its KII Guide arrived after KIIs closed.
    after_target = serializers.SerializerMethodField()

    class Meta:
        model = KIIRecord
        fields = [
            "id", "kii_id", "stakeholder_category", "organisation", "participant_name",
            "participant_role", "phone", "whatsapp_number", "email", "status", "preferred_mode",
            "interview_date", "duration_minutes", "interviewer", "transcript_status", "coding_status",
            "thematic_coverage_tags", "field_notes", "participation_consent_decision",
            "recording_consent_decision", "kii_form_configured", "coding_url",
            "assigned_ra", "assigned_ra_name", "found_by", "found_by_name", "qa_status", "qa_note", "qa_by_name", "qa_at",
            "after_target",
        ]
        # status/transcript_status/coding_status are read-only here on purpose (found
        # 2026-10-01 while adding the record-details edit screen, never exploited): a
        # bare PATCH to /kii/{id}/ had no restriction on them at all, so it could set
        # status=COMPLETED directly and skip mark_completed()'s recording-consent
        # check entirely. KIIStatusTransitionView / KIITranscriptStatusView /
        # KIICodingStatusView (views.py) are the only validated, audited way to
        # change these -- the same class of gap apps/sampling/serializers.py's
        # SampleCaseSerializer already documents and guards against for its own
        # status/workflow_status/activation_* fields.
        read_only_fields = [
            "id", "kii_id", "kii_form_configured", "coding_url",
            "status", "transcript_status", "coding_status",
            "assigned_ra", "assigned_ra_name", "found_by", "found_by_name", "qa_status", "qa_note", "qa_by_name", "qa_at",
            "after_target",
        ]

    def get_after_target(self, obj) -> bool:
        from .closure import after_target, closure

        if "_kii_closure" not in self.context:
            self.context["_kii_closure"] = closure()  # once per response, not per row
        if self.context["_kii_closure"] is None or obj.status != "COMPLETED":
            return False
        return after_target(obj)

    def _is_list_context(self) -> bool:
        # build_kii_coding_url() calls has_given_consent(), which always
        # issues a fresh ConsentRecord query (apps/consent/services.py
        # latest_consent -- select_related on participation_consent doesn't
        # help, since it re-queries by kii_record rather than following that
        # FK). Computing it for every row of the KII register would put back
        # exactly the one-query-per-row growth the register was fixed for
        # (README "Per-row queries" -- test_kii_register_queries_do_not_grow_
        # with_rows). Only the single-record detail page needs this field;
        # `self.parent` is the ListSerializer when DRF is rendering a list.
        return isinstance(self.parent, serializers.ListSerializer)

    def get_assigned_ra_name(self, obj):
        ra = obj.assigned_ra
        return (ra.get_full_name() or ra.username) if ra else ""

    def get_found_by_name(self, obj):
        user = obj.found_by
        return (user.get_full_name() or user.username) if user else ""

    def get_qa_by_name(self, obj):
        user = obj.qa_by
        return (user.get_full_name() or user.username) if user else ""

    def get_kii_form_configured(self, obj):
        if self._is_list_context():
            return None
        return kii_form_is_configured()

    def get_coding_url(self, obj):
        if self._is_list_context():
            return None
        return build_kii_coding_url(obj)


class KIIInvitationTokenSerializer(serializers.ModelSerializer):
    """Status/lifecycle fields only -- token_hash/manual_code_hash never
    serialized, same reasoning as invitations.InvitationTokenSerializer."""

    deliveries = serializers.SerializerMethodField()

    class Meta:
        model = KIIInvitationToken
        fields = ["id", "status", "channel", "issued_at", "expires_at", "revoked_at", "revoked_reason", "deliveries"]
        read_only_fields = fields

    def get_deliveries(self, token):
        from apps.invitations.serializers import deliveries

        return deliveries(token.provider_messages.all())
