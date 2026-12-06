"""Closing questionnaire data collection (PI, 6 Dec 2026; apps/sampling/closure.py).

The PI stopped the Main-400 questionnaires as the KIIs were stopped: every case not yet submitted leaves its RA's list,
and from then on no one new is introduced, given a first link or activated as a Reserve, no case goes back on an RA's
list, an RA cannot fill one in, and a questionnaire that still arrives is credited to no RA. Someone who already held a
link may still finish, and be sent a fresh link to do so.

Each test asserts a refusal against a case the rule would otherwise allow, so it fails if the gate is removed.
"""

import pytest

from apps.audit.models import AuditEvent
from apps.invitations.services import TokenNotInvitable, issue_invitation
from apps.ra import credit
from apps.ra.models import CreditKind
from apps.sampling import closure
from apps.sampling.models import ActivationReason, ReserveStatus, WorkflowStatus
from apps.sampling.services import InvalidAssignment, activate_reserve, bulk_assign_cases

from .test_one_form_per_organisation import _credit, _form, _rate  # noqa: F401  (fixtures)
from .test_research_assistants import _client, team, work  # noqa: F401  (fixtures)


def _close(team):
    return closure.close_collection(user=team["pi"], reason="Data collection stopped (test)")


def test_only_the_pi_closes_once_with_a_reason(team, work):
    with pytest.raises(ValueError, match="Only the PI"):
        closure.close_collection(user=team["fc"], reason="x")
    with pytest.raises(ValueError, match="why"):
        closure.close_collection(user=team["pi"], reason=" ")
    assert closure.close_collection(user=team["pi"], reason="x", preview=True)["unassigned"] == 2
    assert not closure.is_closed() and work["main"].__class__.objects.exclude(assigned_ra=None).count() == 2
    _close(team)
    with pytest.raises(ValueError, match="already closed"):
        _close(team)


def test_closing_takes_unsubmitted_cases_off_the_ras_lists(team, work):
    done = work["other_main"]
    done.workflow_status = done.status = WorkflowStatus.S10_QA_PASSED
    done.save(update_fields=["workflow_status", "status"])
    result = _close(team)
    work["main"].refresh_from_db()
    done.refresh_from_db()
    assert result == {"unassigned": 1, "by_ra": {"rudo": 1}}
    assert work["main"].assigned_ra is None
    assert done.assigned_ra == team["tino"]  # a submitted questionnaire keeps the record of who worked on it
    assert AuditEvent.objects.filter(action="quan.collection_closed").count() == 1
    assert AuditEvent.objects.filter(action="ra.assigned", metadata__from="rudo").count() == 1


def test_no_first_link_but_a_link_holder_may_be_sent_a_fresh_one(team, work):
    issue_invitation(work["other_main"])  # held a link before closing
    _close(team)
    with pytest.raises(TokenNotInvitable, match="closed"):
        issue_invitation(work["main"])
    issue_invitation(work["other_main"])  # still allowed, so they can finish


def test_no_reserve_is_activated(team, locked_reserve_case):
    _close(team)
    with pytest.raises(ValueError, match="closed"):
        activate_reserve(locked_reserve_case, reason=ActivationReason.REFUSAL, activated_by=team["pi"], evidence_note="x")
    locked_reserve_case.refresh_from_db()
    assert locked_reserve_case.status == ReserveStatus.LOCKED


def test_no_case_goes_back_on_an_ras_list(team, work):
    _close(team)
    with pytest.raises(InvalidAssignment, match="closed"):
        bulk_assign_cases(to_user=team["rudo"], from_unassigned=True, user=team["pi"])
    pi = _client(team["pi"])
    resp = pi.post("/api/v1/ra/assign-main/", {"ra_id": team["rudo"].id, "from": "unassigned"}, format="json")
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "quan_closed"
    resp = pi.patch(f"/api/v1/sample-cases/{work['main'].sample_id}/", {"assigned_ra": team["rudo"].id}, format="json")
    assert resp.status_code == 400 and "closed" in str(resp.json())
    work["main"].refresh_from_db()
    assert work["main"].assigned_ra is None
    # Taking cases off a list is still allowed.
    assert bulk_assign_cases(to_user=None, sample_ids=[work["other_main"].sample_id], user=team["pi"]) == []  # already off


def test_an_ra_cannot_fill_one_in(team, work):
    _close(team)
    work["main"].assigned_ra = team["rudo"]  # even a case somehow still on their list
    work["main"].save(update_fields=["assigned_ra"])
    resp = _client(team["rudo"]).post(f"/api/v1/ra/administer/main/{work['main'].sample_id}/",
                                      {"mode": "PHONE", "respondent_name": "X", "role_category": "CEO_MD"}, format="json")
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "quan_closed"


def test_no_one_new_is_introduced(team, work):
    from apps.messaging.outreach import OutreachError, _ready_to_invite, send_introduction

    case = work["main"]
    case.workflow_status = case.status = WorkflowStatus.S03_ELIGIBLE_RESPONDENT_IDENTIFIED  # ready to contact
    case.save(update_fields=["workflow_status", "status"])
    assert _ready_to_invite(case) is True
    _close(team)
    with pytest.raises(OutreachError) as exc:
        send_introduction(case, user=team["pi"])
    assert exc.value.code == "quan_closed"
    assert _ready_to_invite(case) is False  # a YES or an introduction reminder gets no first link


def test_a_questionnaire_arriving_after_closing_is_credited_to_no_ra(team, work):
    _form(work["other_main"], ra=team["tino"], days_ago=1, uuid="before")
    _close(team)
    _form(work["main"], ra=team["rudo"], days_ago=0, uuid="after")
    credit.refresh()
    assert (_credit("before").ra, _credit("before").kind) == (team["tino"], CreditKind.ADMINISTERED)
    after = _credit("after")
    assert (after.ra, after.kind, after.amount_usd) == (None, CreditKind.UNCREDITED, 0)
    assert "closed" in after.evidence


def test_the_ras_are_told(team, work):
    assert _client(team["rudo"]).get("/api/v1/ra/my-work/").json()["quan_closed"] is None
    _close(team)
    mine = _client(team["rudo"]).get("/api/v1/ra/my-work/").json()["quan_closed"]
    calls = _client(team["rudo"]).get("/api/v1/calls/").json()["quan_closed"]
    assert "closed" in mine["message"] and calls == mine
