"""قواعد التكليف المشتركة بين الإنشاء المفرد والإنشاء المتعدد."""

from django.db.models import Q

from academics.models import AcademicYear, GradeSubject

from .models import TeacherAssignment


OVERLAP_MESSAGE = "يوجد تكليف آخر متداخل زمنيًا لنفس المادة والشعبة."


def lock_grade_subjects(ids):
    """Serialize overlap checks per subject; needs an open transaction.

    Every writer takes this lock before checking for overlaps. The fixed order
    avoids deadlocks, and ``no_key`` leaves inserts elsewhere unblocked.
    """
    return list(
        GradeSubject.objects
        .select_related("academic_year", "grade_level", "subject")
        .filter(pk__in=ids)
        .order_by("pk")
        .select_for_update(of=("self",), no_key=True)
    )


def availability_errors(*, grade_subject, section):
    """Reject a subject or section that may not receive new assignments."""
    errors = {}
    if not grade_subject.is_active:
        errors["grade_subject"] = ["مادة الصف المحددة غير فعالة."]
    elif grade_subject.academic_year.status == AcademicYear.Status.CLOSED:
        errors["grade_subject"] = ["السنة الدراسية لهذه المادة مغلقة."]
    if not section.is_active:
        errors["section"] = ["الشعبة المحددة غير فعالة."]
    return errors


def assignment_errors(*, grade_subject, section, start_date, end_date):
    """Check one subject/section pair in memory, without touching the database.

    ``grade_subject.academic_year`` should already be loaded.
    """
    errors = {}

    if grade_subject.academic_year_id != section.academic_year_id:
        errors.setdefault("section", []).append(
            "يجب أن تكون الشعبة والمادة ضمن نفس السنة الدراسية."
        )

    if grade_subject.grade_level_id != section.grade_level_id:
        errors.setdefault("section", []).append(
            "يجب أن تكون الشعبة والمادة تابعتين لنفس الصف."
        )

    year = grade_subject.academic_year

    if start_date and not year.start_date <= start_date <= year.end_date:
        errors["start_date"] = [
            "يجب أن يكون تاريخ بداية التكليف ضمن حدود السنة الدراسية."
        ]

    if start_date and end_date and end_date < start_date:
        errors["end_date"] = [
            "لا يمكن أن يسبق تاريخ نهاية التكليف تاريخ بدايته."
        ]

    if end_date and not year.start_date <= end_date <= year.end_date:
        errors["end_date"] = [
            "يجب أن يكون تاريخ نهاية التكليف ضمن حدود السنة الدراسية."
        ]

    return errors


def overlapping_assignments(*, start_date, end_date):
    """Assignments whose period intersects the given one; both ends count."""
    queryset = TeacherAssignment.objects.filter(
        Q(end_date__isnull=True) | Q(end_date__gte=start_date)
    )
    if end_date:
        queryset = queryset.filter(start_date__lte=end_date)
    return queryset
