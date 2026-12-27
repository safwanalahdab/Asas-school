from django.db import transaction
from rest_framework.exceptions import PermissionDenied, ValidationError

from academics.models import Section
from academics.supervisor_academic_scope import (
    scope_allows_stage,
    supervisor_academic_scope_for,
)
from audit_logs.models import AuditLog
from audit_logs.services import build_audit_event, get_actor_display

from .models import TeacherAssignment
from .rules import (
    OVERLAP_MESSAGE,
    assignment_errors,
    availability_errors,
    lock_grade_subjects,
    overlapping_assignments,
)


NOT_FOUND_MESSAGE = "المعرّف المحدد غير موجود."


@transaction.atomic
def create_teacher_assignments(*, actor, teacher, start_date, end_date, items):
    """Create one assignment per subject/section pair, all or nothing.

    The number of queries is constant: it does not grow with the pairs.
    """
    subject_ids = {item["grade_subject"] for item in items}
    section_ids = {pk for item in items for pk in item["sections"]}

    subjects = {
        subject.pk: subject for subject in lock_grade_subjects(subject_ids)
    }
    sections = (
        Section.objects
        .select_related("academic_year", "grade_level")
        .in_bulk(section_ids)
    )

    _require_supervisor_scope(actor, subjects.values(), sections.values())

    taken = set(
        overlapping_assignments(start_date=start_date, end_date=end_date)
        .filter(grade_subject__in=subject_ids, section__in=section_ids)
        .values_list("grade_subject_id", "section_id")
    )

    assignments = []
    errors = [{} for _ in items]
    for item, item_errors in zip(items, errors):
        subject = subjects.get(item["grade_subject"])
        if subject is None:
            item_errors["grade_subject"] = [NOT_FOUND_MESSAGE]
            continue

        for section_id in item["sections"]:
            section = sections.get(section_id)
            messages = _pair_messages(
                subject, section, start_date, end_date,
                is_taken=(subject.pk, section_id) in taken,
            )
            if messages:
                item_errors.setdefault("sections", {})[str(section_id)] = messages
                continue
            assignments.append(TeacherAssignment(
                teacher=teacher, grade_subject=subject, section=section,
                start_date=start_date, end_date=end_date,
            ))

    if any(errors):
        raise ValidationError({"items": errors})

    TeacherAssignment.objects.bulk_create(assignments)
    AuditLog.objects.bulk_create([
        _creation_event(actor, assignment) for assignment in assignments
    ])
    return assignments


def _pair_messages(subject, section, start_date, end_date, *, is_taken):
    if section is None:
        return [NOT_FOUND_MESSAGE]

    messages = [
        message
        for errors in (
            availability_errors(grade_subject=subject, section=section),
            assignment_errors(
                grade_subject=subject, section=section,
                start_date=start_date, end_date=end_date,
            ),
        )
        for group in errors.values()
        for message in group
    ]
    if is_taken:
        messages.append(OVERLAP_MESSAGE)

    label = f"{subject.subject.name} - {section.grade_level.name} - {section.name}"
    return [f"{label}: {message}" for message in messages]


def _require_supervisor_scope(actor, subjects, sections):
    scope = supervisor_academic_scope_for(actor)
    if all(
        scope_allows_stage(scope, item.grade_level.stage)
        for group in (subjects, sections)
        for item in group
    ):
        return
    raise PermissionDenied({
        "code": "SUPERVISOR_ACADEMIC_SCOPE_DENIED",
        "detail": "أحد التكليفات المحددة خارج نطاق مراحل الموجّه.",
    })


def _creation_event(actor, assignment):
    subject = assignment.grade_subject.subject
    return build_audit_event(
        actor=actor, module=AuditLog.Module.ACADEMICS,
        action=AuditLog.Action.CREATE,
        message=(
            f"أنشأ {get_actor_display(actor)} تكليف المعلم {assignment.teacher} "
            f"لمادة {subject} في {assignment.section}."
        ),
        target=assignment,
        metadata={
            "teacher": str(assignment.teacher),
            "subject": str(subject),
            "section": str(assignment.section),
            "start_date": assignment.start_date,
        },
    )
