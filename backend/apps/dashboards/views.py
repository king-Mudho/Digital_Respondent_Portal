"""
Six read-only aggregate dashboards (docs/16_DASHBOARDS_AND_REPORTING.md).
Never expose Organisation.name, Respondent.full_name, or unbanded financial
figures (docs/18_DATA_PRIVACY_AND_COMPLIANCE.md) -- every payload here is
counts/aggregates only, verified by
tests/test_dashboards.py::test_dashboards_never_expose_identifying_fields.
"""

from datetime import date

from django.conf import settings
from django.db.models import Count, Q, Sum
from rest_framework.response import Response
from rest_framework.views import APIView

from api.permissions import CanViewKIIDocumentDashboard, IsAnalystOrAdmin, IsQAOrAdmin
from apps.contacts.models import Appointment, ContactEvent, Respondent
from apps.costs.models import CostEvent
from apps.evidence.models import DocumentQAStatus, DocumentRecord
from apps.experts.services import completed_count as expert_completed
from apps.invitations.models import InvitationToken, TokenStatus
from apps.kii.closure import is_closed as kii_is_closed
from apps.kii.models import KIIQAStatus, KIIRecord, KIIStatus
from apps.kobo.models import QAStatus as SubmissionQAStatus
from apps.kobo.models import QUANSubmission
from apps.kobo.pilot import counts as pilot_counts
from apps.qa.models import QAEvent
from apps.sampling.models import SampleCase, SampleType

MAIN_TARGET = 400

# InvitationToken.status is a monotonically-advancing funnel field (see
# apps.invitations.services.advance_token_status) -- a token currently at
# CONSENTED has necessarily already been sent and opened, but an exact
# `status="SENT"` filter would never count it. "Sent" and "opened" here
# mean "reached at least this stage", i.e. the current status is this one
# or any later one in the funnel (excluding the terminal EXPIRED/REVOKED,
# which -- by this system's design -- do not retain which stage they'd
# reached before terminating).
_SENT_OR_LATER = [
    TokenStatus.SENT, TokenStatus.OPENED, TokenStatus.ELIGIBILITY_PASSED,
    TokenStatus.CONSENTED, TokenStatus.SURVEY_STARTED, TokenStatus.SUBMITTED, TokenStatus.QA_PASSED,
]
_OPENED_OR_LATER = [
    TokenStatus.OPENED, TokenStatus.ELIGIBILITY_PASSED,
    TokenStatus.CONSENTED, TokenStatus.SURVEY_STARTED, TokenStatus.SUBMITTED, TokenStatus.QA_PASSED,
]


COVERAGE_GAPS_SHOWN = 10


def coverage_gaps(limit=COVERAGE_GAPS_SHOWN):
    """The strata furthest from being covered: fewest questionnaires passed QA, then fewest cases still open to work,
    then fewest registered. Counted over Main cases and activated Reserves, as fieldwork is. Until 3 Dec 2026 this
    ranked strata by how many Main cases were registered, so a stratum already completed showed as a gap while 75
    strata with no completion went unlisted. Returns (rows, number of strata with no completion)."""
    from apps.ra.views import open_main_work

    cases = (SampleCase.objects.filter(Q(sample_type=SampleType.MAIN) | Q(sample_type=SampleType.RESERVE, status="ACTIVATED"))
             .exclude(metadata__has_key="duplicate_of").select_related("stratum"))
    passed = set(QUANSubmission.objects.filter(qa_status=SubmissionQAStatus.QA_PASSED).values_list("sample_case_id", flat=True))
    open_ids = set(open_main_work().values_list("pk", flat=True))
    strata = {}
    for c in cases:
        s = c.stratum
        row = strata.setdefault(s.code, {"province": s.province, "actor_family": s.actor_family, "size_class": s.size_class,
                                         "completed": 0, "open": 0, "registered": 0})
        row["registered"] += 1
        row["completed"] += c.pk in passed
        row["open"] += c.pk in open_ids
    ranked = sorted(strata.items(), key=lambda kv: (kv[1]["completed"], kv[1]["open"], kv[1]["registered"], kv[0]))
    return [row for _, row in ranked[:limit]], sum(1 for row in strata.values() if not row["completed"])


class ExecutiveDashboardView(APIView):
    permission_classes = [IsAnalystOrAdmin]

    def get(self, request):
        # Organisations, not forms (PI, 3 Dec 2026): a repeat form for a case already counted is shown apart.
        from apps.kobo.repeats import completed_case_count, extra_passed_forms

        quan_completed = completed_case_count()
        quan_extra_forms = extra_passed_forms()
        # Counted like questionnaires: interviews that passed QA, before KIIs closed (PI, 2 Dec 2026). Until then it
        # counted every COMPLETED record, so a rejected or queried interview still filled the target.
        from apps.kii.closure import after_target

        passed = KIIRecord.objects.filter(status=KIIStatus.COMPLETED, qa_status=KIIQAStatus.QA_PASSED)
        late = [r for r in KIIRecord.objects.filter(status=KIIStatus.COMPLETED) if after_target(r)]
        late_ids = {r.pk for r in late}
        # PI, 6 Dec 2026: interviews that arrived after KIIs closed still count once they pass QA (KII_TARGET raised
        # to match), so the tile reads 63 main + 7 pilot = 70. kii_after_target says how many of them came late.
        kii_completed = passed.count()
        documents_coded = DocumentRecord.objects.filter(qa_status=DocumentQAStatus.INCLUDED).count()
        pilot = pilot_counts()
        days_remaining = (settings.DATA_LOCK_DATE - date.today()).days
        total_cost = CostEvent.objects.aggregate(total=Sum("amount"))["total"] or 0

        gaps, without_completion = coverage_gaps()

        return Response({
            "quan_completed": quan_completed,
            "quan_extra_forms": quan_extra_forms,
            "quan_target": MAIN_TARGET,
            "kii_completed": kii_completed,
            "kii_target": settings.KII_TARGET,
            "kii_after_target": len(late_ids),
            "kii_closed": kii_is_closed(),
            "documents_coded": documents_coded,
            "documents_target": settings.DOCUMENT_TARGET,
            # The ZAS 2026 pilot strand, shown beside the main study's figures, never inside them (2026-11-08).
            "quan_pilot": pilot["quan"], "kii_pilot": pilot["kii"], "documents_pilot": pilot["documents"],
            # The ABI expert content-validation panel (2026-11-08).
            "experts_completed": expert_completed(), "experts_target": settings.EXPERT_TARGET,
            "days_remaining_to_data_lock": days_remaining,
            "data_lock_date": settings.DATA_LOCK_DATE.isoformat(),
            "fieldwork_expenditure_to_date": str(total_cost),
            "highest_risk_coverage_gaps": gaps,
            "strata_without_completion": without_completion,
        })


class SamplingDashboardView(APIView):
    permission_classes = [IsAnalystOrAdmin]

    def get(self, request):
        by_stratum = list(
            SampleCase.objects.filter(sample_type=SampleType.MAIN)
            .values("stratum__code")
            .annotate(
                verified_count=Count("id", filter=Q(organisation__verification_status="VERIFIED")),
                total=Count("id"),
            )
        )
        by_province = list(
            SampleCase.objects.filter(sample_type=SampleType.MAIN)
            .values("stratum__province")
            .annotate(count=Count("id"))
        )
        reserve_activations = list(
            SampleCase.objects.filter(sample_type=SampleType.RESERVE, status="ACTIVATED")
            .values("activation_reason")
            .annotate(count=Count("id"))
        )

        return Response({
            "main_by_province": by_province,
            "main_by_stratum": by_stratum,
            "reserve_activations_by_reason": reserve_activations,
        })


class ContactDashboardView(APIView):
    permission_classes = [IsAnalystOrAdmin]

    def get(self, request):
        organisations_verified = SampleCase.objects.filter(
            sample_type=SampleType.MAIN, organisation__verification_status="VERIFIED"
        ).count()
        eligible_respondents = Respondent.objects.filter(is_eligible=True).count()
        invitations_sent = InvitationToken.objects.filter(status__in=_SENT_OR_LATER).count()
        invitations_opened = InvitationToken.objects.filter(status__in=_OPENED_OR_LATER).count()
        appointments_upcoming = Appointment.objects.filter(status__in=["REQUESTED", "CONFIRMED"]).count()
        refusals = ContactEvent.objects.filter(outcome="REFUSED").count()
        unreachable = ContactEvent.objects.filter(outcome="WRONG_NUMBER").count()

        return Response({
            "organisations_verified": organisations_verified,
            "eligible_respondents_identified": eligible_respondents,
            "invitations_sent": invitations_sent,
            "invitations_opened": invitations_opened,
            "appointments_upcoming": appointments_upcoming,
            "refusals": refusals,
            "unreachable_cases": unreachable,
        })


class QADashboardView(APIView):
    permission_classes = [IsQAOrAdmin]

    def get(self, request):
        today_count = QUANSubmission.objects.filter(submitted_at__date=date.today()).count()
        cumulative = QUANSubmission.objects.count()
        mode_distribution = dict(
            QUANSubmission.objects.values_list("administration_mode").annotate(count=Count("id"))
        )
        qa_queue_open = QUANSubmission.objects.filter(
            qa_status__in=[SubmissionQAStatus.PENDING, SubmissionQAStatus.QUERY]
        ).count()

        return Response({
            "submissions_today": today_count,
            "submissions_cumulative": cumulative,
            "mode_distribution": mode_distribution,
            "qa_queue_open": qa_queue_open,
            "qa_events_recorded": QAEvent.objects.count(),
        })


class KIIDocumentDashboardView(APIView):
    permission_classes = [CanViewKIIDocumentDashboard]

    def get(self, request):
        kii_by_status = dict(KIIRecord.objects.values_list("status").annotate(count=Count("id")))
        kii_by_category = list(
            KIIRecord.objects.values("stakeholder_category").annotate(count=Count("id"))
        )
        documents_by_type = dict(DocumentRecord.objects.values_list("document_type").annotate(count=Count("id")))
        documents_by_qa_status = dict(DocumentRecord.objects.values_list("qa_status").annotate(count=Count("id")))

        return Response({
            "kii_completed": kii_by_status.get(KIIStatus.COMPLETED, 0),
            "kii_target": settings.KII_TARGET,
            "kii_by_status": kii_by_status,
            "kii_by_stakeholder_category": kii_by_category,
            "documents_by_type": documents_by_type,
            "documents_by_qa_status": documents_by_qa_status,
            "documents_target": settings.DOCUMENT_TARGET,
            "kii_pilot": pilot_counts()["kii"], "documents_pilot": pilot_counts()["documents"],
            "experts_completed": expert_completed(), "experts_target": settings.EXPERT_TARGET,
        })


class CostDashboardView(APIView):
    permission_classes = [IsAnalystOrAdmin]

    def get(self, request):
        from apps.costs.models import CostCategory

        labels = dict(CostCategory.choices)
        by_category = [{**row, "label": labels.get(row["category"], row["category"])} for row in
                       CostEvent.objects.values("category").annotate(total=Sum("amount"), count=Count("id")).order_by("-total")]
        total_cost = CostEvent.objects.aggregate(total=Sum("amount"))["total"] or 0
        from apps.kobo.repeats import completed_case_count

        qa_passed_count = completed_case_count()  # per organisation completed, not per form (3 Dec 2026)
        kii_completed_count = KIIRecord.objects.filter(status=KIIStatus.COMPLETED).count()

        cost_per_qa_passed = float(total_cost) / qa_passed_count if qa_passed_count else None
        cost_per_kii = float(total_cost) / kii_completed_count if kii_completed_count else None

        return Response({
            "total_cost": str(total_cost),
            "cost_by_category": by_category,
            "cost_per_qa_passed_quan": cost_per_qa_passed,
            "cost_per_completed_kii": cost_per_kii,
        })


class TwilioBalanceView(APIView):
    """GET /api/v1/dashboards/twilio-balance/ -- the Twilio balance, recent spending and how long it lasts (22 Nov 2026,
    twilio_client.account_balance). The same people who see the Cost screen."""

    permission_classes = [IsAnalystOrAdmin]

    def get(self, request):
        from apps.messaging.twilio_client import account_balance

        return Response(account_balance())


class ReportsOverviewView(APIView):
    """GET /api/v1/reports/overview/?range=7|30|90|all -- the Reports screen's
    analytics in one payload (apps.dashboards.reports). Counts and rates
    only; cached for a minute per range."""

    permission_classes = [IsAnalystOrAdmin]

    def get(self, request):
        from .reports import build_report

        return Response(build_report(request.query_params.get("range", "30")))


class ReportsPdfView(APIView):
    """GET /api/v1/reports/overview/pdf/?range=7|30|90|all -- the Reports screen as a PDF to circulate (PI, 5 Dec 2026).
    The same payload as the screen, so the two never disagree; counts and rates only. Audited as a download."""

    permission_classes = [IsAnalystOrAdmin]

    def get(self, request):
        from django.http import HttpResponse
        from django.utils import timezone

        from apps.audit.utils import log_action

        from .report_pdf import build_report_pdf
        from .reports import RANGES, build_report

        range_key = request.query_params.get("range", "30")
        range_key = range_key if range_key in RANGES else "30"
        response = HttpResponse(build_report_pdf(build_report(range_key)), content_type="application/pdf")
        name = f"ABF-FST_Fieldwork_Report_{timezone.localdate():%Y-%m-%d}_{'all-time' if range_key == 'all' else range_key + 'd'}.pdf"
        response["Content-Disposition"] = f'attachment; filename="{name}"'
        log_action("reports.pdf_downloaded", request.user, {"range": range_key}, user=request.user)
        return response
