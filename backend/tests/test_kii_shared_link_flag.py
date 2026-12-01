"""PI, 1 Dec 2026: KII-0271's personal link was forwarded and used by 14 organisations, and it counted as one passed
interview. A KII link with KII Guide forms naming more than one organisation now goes to the PI as a QA query."""
from unittest.mock import patch

import pytest

from apps.accounts.models import User
from apps.audit.models import AuditEvent
from apps.kii.models import KIIRecord
from apps.kii.services import create_kii_record, record_kii_qa
from apps.kobo.form_sync import sync_form


@pytest.fixture
def configured(settings):
    settings.KOBO_API_TOKEN = "token"
    settings.KOBO_KII_ASSET_UID = "kii-asset"


def _record():
    from apps.consent.services import record_consent

    record = create_kii_record(stakeholder_category="Financial institution representative", participant_name="A",
                               participant_role="r", preferred_mode="PHONE")
    record_consent(kii_record=record, consent_type="PARTICIPATION", decision="GIVEN", information_sheet_version="1",
                   method="VERBAL_RA_RECORDED")
    return record


def _row(kobo_id, kii_id, org):
    return {"_id": kobo_id, "_submission_time": f"2026-12-01T10:0{kobo_id % 10}:00", "part_a/KII_ID": kii_id,
            "part_a/org_represented": org, "meta/rootUuid": f"uuid:kii-{kobo_id}"}


def _sync(rows):
    with patch("apps.kobo.form_sync.KoboClient.fetch_submissions", return_value=rows):
        sync_form("kii")


@pytest.mark.django_db
def test_a_link_used_by_a_second_organisation_goes_to_query(configured):
    record = _record()
    _sync([_row(1, record.kii_id, "CBZ Bank"), _row(2, record.kii_id, "Chandang Hardware")])
    record.refresh_from_db()
    assert record.status == "COMPLETED" and record.qa_status == "QUERY"
    assert "2 organisations" in record.qa_note and "Chandang Hardware" in record.qa_note
    assert AuditEvent.objects.filter(action="kii.shared_link_flagged", object_id=str(record.pk)).count() == 1


@pytest.mark.django_db
def test_a_resubmission_from_the_same_organisation_is_not_flagged(configured):
    # KII-0223 / KII-0262: the same informant sending the form twice is a duplicate, not a forwarded link.
    record = _record()
    _sync([_row(1, record.kii_id, "CBZ Bank"), _row(2, record.kii_id, "  cbz bank. ")])
    record.refresh_from_db()
    assert record.qa_status == "PENDING"
    assert not AuditEvent.objects.filter(action="kii.shared_link_flagged").exists()


@pytest.mark.django_db
def test_one_form_is_never_flagged(configured):
    record = _record()
    _sync([_row(1, record.kii_id, "CBZ Bank")])
    record.refresh_from_db()
    assert record.qa_status == "PENDING"


@pytest.mark.django_db
def test_the_pis_pass_stands_until_a_further_organisation_appears(configured):
    record = _record()
    rows = [_row(1, record.kii_id, "CBZ Bank"), _row(2, record.kii_id, "Chandang Hardware")]
    _sync(rows)
    pi = User.objects.create_user(username="pi_x", password="x")
    record_kii_qa(KIIRecord.objects.get(pk=record.pk), "QA_PASSED", user=pi)
    _sync(rows)  # the next scheduled sync: same two organisations
    record.refresh_from_db()
    assert record.qa_status == "QA_PASSED"
    _sync(rows + [_row(3, record.kii_id, "Mabwe")])
    record.refresh_from_db()
    assert record.qa_status == "QUERY" and "3 organisations" in record.qa_note



@pytest.mark.django_db
def test_a_query_the_pi_already_wrote_keeps_the_pis_note(configured):
    record = _record()
    _sync([_row(1, record.kii_id, "CBZ Bank")])
    record_kii_qa(KIIRecord.objects.get(pk=record.pk), "QUERY", note="PI's own question", user=None)
    _sync([_row(1, record.kii_id, "CBZ Bank"), _row(2, record.kii_id, "Mabwe")])
    record.refresh_from_db()
    assert (record.qa_status, record.qa_note) == ("QUERY", "PI's own question")
    assert AuditEvent.objects.filter(action="kii.shared_link_flagged", object_id=str(record.pk)).exists()
