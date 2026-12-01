"""PI, 1 Dec 2026: the pre-interview facts only exist to shorten a KII. When the KII Guide arrives from KoboToolbox and
the informant checked NONE of the facts, the portal records the PI's protocol deviation itself, so the record does not
sit on "Needs reconciling". When even one fact was checked, it still goes to a researcher."""
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.kii.models import CodingStatus
from apps.kii.services import create_kii_record
from apps.kobo.form_sync import sync_form
from apps.proit.models import PreProfile, PreProfileField, ReconciliationStatus
from apps.proit.services import UNCHECKED_FACTS_NOTE, release_unchecked_profiles


@pytest.fixture
def configured(settings):
    settings.KOBO_API_TOKEN = "token"
    settings.KOBO_KII_ASSET_UID = "kii-asset"


def _record(name="A"):
    from apps.consent.services import record_consent

    record = create_kii_record(stakeholder_category="Financial institution representative", participant_name=name,
                               participant_role="r", preferred_mode="PHONE")
    record_consent(kii_record=record, consent_type="PARTICIPATION", decision="GIVEN", information_sheet_version="1",
                   method="VERBAL_RA_RECORDED")
    return record


def _profile(record, statuses):
    profile = PreProfile.objects.create(kii_record=record, prepopulation_locked_at=timezone.now())
    for i, status in enumerate(statuses):
        PreProfileField.objects.create(pre_profile=profile, field_id=f"f{i}", module="B", label=f"Fact {i}",
                                       preliminary_documentary_value="v", verification_status=status,
                                       respondent_value="other" if status == "NO_CORRECT_VALUE_PROVIDED" else "")
    return profile


def _arrives(record, kobo_id=1):
    row = {"_id": kobo_id, "_submission_time": "2026-12-01T10:00:00", "part_a/KII_ID": record.kii_id,
           "meta/rootUuid": f"uuid:kii-{kobo_id}"}
    with patch("apps.kobo.form_sync.KoboClient.fetch_submissions", return_value=[row]):
        sync_form("kii")
    record.refresh_from_db()


@pytest.mark.django_db
def test_a_kii_guide_with_no_fact_checked_releases_the_profile_and_completes_coding(configured):
    record = _record()
    profile = _profile(record, ["", "", ""])
    _arrives(record)
    profile.refresh_from_db()
    assert record.status == "COMPLETED" and record.coding_status == CodingStatus.COMPLETE
    assert profile.reconciliation_status == ReconciliationStatus.UNRESOLVED and profile.protocol_deviation
    assert profile.deviation_note == UNCHECKED_FACTS_NOTE
    event = AuditEvent.objects.get(action="proit.protocol_deviation_recorded", object_id=str(profile.pk))
    assert event.metadata["automatic"] is True and event.metadata["because"] == "no_fact_checked"


@pytest.mark.django_db
def test_a_single_corrected_fact_still_waits_for_a_researcher(configured):
    record = _record()
    profile = _profile(record, ["NO_CORRECT_VALUE_PROVIDED", "", ""])
    _arrives(record)
    profile.refresh_from_db()
    assert record.status == "COMPLETED" and record.coding_status != CodingStatus.COMPLETE
    assert not profile.protocol_deviation and profile.reconciliation_status == ReconciliationStatus.PENDING
    assert not AuditEvent.objects.filter(action="proit.protocol_deviation_recorded", object_id=str(profile.pk)).exists()


@pytest.mark.django_db
def test_a_single_confirmed_fact_is_not_released_either(configured):
    # Partly checked is the informant's work, not a skip: it is reconciled normally, never written off as a deviation.
    record = _record()
    profile = _profile(record, ["YES_CORRECT", ""])
    _arrives(record)
    profile.refresh_from_db()
    assert not profile.protocol_deviation


@pytest.mark.django_db
def test_nothing_is_released_before_the_interview_is_completed():
    record = create_kii_record(stakeholder_category="Financial institution representative", participant_name="A",
                               participant_role="r", preferred_mode="PHONE", status="INVITED")
    profile = _profile(record, ["", ""])
    assert release_unchecked_profiles(record) == 0
    profile.refresh_from_db()
    assert not profile.protocol_deviation


@pytest.mark.django_db
def test_a_deviation_a_person_already_recorded_is_left_as_it_is(configured):
    record = _record()
    profile = _profile(record, ["", ""])
    profile.reconciliation_status, profile.protocol_deviation, profile.deviation_note = "UNRESOLVED", True, "PI's own note"
    profile.save()
    _arrives(record)
    profile.refresh_from_db()
    assert profile.deviation_note == "PI's own note"
