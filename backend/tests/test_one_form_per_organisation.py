"""One organisation, one questionnaire (PI, 3 Dec 2026; apps/kobo/repeats.py).

On 3 Dec 2026, 116 passed forms covered 109 organisations: the dashboard counted forms toward the 400, and Rumbidzai
and Ishe were each credited twice for one organisation. The repeats had been flagged by the 24-hour duplicate rule and
passed anyway, because the QA queue never said why a form was queried. Under test:

- the dashboard counts organisations with a passed form, and shows extra forms apart;
- only the first standing form for an organisation earns credit; if it is rejected, the next one takes its place;
- the PI's own override on a repeat stands;
- a repeat goes to QA as a query at any distance in time, with a note saying what was found, and the queue shows it.
"""

import json
import os
from datetime import timedelta
from decimal import Decimal

import pytest
from django.conf import settings as django_settings
from django.utils import timezone

from apps.kobo.models import QAStatus, QUANSubmission
from apps.qa.services import evaluate_submission, seed_default_thresholds
from apps.ra import credit
from apps.ra.models import CreditKind, SubmissionCredit

from .test_research_assistants import _client, team, work  # noqa: F401  (fixtures)


@pytest.fixture(autouse=True)
def _rate(settings):
    settings.RA_COMMISSION_USD = 2.50


def _form(case, *, ra=None, days_ago=0, uuid, qa=QAStatus.QA_PASSED):
    os.makedirs(os.path.join(django_settings.PRIVATE_DATA_ROOT, "kobo_submissions"), exist_ok=True)
    ref = f"kobo_submissions/{uuid}.json"
    with open(os.path.join(django_settings.PRIVATE_DATA_ROOT, ref), "w", encoding="utf-8") as f:
        json.dump({"sample_id": case.sample_id}, f)
    return QUANSubmission.objects.create(sample_case=case, kobo_submission_uuid=uuid, administration_mode="03" if ra else "01",
                                         submitted_at=timezone.now() - timedelta(days=days_ago), ra=ra, qa_status=qa,
                                         completion_seconds=900, raw_payload_ref=ref)


def _credit(uuid):
    return SubmissionCredit.objects.get(quan_submission__kobo_submission_uuid=uuid)


def test_the_dashboard_counts_organisations_not_forms(team, work):
    _form(work["main"], ra=team["rudo"], days_ago=2, uuid="first")
    _form(work["main"], ra=team["rudo"], days_ago=1, uuid="repeat")
    _form(work["other_main"], uuid="other")
    _form(work["other_main"], days_ago=3, uuid="still-pending", qa=QAStatus.PENDING)
    body = _client(team["pi"]).get("/api/v1/dashboards/executive/").json()
    assert (body["quan_completed"], body["quan_extra_forms"]) == (2, 1)


def test_only_the_first_form_for_an_organisation_earns_credit(team, work):
    _form(work["main"], ra=team["rudo"], days_ago=2, uuid="first")
    _form(work["main"], ra=team["rudo"], days_ago=1, uuid="repeat")
    credit.refresh()
    first, repeat = _credit("first"), _credit("repeat")
    assert (first.ra, first.kind, first.amount_usd) == (team["rudo"], CreditKind.ADMINISTERED, Decimal("2.50"))
    assert (repeat.ra, repeat.kind, repeat.amount_usd) == (None, CreditKind.UNCREDITED, Decimal("0.00"))
    assert "second questionnaire for this organisation" in repeat.evidence


def test_when_the_first_form_is_rejected_the_next_one_earns_the_credit(team, work):
    first = _form(work["main"], ra=team["rudo"], days_ago=2, uuid="first")
    _form(work["main"], ra=team["rudo"], days_ago=1, uuid="repeat")
    credit.refresh()
    first.qa_status = QAStatus.REJECTED
    first.save(update_fields=["qa_status"])
    credit.refresh()
    assert (_credit("repeat").kind, _credit("repeat").amount_usd) == (CreditKind.ADMINISTERED, Decimal("2.50"))


def test_the_pis_override_on_a_repeat_stands(team, work):
    """Taxas Chickens (26 Nov 2026): the PI chose to credit both forms. The rule never undoes a PI decision."""
    _form(work["main"], ra=team["rudo"], days_ago=2, uuid="first")
    _form(work["main"], ra=team["rudo"], days_ago=1, uuid="repeat")
    credit.refresh()
    credit.override(_credit("repeat"), ra=team["rudo"], kind=CreditKind.ADMINISTERED, reason="Keep both", user=team["pi"])
    credit.refresh()
    assert (_credit("repeat").kind, _credit("repeat").amount_usd) == (CreditKind.ADMINISTERED, Decimal("2.50"))


def test_a_repeat_is_queried_however_long_after_the_first_and_says_why(team, work):
    seed_default_thresholds()
    first = _form(work["main"], days_ago=9, uuid="first", qa=QAStatus.PENDING)
    assert ("repeat_for_organisation", False) not in evaluate_submission(first)
    repeat = _form(work["main"], uuid="repeat", qa=QAStatus.PENDING)
    assert ("repeat_for_organisation", False) in evaluate_submission(repeat)  # nine days on: outside the 24-hour window
    repeat.refresh_from_db()
    assert repeat.qa_status == QAStatus.QUERY
    note = repeat.qa_events.get(rule_triggered="repeat_for_organisation").note
    assert work["main"].sample_id in note and "earns no RA credit" in note

    flags = _client(team["pi"]).get("/api/v1/qa/queue/").json()
    flags = {row["kobo_submission_uuid"]: row["flags"] for row in (flags["results"] if isinstance(flags, dict) else flags)}
    assert {"rule": "repeat_for_organisation", "note": note} in flags["repeat"]


def test_a_form_after_a_rejected_one_is_not_a_repeat(team, work):
    seed_default_thresholds()
    _form(work["main"], days_ago=9, uuid="rejected", qa=QAStatus.REJECTED)
    replacement = _form(work["main"], uuid="replacement", qa=QAStatus.PENDING)
    assert ("repeat_for_organisation", False) not in evaluate_submission(replacement)
