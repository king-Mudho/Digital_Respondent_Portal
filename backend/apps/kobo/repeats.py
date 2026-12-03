"""One organisation, one questionnaire (PI, 3 Dec 2026).

The study's unit is the organisation -- a sample case -- so 400 is 400 organisations, not 400 forms. A respondent or RA
sometimes submits a second form for the same case (a re-submission, a second person, a mistake). Until 3 Dec 2026 each
passed form counted toward 400 and each earned an RA credit: 116 passed forms covered 109 organisations, and two RAs
were credited twice for one organisation on the same day.

The first form for a case is the earliest submitted one that has not been rejected. If it is later rejected, the next
one becomes the first. Every later form is a repeat: it goes to QA as a query, earns no credit, and is not counted.
"""

from django.db.models import Q

from .models import QAStatus, QUANSubmission


def earlier_form(submission: QUANSubmission) -> QUANSubmission | None:
    """The form for this submission's case that came before it and still stands, or None if this is the first."""
    return (QUANSubmission.objects.filter(sample_case_id=submission.sample_case_id)
            .exclude(pk=submission.pk).exclude(qa_status=QAStatus.REJECTED)
            .filter(Q(submitted_at__lt=submission.submitted_at) | Q(submitted_at=submission.submitted_at, pk__lt=submission.pk))
            .order_by("submitted_at", "pk").first())


def completed_case_count() -> int:
    """Organisations (sample cases) with at least one questionnaire passed QA -- the figure that counts toward 400."""
    return QUANSubmission.objects.filter(qa_status=QAStatus.QA_PASSED).values("sample_case_id").distinct().count()


def extra_passed_forms() -> int:
    """Passed forms beyond the first for their organisation -- shown, never counted."""
    return QUANSubmission.objects.filter(qa_status=QAStatus.QA_PASSED).count() - completed_case_count()
