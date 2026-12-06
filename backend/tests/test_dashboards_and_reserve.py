"""
docs/22_TESTING_STRATEGY.md: "explicitly assert every dashboard/aggregate
endpoint response never contains Organisation.name, Respondent.full_name,
or unbanded amounts." Plus reserve-activation integrity
(docs/28_DEFINITION_OF_DONE.md: audited, requires an authorised reason).
"""

import json

import pytest
from rest_framework.test import APIClient

from apps.accounts.models import Role, User
from apps.sampling.models import ActivationReason, ReserveStatus


@pytest.fixture
def admin_user(db):
    role, _ = Role.objects.get_or_create(name=Role.PI_ADMIN)
    user = User.objects.create_user(username="admin", password="testpass123", role=role)
    return user


@pytest.fixture
def auth_client(admin_user):
    client = APIClient()
    client.force_authenticate(user=admin_user)
    return client


DASHBOARD_URLS = [
    "/api/v1/dashboards/executive/",
    "/api/v1/dashboards/sampling/",
    "/api/v1/dashboards/contact/",
    "/api/v1/dashboards/qa/",
    "/api/v1/dashboards/kii-documents/",
    "/api/v1/dashboards/cost/",
]


@pytest.mark.parametrize("url", DASHBOARD_URLS)
def test_dashboard_never_exposes_identifying_fields(auth_client, url, main_case):
    response = auth_client.get(url)
    assert response.status_code == 200
    body = json.dumps(response.json())
    assert main_case.organisation.name not in body
    assert "full_name" not in body
    assert "Test Organisation" not in body


def test_all_dashboards_return_200_for_admin(auth_client, main_case):
    for url in DASHBOARD_URLS:
        response = auth_client.get(url)
        assert response.status_code == 200, url


def test_dashboards_reject_unauthenticated(main_case):
    client = APIClient()
    for url in DASHBOARD_URLS:
        response = client.get(url)
        assert response.status_code in (401, 403), url


# --- Contact dashboard: invitation funnel counting ---------------------------

def test_invitations_sent_and_opened_count_tokens_past_that_stage_too(auth_client, main_case):
    """Regression: InvitationToken.status is a monotonically-advancing
    funnel field (apps.invitations.services.advance_token_status) -- a
    token currently at CONSENTED has necessarily already been sent and
    opened. The dashboard used to filter on an exact status match, so a
    token that had progressed past SENT/OPENED silently fell out of both
    counts -- "Invitations Opened" showed 0 for the entire session even
    after real tokens were genuinely opened and consented."""
    from apps.invitations.models import TokenStatus
    from apps.invitations.services import advance_token_status, issue_invitation
    from apps.sampling.models import ActorFamily, Province, SampleType, SizeClass
    from apps.sampling.services import create_organisation, create_sample_case

    # main_case's own token stays at SENT (never opened).
    issue_invitation(main_case)

    org2 = create_organisation(
        province=Province.HARARE, name="Second Test Org", entity_type="Cooperative",
        district="Harare", actor_family=ActorFamily.PRODUCER_PRIMARY, value_chain="Horticulture",
        size_class=SizeClass.SME,
    )
    case2 = create_sample_case(organisation=org2, stratum=main_case.stratum, sample_type=SampleType.MAIN, year=2026)
    _, _, token2 = issue_invitation(case2)
    advance_token_status(token2, TokenStatus.CONSENTED)

    resp = auth_client.get("/api/v1/dashboards/contact/")
    assert resp.status_code == 200
    assert resp.data["invitations_sent"] == 2  # SENT case + CONSENTED case
    assert resp.data["invitations_opened"] == 1  # only the CONSENTED case counts as "opened or later"


# --- Reserve activation ------------------------------------------------------

def test_reserve_activation_requires_authorised_reason(auth_client, locked_reserve_case):
    url = f"/api/v1/sample-cases/{locked_reserve_case.sample_id}/activate-reserve/"
    response = auth_client.post(url, {"activation_reason": "NOT_A_REAL_REASON"})
    assert response.status_code == 400
    locked_reserve_case.refresh_from_db()
    assert locked_reserve_case.status == ReserveStatus.LOCKED


def test_reserve_activation_succeeds_and_is_audited(auth_client, admin_user, locked_reserve_case):
    from apps.audit.models import AuditEvent

    url = f"/api/v1/sample-cases/{locked_reserve_case.sample_id}/activate-reserve/"
    response = auth_client.post(url, {
        "activation_reason": ActivationReason.NONRESPONSE_EXHAUSTED,
        "activation_evidence_note": "Main case exhausted the Day 0/2/4-5/7 sequence with no contact.",
    })
    assert response.status_code == 200

    locked_reserve_case.refresh_from_db()
    assert locked_reserve_case.status == ReserveStatus.ACTIVATED
    assert locked_reserve_case.activated_by_id == admin_user.id
    assert locked_reserve_case.activated_at is not None
    event = AuditEvent.objects.get(action="reserve.activated")
    # Regression: apps.audit.middleware.AuditContextMiddleware used to read
    # request.user at middleware entry, before DRF's JWTAuthentication ran
    # during view dispatch -- every AuditEvent was attributed to no one
    # (None -> rendered "system" in the UI) regardless of who was signed in.
    assert event.user_id == admin_user.id


def test_activated_reserve_can_now_be_invited(auth_client, locked_reserve_case):
    from apps.invitations.services import issue_invitation

    url = f"/api/v1/sample-cases/{locked_reserve_case.sample_id}/activate-reserve/"
    auth_client.post(url, {"activation_reason": ActivationReason.REFUSAL})

    locked_reserve_case.refresh_from_db()
    raw_token, _, _ = issue_invitation(locked_reserve_case)
    assert raw_token


def test_the_document_target_is_a_setting_not_a_literal(auth_client, settings):
    """PI, 25 Oct 2026: 108 coded documents replaced the planned 50-75 range; 8 Nov 2026: 121, adding the 13 coded in
    the ZAS 2026 pilot; 26 Nov 2026: 136 (123 main + 13 pilot); 6 Dec 2026: 140 (127 main + 13 pilot). A methodology number lives in config (AGENTS.md rule 7), so the dashboards read DOCUMENT_TARGET
    and changing it needs no code change."""
    assert auth_client.get("/api/v1/dashboards/executive/").json()["documents_target"] == 140
    settings.DOCUMENT_TARGET = 120
    for url in ("/api/v1/dashboards/executive/", "/api/v1/dashboards/kii-documents/"):
        assert auth_client.get(url).json()["documents_target"] == 120, url
    assert auth_client.get("/api/v1/reports/overview/").json()["kpis"]["documents_target"] == 120


def test_data_lock_date_comes_from_settings(auth_client, main_case, settings):
    """The data-lock date is config (AGENTS.md rule 7): it was a hardcoded 30 Nov 2026 in the view and again as a
    label on the page; the PI extended it to 15 Jan 2027 on 1 Dec 2026. Changing the setting changes both."""
    from datetime import date, timedelta

    settings.DATA_LOCK_DATE = date.today() + timedelta(days=10)
    body = auth_client.get("/api/v1/dashboards/executive/").json()
    assert body["days_remaining_to_data_lock"] == 10
    assert body["data_lock_date"] == settings.DATA_LOCK_DATE.isoformat()


def test_the_data_lock_date_is_15_january_2027_by_default():
    from django.conf import settings as live

    assert live.DATA_LOCK_DATE.isoformat() == "2027-01-15"


def test_coverage_gaps_rank_strata_by_completions_not_registrations(auth_client):
    """PI, 3 Dec 2026: the panel listed the strata with the fewest *registered* Main cases, so four strata that had
    already completed showed as the highest-risk gaps while 75 with no completion went unlisted. It now ranks by
    questionnaires passed QA, then by cases still open to work: a stratum with no completion and nothing open is the
    worst, ahead of one with no completion but work in hand, ahead of one already covered however few cases it has."""
    from django.utils import timezone

    from apps.kobo.models import AdministrationMode, QAStatus, QUANSubmission
    from apps.sampling.models import ActorFamily, Province, SampleType, SizeClass, StratumDefinition
    from apps.sampling.services import create_organisation, create_sample_case

    def stratum(code, province):
        return StratumDefinition.objects.create(code=code, province=province, actor_family=ActorFamily.PRODUCER_PRIMARY,
                                                size_class=SizeClass.SME, target_count=10)

    def case(st, n, workflow=None):
        org = create_organisation(province=st.province, name=f"Org {st.code} {n}", district="X", entity_type="SME",
                                  actor_family=st.actor_family, value_chain="Poultry", size_class=st.size_class)
        c = create_sample_case(organisation=org, stratum=st, sample_type=SampleType.MAIN, year=2026)
        if workflow:
            c.workflow_status = workflow
            c.save(update_fields=["workflow_status"])
        return c

    covered, in_hand, stranded = stratum("COVERED", Province.HARARE), stratum("IN-HAND", Province.MIDLANDS), stratum("STRANDED", Province.BULAWAYO)
    done = case(covered, 1, "S10")  # one case, completed: the old ranking put this first
    QUANSubmission.objects.create(sample_case=done, kobo_submission_uuid="gap-1", administration_mode=AdministrationMode.WEB_SELF,
                                  submitted_at=timezone.now(), qa_status=QAStatus.QA_PASSED)
    for n in range(3):
        case(in_hand, n, "S03")  # three open, none completed
    for n in range(2):
        case(stranded, n, "S13")  # two closed as nonresponse, none completed, nothing open

    body = auth_client.get("/api/v1/dashboards/executive/").json()
    rows = body["highest_risk_coverage_gaps"]
    assert [(r["province"], r["completed"], r["open"], r["registered"]) for r in rows] == [
        ("BULAWAYO", 0, 0, 2), ("MIDLANDS", 0, 3, 3), ("HARARE", 1, 0, 1)]
    assert body["strata_without_completion"] == 2
