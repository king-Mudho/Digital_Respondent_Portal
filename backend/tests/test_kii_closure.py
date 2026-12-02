"""KII recruitment closes by itself once the target has passed QA (PI, 2 Dec 2026).

The PI reached 60 KIIs and wants the RAs on the Main-400 questionnaires: no new KII informant is introduced or given a
first link, the open KIIs leave the RAs' lists, and an informant who already holds a link can still finish -- that
interview counts apart, as "submitted after the reached target", and no RA is credited for it."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.accounts.models import Role, User
from apps.audit.models import AuditEvent
from apps.consent.services import record_consent
from apps.contacts.models import ContactEvent
from apps.kii.closure import KIIRecruitmentClosed, after_target, is_closed
from apps.kii.models import KIIRecord
from apps.kii.services import create_kii_record, issue_kii_invitation, record_kii_qa
from apps.kobo.form_sync import sync_form
from apps.ra import credit
from apps.ra.models import SubmissionCredit
from rest_framework.test import APIClient


@pytest.fixture
def setup(db, settings):
    settings.KII_TARGET = 2
    settings.KOBO_API_TOKEN = "token"
    settings.KOBO_KII_ASSET_UID = "kii-asset"
    settings.RA_ASSIST_CREDIT_DAYS = 14
    role_ra, _ = Role.objects.get_or_create(name=Role.TELEPHONE_RA)
    role_pi, _ = Role.objects.get_or_create(name=Role.PI_ADMIN)
    return {"pi": User.objects.create_user(username="c_pi", password="x", role=role_pi),
            "ra": User.objects.create_user(username="c_ra", password="x", role=role_ra)}


def _kii(name, **fields):
    return create_kii_record(stakeholder_category="Bank", participant_name=name, participant_role="r",
                             preferred_mode="PHONE", **fields)


def _consented(record):
    record_consent(kii_record=record, consent_type="PARTICIPATION", decision="GIVEN", information_sheet_version="1",
                   method="VERBAL_RA_RECORDED")
    return record


def _arrive(records, start=1, when=None):
    when = when or timezone.now()
    rows = [{"_id": start + i, "_submission_time": when.strftime("%Y-%m-%dT%H:%M:%S"), "part_a/KII_ID": r.kii_id,
             "part_a/org_represented": f"Org {r.kii_id}", "meta/rootUuid": f"uuid:c-{start + i}"} for i, r in enumerate(records)]
    with patch("apps.kobo.form_sync.KoboClient.fetch_submissions", return_value=rows):
        sync_form("kii")
    for r in records:
        r.refresh_from_db()


def _reach_target(setup, past=timedelta(hours=2)):
    done = [_consented(_kii(f"Done {i}")) for i in range(2)]
    _arrive(done, start=100, when=timezone.now() - past)
    record_kii_qa(KIIRecord.objects.get(pk=done[0].pk), "QA_PASSED", user=setup["pi"])
    assert not is_closed()  # one short of the target
    record_kii_qa(KIIRecord.objects.get(pk=done[1].pk), "QA_PASSED", user=setup["pi"])
    return done


def test_the_pass_that_reaches_the_target_closes_kiis_and_clears_the_ras_lists(setup):
    open_one = _kii("Open", assigned_ra=setup["ra"], status="INVITED")
    prospect = _kii("Prospect", assigned_ra=setup["ra"])
    _reach_target(setup)
    assert is_closed()
    for r in (open_one, prospect):
        r.refresh_from_db()
        assert r.assigned_ra is None
    assert AuditEvent.objects.filter(action="kii.target_reached").count() == 1
    moved = AuditEvent.objects.get(action="ra.assigned", metadata__to="unassigned")
    assert sorted(moved.metadata["kii_ids"]) == sorted([open_one.kii_id, prospect.kii_id])


def test_a_rejection_or_query_never_counts_towards_the_target(setup):
    done = [_consented(_kii(f"D{i}")) for i in range(2)]
    _arrive(done)
    record_kii_qa(KIIRecord.objects.get(pk=done[0].pk), "QA_PASSED", user=setup["pi"])
    record_kii_qa(KIIRecord.objects.get(pk=done[1].pk), "REJECTED", note="shared link", user=setup["pi"])
    assert not is_closed()


def test_once_closed_a_new_informant_gets_no_link_but_an_invited_one_still_can(setup):
    invited = _kii("Has a link", status="INVITED")
    issue_kii_invitation(invited)
    _reach_target(setup)
    for status in ("PROSPECT", "INVITED"):  # a record registered as INVITED but never sent a link is still new
        with pytest.raises(KIIRecruitmentClosed):
            issue_kii_invitation(_kii(f"New {status}", status=status))
    issue_kii_invitation(invited)  # resending an existing informant's link is allowed: they may still finish


def test_once_closed_no_introduction_is_sent(setup):
    from apps.messaging.outreach import OutreachError, send_kii_introduction

    _reach_target(setup)
    with pytest.raises(OutreachError) as exc:
        send_kii_introduction(_kii("New", phone="0772222222"), user=setup["ra"])
    assert exc.value.code == "kii_closed"


def test_once_closed_a_link_is_never_put_on_an_ras_list(setup, settings):
    settings.RA_NEW_LINK_ASSIGNEE = "c_ra"
    record = _kii("Has a link", status="INVITED")
    issue_kii_invitation(record)
    record.assigned_ra = None
    record.save(update_fields=["assigned_ra"])
    _reach_target(setup)
    issue_kii_invitation(record)
    record.refresh_from_db()
    assert record.assigned_ra is None


def test_a_kii_guide_after_the_target_counts_apart_and_credits_nobody(setup):
    late = _consented(_kii("Late", status="INVITED"))
    early = _consented(_kii("Early", status="INVITED"))
    for r in (late, early):  # the RA phoned both: before closing that earns an assist
        ContactEvent.objects.create(kii_record=r, channel="PHONE", outcome="REACHED", ra=setup["ra"],
                                    occurred_at=timezone.now() - timedelta(hours=3))
    _arrive([early], start=50, when=timezone.now() - timedelta(hours=2, minutes=30))
    _reach_target(setup)
    _arrive([late], start=60, when=timezone.now() + timedelta(minutes=1))  # Kobo times are to the second
    assert late.status == "COMPLETED"  # the informant could still finish
    assert after_target(late) and not after_target(early)
    credit.refresh()
    assert SubmissionCredit.objects.get(kii_record=late).ra is None
    assert SubmissionCredit.objects.get(kii_record=early).ra == setup["ra"]
    client = APIClient()
    client.force_authenticate(setup["pi"])
    rows = {r["kii_id"]: r for r in client.get("/api/v1/kii/?page_size=100").json()["results"]}
    assert rows[late.kii_id]["after_target"] is True and rows[early.kii_id]["after_target"] is False


def test_the_ras_see_the_notice_on_my_work_and_calls(setup):
    client = APIClient()
    client.force_authenticate(setup["ra"])
    assert client.get("/api/v1/ra/my-work/").json()["kii_closed"] is None
    _reach_target(setup)
    notice = client.get("/api/v1/ra/my-work/").json()["kii_closed"]
    assert notice["target"] == 2 and "target of 2" in notice["message"]
    assert client.get("/api/v1/calls/").json()["kii_closed"]["target"] == 2
