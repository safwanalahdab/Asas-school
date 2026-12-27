from django.db.models import Q
from django.utils import timezone

from teaching.models import TeacherAssignment


def teacher_student_scope_applies(user):
    return bool(
        user is not None
        and getattr(user, "is_authenticated", False)
        and not getattr(user, "is_superuser", False)
        and getattr(user, "role", None) == "teacher"
    )


def _teacher_scope_assignments(user, *, on_date=None):
    on_date = on_date or timezone.localdate()
    return TeacherAssignment.objects.filter(teacher=user).filter(
        Q(end_date__isnull=True) | Q(end_date__gte=on_date)
    )


def filter_sections_by_teacher_scope(queryset, user, *, on_date=None):
    if not teacher_student_scope_applies(user):
        return queryset
    assignments = _teacher_scope_assignments(user, on_date=on_date)
    return queryset.filter(teacher_assignments__in=assignments).distinct()


def filter_enrollments_by_teacher_scope(queryset, user, *, on_date=None):
    if not teacher_student_scope_applies(user):
        return queryset
    assignments = _teacher_scope_assignments(user, on_date=on_date)
    return queryset.filter(
        section__teacher_assignments__in=assignments,
    ).distinct()


def filter_students_by_teacher_scope(queryset, user, *, on_date=None):
    if not teacher_student_scope_applies(user):
        return queryset
    assignments = _teacher_scope_assignments(user, on_date=on_date)
    return queryset.filter(
        enrollments__section__teacher_assignments__in=assignments,
    ).distinct()


def can_teacher_access_section(user, section, *, on_date=None):
    if not teacher_student_scope_applies(user):
        return True
    return filter_sections_by_teacher_scope(
        type(section).objects.filter(pk=section.pk),
        user,
        on_date=on_date,
    ).exists()


def can_teacher_access_enrollment(user, enrollment, *, on_date=None):
    if not teacher_student_scope_applies(user):
        return True
    return filter_enrollments_by_teacher_scope(
        type(enrollment).objects.filter(pk=enrollment.pk),
        user,
        on_date=on_date,
    ).exists()


def _filter_by_teacher_assignments(queryset, user, *, lookup, assignment_field):
    # A subquery keeps the annotated counts free of extra joins.
    if not teacher_student_scope_applies(user):
        return queryset
    return queryset.filter(**{
        f"{lookup}__in": _teacher_scope_assignments(user).values(assignment_field),
    })


def filter_assigned_academic_years(queryset, user):
    return _filter_by_teacher_assignments(
        queryset, user,
        lookup="pk", assignment_field="section__academic_year_id",
    )


def filter_assigned_terms(queryset, user):
    return _filter_by_teacher_assignments(
        queryset, user,
        lookup="academic_year_id", assignment_field="section__academic_year_id",
    )


def filter_assigned_grade_levels(queryset, user):
    return _filter_by_teacher_assignments(
        queryset, user,
        lookup="pk", assignment_field="section__grade_level_id",
    )


def filter_assigned_sections(queryset, user):
    return _filter_by_teacher_assignments(
        queryset, user, lookup="pk", assignment_field="section_id",
    )


def filter_assigned_subjects(queryset, user):
    return _filter_by_teacher_assignments(
        queryset, user,
        lookup="pk", assignment_field="grade_subject__subject_id",
    )


def filter_assigned_grade_subjects(queryset, user):
    return _filter_by_teacher_assignments(
        queryset, user, lookup="pk", assignment_field="grade_subject_id",
    )
