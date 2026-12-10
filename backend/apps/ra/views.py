import csv

from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework.response import Response
from rest_framework.views import APIView

from api.permissions import CanManageRATeam, CanUseCalls, CanViewOwnRAWork
from apps.audit.utils import log_action

from . import credit as credits
from . import payments as ra_payments
from .administer import AdministerError, administer_kii, administer_main
from .models import CreditKind, RAPayment, Study, SubmissionCredit
from .roles import RA_ROLES, TELEPHONE_RA


def keep_with_finder(queryset, to):
    """Leave out what an RA found (found_by) unless it is going to that same RA (PI, 23 Nov 2026): no bulk move,
    unassignment or share-out takes a found organisation or informant from the person who found it."""
    from django.db.models import Q

    return queryset.filter(Q(found_by=None) | Q(found_by=to)) if to is not None else queryset.filter(found_by=None)


def _record_finder(request, model, field, ids, ra):
    """{"found": true|false} with named ids: the PI records (or clears) that `ra` found them. Audited."""
    if getattr(request.user.role, "name", "") != "PI_ADMIN":
        return _error("forbidden", "Only the PI records who found a respondent.", 403)
    if request.data.get("found") and ra is None:
        return _error("invalid_input", "Choose the research assistant who found them.")
    found_by = ra if request.data.get("found") else None
    model.objects.filter(**{f"{field}__in": ids}).update(found_by=found_by)
    log_action("ra.finder_recorded", request.user, {field: ids, "found_by": found_by.username if found_by else None},
               user=request.user)
    return None


def _error(code, message, status=400):
    return Response({"error": {"code": code, "message": message, "field_errors": {}}}, status=status)


def _period(request, credits_qs):
    """?since=YYYY-MM-DD&until=YYYY-MM-DD narrows credits to a pay period (by submission date)."""
    since, until = parse_date(request.query_params.get("since") or ""), parse_date(request.query_params.get("until") or "")
    if since:
        credits_qs = credits_qs.filter(submitted_at__date__gte=since)
    if until:
        credits_qs = credits_qs.filter(submitted_at__date__lte=until)
    return credits_qs


def _credit_row(c: SubmissionCredit) -> dict:
    if c.study == Study.QUAN:
        case = c.sample_case
        ref, org = case.sample_id, case.organisation.name
        qa = c.quan_submission.get_qa_status_display() if c.quan_submission_id else ""
    else:
        from apps.contacts.kii_finder import organisation_name

        ref, org, qa = c.kii_record.kii_id, organisation_name(c.kii_record), c.kii_record.get_qa_status_display()
    excluded, note = _qa_outcome(c)
    return {
        "id": c.id, "study": c.study, "study_label": c.get_study_display(), "ref": ref, "organisation": org,
        "submitted_at": c.submitted_at, "kind": c.kind, "kind_label": c.get_kind_display(),
        "ra": c.ra.username if c.ra_id else "", "ra_name": (c.ra.get_full_name() or c.ra.username) if c.ra_id else "",
        "evidence": c.evidence, "qa_status": qa, "excluded": excluded, "qa_note": note, "overridden": c.overridden_at is not None, "override_reason": c.override_reason,
        "overridden_by": c.overridden_by.username if c.overridden_by_id else "",
        "amount_usd": float(c.amount_usd),
        # Paid (settled in a payment, with its date) or owed (an amount, no payment yet) -- PI, 4 Dec 2026.
        "paid_on": c.payment.paid_on.isoformat() if c.payment_id else None,
        "owed": c.payment_id is None and c.amount_usd > 0,
    }


def _qa_outcome(c: SubmissionCredit) -> tuple[bool, str]:
    """Whether QA rejected this completion (excluded from the study, earning nothing), and the reason the PI recorded for
    a rejection or a query -- so the RA sees on My work why a form stopped counting, not only that it did (PI, 7 Dec
    2026). The reason is about the RA's own submission; it is shown only on rows already scoped to who may see them."""
    from apps.qa.models import QADecision, QAEvent

    if c.study == Study.QUAN:
        sub = c.quan_submission
        if sub is None or sub.qa_status not in ("REJECTED", "QUERY"):
            return False, ""
        decision = QADecision.REJECT if sub.qa_status == "REJECTED" else QADecision.QUERY
        event = (QAEvent.objects.filter(submission=sub, reviewer__isnull=False, decision=decision)
                 .order_by("-created_at").first())
        return sub.qa_status == "REJECTED", event.note if event else ""
    record = c.kii_record
    if record is None or record.qa_status not in ("REJECTED", "QUERY"):
        return False, ""
    return record.qa_status == "REJECTED", record.qa_note


def _credits_qs():
    return SubmissionCredit.objects.select_related("ra__role", "sample_case__organisation", "kii_record", "quan_submission",
                                                    "overridden_by", "payment")


def _workload(user) -> dict:
    """What is assigned to this RA, and how far it got."""
    from apps.contacts.models import CALL_CHANNELS, ContactEvent
    from apps.kii.models import KIIRecord
    from apps.sampling.models import SampleCase

    week = timezone.now() - timezone.timedelta(days=7)
    cases = SampleCase.objects.filter(assigned_ra=user)
    records = KIIRecord.objects.filter(assigned_ra=user)
    return {
        "main_assigned": cases.count(), "kii_assigned": records.count(),
        "main_by_status": dict(cases.values_list("workflow_status").annotate(n=Count("id"))),
        "kii_by_status": dict(records.values_list("status").annotate(n=Count("id"))),
        "calls_7d": ContactEvent.objects.filter(ra=user, channel__in=CALL_CHANNELS, occurred_at__gte=week).count(),
        "contacts_7d": ContactEvent.objects.filter(ra=user, occurred_at__gte=week).count(),
    }


class MyWorkView(APIView):
    """GET /api/v1/ra/my-work/?since=&until= -- an RA's own assigned work and every completion credited to them, with
    the numbers they are paid on. Never another RA's."""

    permission_classes = [CanViewOwnRAWork]

    def get(self, request):
        credits.refresh()
        mine = _period(request, _credits_qs().filter(ra=request.user))
        summary = credits.summary(mine)
        owed_now = float(ra_payments.owed_by_ra().get(request.user.id, 0))
        if summary:
            summary[0]["owed_usd"] = owed_now  # everything unpaid, whatever the period (5 Dec 2026)
        elif owed_now:
            summary = [{"ra_id": request.user.id, "quan_administered": 0, "quan_assisted": 0, "kii_administered": 0, "kii_assisted": 0,
                        "quan_qa_passed": 0, "total": 0, "earned_usd": 0.0, "paid_usd": 0.0, "owed_usd": owed_now, "awaiting_qa": 0,
                        "excluded": 0}]
        body = {"name": request.user.get_full_name() or request.user.username, "workload": _workload(request.user),
                "totals": summary[0] if summary else None, "credits": [_credit_row(c) for c in mine],
                "assist_days": credits.settings.RA_ASSIST_CREDIT_DAYS, "commission_usd": float(credits.rate())}
        if getattr(request.user.role, "name", "") == "PI_ADMIN":
            # The PI sees the paused RAs here too (25 Nov 2026), to reactivate them. An RA never gets this key: My work
            # shows them only their own.
            body["paused"] = _paused_ras({r["ra_id"]: r for r in credits.summary(_credits_qs())})
        from apps.kii.closure import status as kii_closed

        body["kii_closed"] = kii_closed()  # KIIs closed at the target: the notice every RA sees (PI, 2 Dec 2026)
        from apps.sampling.closure import status as quan_closed

        body["quan_closed"] = quan_closed()  # questionnaires closed by the PI (6 Dec 2026)
        body["progress"] = ra_payments.progress(ra=request.user)  # their own week and day against the targets (4 Dec 2026)
        return Response(body)


class TeamView(APIView):
    """GET /api/v1/ra/team/?since=&until=[&download=csv] -- every RA's workload and credited completions (the pay
    sheet), and the latest completions with who earned them. CSV for paying. PI, Field Coordinator; Supervisor reads."""

    permission_classes = [CanManageRATeam]

    def get(self, request):
        from apps.accounts.models import User
        from apps.kii.models import KIIRecord, KIIStatus

        credits.refresh()
        period = _period(request, _credits_qs())
        if request.query_params.get("download") == "csv":  # not ?format=, which DRF reads as a renderer
            response = HttpResponse(content_type="text/csv")
            response["Content-Disposition"] = 'attachment; filename="ABF-FST_RA_completions.csv"'
            writer = csv.writer(response)
            writer.writerow(["Submitted", "Study", "Case / KII", "Organisation", "Research assistant", "Credit", "Evidence",
                             "QA status", "Changed by PI",
                             "Commission (US$)", "Paid on"])
            for c in period:
                row = _credit_row(c)
                writer.writerow([timezone.localtime(c.submitted_at).strftime("%Y-%m-%d %H:%M"), row["study_label"], row["ref"],
                                 row["organisation"], row["ra_name"] or "-", row["kind_label"], row["evidence"], row["qa_status"],
                                 row["override_reason"], f"{c.amount_usd:.2f}",
                                 row["paid_on"] or ("owed" if row["owed"] else "")])
            log_action("ra.pay_sheet_downloaded", request.user, {"since": request.query_params.get("since"),
                                                                 "until": request.query_params.get("until")}, user=request.user)
            return response
        summary = {r["ra_id"]: r for r in credits.summary(period)}
        ras = User.objects.filter(role__name__in=RA_ROLES, is_active=True).select_related("role").order_by("username")
        team = [{"id": u.id, "username": u.username, "name": u.get_full_name() or u.username, "role": u.role.name,
                 "role_label": u.role.get_name_display(), "workload": _workload(u),
                 "credits": summary.get(u.id, {"quan_administered": 0, "quan_assisted": 0, "kii_administered": 0,
                                               "kii_assisted": 0, "quan_qa_passed": 0, "total": 0,
                                               "earned_usd": 0.0, "paid_usd": 0.0, "owed_usd": 0.0,
                                               "awaiting_qa": 0})} for u in ras]
        # Owed is everything unpaid, not only what was earned in the period on screen: otherwise a pay period that
        # starts after old unpaid work shows a smaller "owed" than Record payment then pays (PI, 5 Dec 2026).
        owed_all = ra_payments.owed_by_ra()
        for ra_id, row in summary.items():
            row["owed_usd"] = float(owed_all.get(ra_id, 0))
        for m in team:
            m["credits"]["owed_usd"] = float(owed_all.get(m["id"], 0))
        paused = _paused_ras(summary)
        not_others = {u.id for u in ras} | {p["id"] for p in paused}
        others = [r for ra_id, r in summary.items() if ra_id not in not_others]  # e.g. the PI administered one
        return Response({
            "team": team, "others": others,
            "uncredited": period.filter(kind=CreditKind.UNCREDITED).count(),
            "credits": [_credit_row(c) for c in period[:300]],
            "unassigned": {"main": open_main_work().filter(assigned_ra=None).count(),
                           "kii": KIIRecord.objects.filter(assigned_ra=None).exclude(
                               status__in=[KIIStatus.COMPLETED, KIIStatus.DECLINED]).count()},
            # Who holds the open Main-400 work now, to move it from (2026-11-08).
            "main_holders": [{"id": h["assigned_ra"], "username": h["assigned_ra__username"], "count": h["n"]}
                             for h in open_main_work().exclude(assigned_ra=None).values("assigned_ra", "assigned_ra__username")
                             .annotate(n=Count("id")).order_by("-n")],
            "assist_days": credits.settings.RA_ASSIST_CREDIT_DAYS,
            "commission_usd": float(credits.rate()),
            "earned_usd": float(sum((c.amount_usd for c in period), credits.Decimal("0.00"))),
            "paid_usd": float(sum((c.amount_usd for c in period if c.payment_id), credits.Decimal("0.00"))),
            "owed_usd": float(sum(owed_all.values(), credits.Decimal("0.00"))),
            # Weekly and daily targets against what was done (PI, 4 Dec 2026), and the payments made.
            "progress": ra_payments.progress(),
            "payments": [_payment_row(p) for p in RAPayment.objects.select_related("ra")[:100]],
            "can_record_payment": getattr(request.user.role, "name", "") == "PI_ADMIN",
            "can_override": getattr(request.user.role, "name", "") == "PI_ADMIN",
            # Deactivated RAs (PI, 25 Nov 2026): shown apart, in red, so the PI can see who is paused and reactivate them.
            "paused": paused,
            "can_change_status": getattr(request.user.role, "name", "") == "PI_ADMIN",
        })


def _paused_ras(summary) -> list:
    """The deactivated RA accounts, with when and why the PI paused each and what they still hold (25 Nov 2026)."""
    from apps.accounts.models import User
    from apps.audit.models import AuditEvent

    out = []
    for u in User.objects.filter(role__name__in=RA_ROLES, is_active=False).select_related("role").order_by("username"):
        ev = (AuditEvent.objects.filter(action="accounts.user_deactivated", object_type="User", object_id=str(u.pk))
              .order_by("-created_at").first())
        # A later correction of the reason (correct_pause_reason) is shown instead; the pausing entry itself is never edited.
        fix = (AuditEvent.objects.filter(action="accounts.pause_reason_corrected", object_type="User", object_id=str(u.pk),
                                         created_at__gte=ev.created_at).order_by("-created_at").first() if ev else None)
        totals = summary.get(u.id, {})
        out.append({
            "id": u.id, "username": u.username, "name": u.get_full_name() or u.username, "role": u.role.name,
            "role_label": u.role.get_name_display(),
            "paused_at": ev.created_at.isoformat() if ev else None,
            "paused_reason": (fix or ev).metadata.get("reason", "") if ev else "",
            "last_login": u.last_login.isoformat() if u.last_login else None,
            "workload": _workload(u), "open": _open_held(u),
            "total": totals.get("total", 0), "earned_usd": totals.get("earned_usd", 0.0),
        })
    return out


def correct_pause_reason(ra, reason: str, *, user):
    """The PI rewords why an account is paused (6 Dec 2026). Audited as its own entry, which the paused list shows from
    then on; the original pausing entry, with its reason, stays in the audit log unchanged."""
    from apps.audit.models import AuditEvent

    reason = (reason or "").strip()[:500]
    if ra.is_active or not reason:
        raise ValueError("Only a paused account's reason can be corrected, and the new reason cannot be empty.")
    ev = (AuditEvent.objects.filter(action="accounts.user_deactivated", object_type="User", object_id=str(ra.pk))
          .order_by("-created_at").first())
    log_action("accounts.pause_reason_corrected", ra, {"reason": reason, "replaces_event": ev.pk if ev else None,
                                                       "previous_reason": (ev.metadata or {}).get("reason", "") if ev else "",
                                                       "username": ra.username, "user_id": user.id}, user=user)


def _open_held(user) -> dict:
    """Open work still on this account that is not theirs by finding it (found_by): what pausing would strand."""
    from apps.kii.models import KIIRecord, KIIStatus

    return {
        "main": open_main_work().filter(assigned_ra=user).exclude(found_by=user).count(),
        "kii": KIIRecord.objects.filter(assigned_ra=user).exclude(status__in=[KIIStatus.COMPLETED, KIIStatus.DECLINED])
        .exclude(found_by=user).count(),
    }


class AccountStatusView(APIView):
    """POST /api/v1/ra/accounts/<id>/status/ {active: true|false, reason} -- the PI pauses or reactivates a research
    assistant (25 Nov 2026). The PI paused the call RAs who weren't contacting organisations; they contact him to be
    reactivated and given work. Only the PI; a reason is required and both directions are audited.

    Pausing is refused while the RA still holds open work they didn't find themselves -- it would sit on an account
    nobody can sign in to, and no respondent would be called. Move it first (Give work, below). Reactivating gives no
    work by itself.
    """

    permission_classes = [CanManageRATeam]

    def post(self, request, pk):
        from apps.accounts.models import User

        if getattr(request.user.role, "name", "") != "PI_ADMIN":
            return _error("forbidden", "Only the PI pauses or reactivates a research assistant.", 403)
        ra = get_object_or_404(User.objects.select_related("role"), pk=pk, role__name__in=RA_ROLES)
        active = request.data.get("active")
        if not isinstance(active, bool):
            return _error("invalid_input", "Say whether the account is to be active (true) or paused (false).")
        reason = str(request.data.get("reason") or "").strip()
        if not reason:
            return _error("invalid_input", "Give a reason; it goes in the audit log.")
        name = ra.get_full_name() or ra.username
        if ra.is_active == active:
            return _error("invalid_input", f"{name} is already {'active' if active else 'paused'}.")
        if not active:
            held = _open_held(ra)
            if held["main"] or held["kii"]:
                return _error("has_open_work", f"{name} still holds {held['main']} open Main-400 case(s) and {held['kii']} open "
                                               "KII record(s). Give them to another research assistant first.", 409)
        ra.is_active = active
        ra.save(update_fields=["is_active"])
        log_action("accounts.user_reactivated" if active else "accounts.user_deactivated", ra,
                   {"role": ra.role.name, "reason": reason[:500], "username": ra.username, "user_id": request.user.id},
                   user=request.user)
        return Response({"id": ra.id, "username": ra.username, "is_active": ra.is_active})


CLOSED_WORKFLOW = ["S08", "S09", "S10", "S11", "S12", "S13", "S14"]


def open_main_work():
    """Main-400 cases and activated Reserves still to be completed -- what a research assistant can be given."""
    from django.db.models import Q

    from apps.sampling.models import SampleCase, SampleType

    return (SampleCase.objects.filter(Q(sample_type=SampleType.MAIN) | Q(sample_type=SampleType.RESERVE, status="ACTIVATED"))
            .exclude(workflow_status__in=CLOSED_WORKFLOW).exclude(metadata__has_key="duplicate_of"))


class AssignMainView(APIView):
    """POST /api/v1/ra/assign-main/ {ra_id|null, from: "unassigned"|<user id>, limit?, sample_ids?, preview?} -- give open
    Main-400 cases and activated Reserves to an RA, from the unassigned ones or from another account (most open work
    sat on one shared Contact RA account). Audited."""

    permission_classes = [CanManageRATeam]

    def post(self, request):
        from apps.accounts.models import User

        from .roles import ASSIGNED_CASE_ROLES

        data = request.data
        ra = None
        if data.get("ra_id") not in (None, ""):
            ra = User.objects.filter(pk=data.get("ra_id"), role__name__in=ASSIGNED_CASE_ROLES, is_active=True).first()
            if ra is None:
                return _error("invalid_input", "Cases go to an active Contact RA or Research Assistant (calls) account.")
        from apps.sampling.closure import QUANCollectionClosed, refuse_assignment

        try:
            refuse_assignment(ra)  # questionnaires closed: no case goes on an RA's list (PI, 6 Dec 2026)
        except QUANCollectionClosed as exc:
            return _error("quan_closed", str(exc), 409)
        cases = open_main_work().order_by("sample_id")
        if "found" in data and not isinstance(data.get("sample_ids"), list):
            return _error("invalid_input", "Name the cases whose finder you are recording.")
        if not data.get("found"):
            cases = keep_with_finder(cases, ra)
        if isinstance(data.get("sample_ids"), list):
            cases = cases.filter(sample_id__in=data["sample_ids"])
        elif data.get("from") == "unassigned":
            cases = cases.filter(assigned_ra=None)
        elif str(data.get("from", "")).isdigit():
            cases = cases.filter(assigned_ra_id=int(data["from"]))
        else:
            return _error("invalid_input", "Choose where the cases come from.")
        try:
            limit = int(data["limit"]) if data.get("limit") not in (None, "") else None
        except (TypeError, ValueError):
            return _error("invalid_input", "The number of cases must be a number.")
        ids = list(cases.values_list("sample_id", flat=True))[:limit] if limit else list(cases.values_list("sample_id", flat=True))
        if not data.get("preview"):
            from apps.sampling.models import SampleCase

            if "found" in data:
                refused = _record_finder(request, SampleCase, "sample_id", ids, ra)
                if refused:
                    return refused
            SampleCase.objects.filter(sample_id__in=ids).update(assigned_ra=ra)
            log_action("ra.assigned", request.user, {"study": "QUAN", "to": ra.username if ra else None,
                                                     "from": data.get("from"), "sample_ids": ids}, user=request.user)
        return Response({"count": len(ids), "sample_ids": ids})


class AssignKIIView(APIView):
    """POST /api/v1/ra/assign-kii/ {ra_id|null, kii_ids?: [...], from_unassigned?: true, limit?} -- give KII records to a
    Research Assistant (calls), or take them back. Main-400 cases use sample-cases/bulk-assign/."""

    permission_classes = [CanManageRATeam]

    def post(self, request):
        from apps.accounts.models import User
        from apps.kii.models import KIIRecord, KIIStatus

        data = request.data
        ra = None
        if data.get("ra_id") not in (None, ""):
            ra = User.objects.filter(pk=data.get("ra_id"), role__name=TELEPHONE_RA, is_active=True).first()
            if ra is None:
                return _error("invalid_input", "KII records go to an active Research Assistant (calls) account.")
        records = KIIRecord.objects.exclude(status__in=[KIIStatus.COMPLETED, KIIStatus.DECLINED]).order_by("kii_id")
        if "found" in data and not isinstance(data.get("kii_ids"), list):
            return _error("invalid_input", "Name the KII records whose finder you are recording.")
        if not data.get("found"):
            records = keep_with_finder(records, ra)
        if isinstance(data.get("kii_ids"), list):
            records = records.filter(kii_id__in=data["kii_ids"])
        elif data.get("from_unassigned"):
            records = records.filter(assigned_ra=None)
        else:
            return _error("invalid_input", "Name the KII records, or take them from the unassigned ones.")
        try:
            limit = int(data["limit"]) if data.get("limit") not in (None, "") else None
        except (TypeError, ValueError):
            return _error("invalid_input", "The number of records must be a number.")
        ids = list(records.values_list("kii_id", flat=True)[:limit] if limit else records.values_list("kii_id", flat=True))
        if not data.get("preview"):
            if "found" in data:
                refused = _record_finder(request, KIIRecord, "kii_id", ids, ra)
                if refused:
                    return refused
            KIIRecord.objects.filter(kii_id__in=ids).update(assigned_ra=ra, updated_at=timezone.now())
            log_action("ra.assigned", request.user, {"study": "KII", "to": ra.username if ra else None, "kii_ids": ids},
                       user=request.user)
        return Response({"count": len(ids), "kii_ids": ids})


class CallersView(APIView):
    """GET /api/v1/ra/callers/ -- the active Research Assistant (calls) accounts, to assign a KII record to from its
    own page (23 Nov 2026). PI, Field Coordinator; Supervisor reads."""

    permission_classes = [CanManageRATeam]

    def get(self, request):
        from apps.accounts.models import User

        callers = User.objects.filter(role__name=TELEPHONE_RA, is_active=True).order_by("first_name", "username")
        return Response([{"id": u.id, "username": u.username, "name": u.get_full_name() or u.username} for u in callers])


class CreditOverrideView(APIView):
    """POST /api/v1/ra/credits/<id>/override/ {ra_id|null, kind, reason} -- the PI settles a credit by hand."""

    permission_classes = [CanManageRATeam]

    def post(self, request, pk):
        from apps.accounts.models import User

        if getattr(request.user.role, "name", "") != "PI_ADMIN":
            return _error("forbidden", "Only the PI changes a credit.", 403)
        credit = get_object_or_404(SubmissionCredit, pk=pk)
        ra = User.objects.filter(pk=request.data.get("ra_id")).first() if request.data.get("ra_id") not in (None, "") else None
        try:
            credits.override(credit, ra=ra, kind=str(request.data.get("kind", "")), reason=str(request.data.get("reason", "")),
                             user=request.user)
        except ValueError as exc:
            return _error("invalid_input", str(exc))
        return Response(_credit_row(credit))


def _payment_row(p) -> dict:
    return {"id": p.id, "ra": p.ra.username, "ra_name": p.ra.get_full_name() or p.ra.username, "paid_on": p.paid_on.isoformat(),
            "amount_usd": float(p.amount_usd), "method": p.method, "paid_to_number": p.paid_to_number, "note": p.note,
            "completions": p.credits.count()}


class PaymentView(APIView):
    """POST /api/v1/ra/payments/ {ra_id, paid_on, paid_to_number?, method?, note?, up_to?, preview?} -- the PI records
    that an RA was paid for everything owed to them (submitted on or before up_to, if given). It is also recorded as a
    study cost. With preview, says what would be paid and saves nothing."""

    permission_classes = [CanManageRATeam]

    def post(self, request):
        from datetime import date

        from apps.accounts.models import User

        if getattr(request.user.role, "name", "") != "PI_ADMIN":
            return _error("forbidden", "Only the PI records a payment.", 403)
        ra = User.objects.filter(pk=request.data.get("ra_id"), role__name__in=RA_ROLES).first()
        if ra is None:
            return _error("invalid_input", "Choose a research assistant.")
        due = ra_payments.owed(ra).order_by("submitted_at")
        try:
            if request.data.get("up_to"):
                up_to = date.fromisoformat(str(request.data["up_to"]))
                due = [c for c in due if timezone.localtime(c.submitted_at).date() <= up_to]
            paid_on = date.fromisoformat(str(request.data.get("paid_on") or timezone.localdate().isoformat()))
        except ValueError:
            return _error("invalid_input", "Dates are written YYYY-MM-DD.")
        due = list(due)
        if request.data.get("preview"):
            return Response({"ra": ra.username, "completions": len(due),
                             "amount_usd": float(sum((c.amount_usd for c in due), credits.Decimal("0.00")))})
        try:
            payment = ra_payments.record_payment(ra=ra, credits=due, paid_on=paid_on, user=request.user,
                                                 paid_to_number=str(request.data.get("paid_to_number", ""))[:32],
                                                 method=str(request.data.get("method") or "EcoCash")[:32],
                                                 note=str(request.data.get("note", "")))
        except ra_payments.PaymentError as exc:
            return _error("invalid_input", str(exc))
        return Response(_payment_row(payment), status=201)


class AdministerView(APIView):
    """POST /api/v1/ra/administer/<main|kii>/<SID-.../KII-...>/ {mode: PHONE|WHATSAPP_CALL, respondent_name?,
    role_category?, information_sheet_version, recording_consent?} -- the RA confirms the respondent's verbal consent
    (and, for the questionnaire, who they are), and gets the form link stamped with their name. Calls' people only."""

    permission_classes = [CanUseCalls]

    def post(self, request, kind, ident):
        if getattr(request.user.role, "name", "") == "SUPERVISOR_READONLY":
            return _error("forbidden", "Your role can read but not administer forms.", 403)
        d = request.data
        try:
            if kind == "main":
                url = administer_main(request.user, ident, mode=str(d.get("mode", "")), respondent_name=str(d.get("respondent_name", "")),
                                      role_category=str(d.get("role_category", "")),
                                      information_sheet_version=str(d.get("information_sheet_version", "")))
            elif kind == "kii":
                url = administer_kii(request.user, ident, mode=str(d.get("mode", "")),
                                     information_sheet_version=str(d.get("information_sheet_version", "")),
                                     recording_consent=bool(d.get("recording_consent")))
            else:
                return _error("not_found", "Unknown study.", 404)
        except AdministerError as exc:
            return _error(exc.code, str(exc), exc.status)
        return Response({"kobo_form_url": url})
