import threading
from datetime import date, timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from academics.models import AcademicYear, GradeLevel, GradeSubject, Section, Subject
from accounts.models import User
from audit_logs.models import AuditLog
from homework.models import Homework

from .models import TeacherAssignment
from .views import TeacherAssignmentViewSet


class AssignmentFixtureMixin:
    url = "/api/v1/teaching/assignments/"

    def setUp(self):
        self.today = timezone.localdate()
        self.year = AcademicYear.objects.create(
            start_date=self.today - timedelta(days=150),
            end_date=self.today + timedelta(days=150),
        )
        grade = GradeLevel.objects.create(stage="primary", name="الأول")
        self.section, self.other_section = [
            Section.objects.create(academic_year=self.year, grade_level=grade, name=name)
            for name in ("أ", "ب")
        ]
        self.plan = GradeSubject.objects.create(
            academic_year=self.year, grade_level=grade,
            subject=Subject.objects.create(name="الرياضيات"),
        )
        self.teacher, self.other_teacher = [
            User.objects.create_user(
                username=name, password="x", role=User.Role.TEACHER,
                must_change_password=False,
            )
            for name in ("safety-one", "safety-two")
        ]
        self.root = User.objects.create_superuser(username="safety-root", password="x")
        self.client = self.make_client()

    def make_client(self):
        client = APIClient()
        client.force_authenticate(self.root, token={"client": "web"})
        return client

    def assign(self, *, start=-30, end=None, section=None, teacher=None):
        return TeacherAssignment.objects.create(
            teacher=teacher or self.teacher, grade_subject=self.plan,
            section=section or self.section,
            start_date=self.today + timedelta(days=start),
            end_date=None if end is None else self.today + timedelta(days=end),
        )

    def payload(self, **extra):
        return {
            "teacher": str(self.teacher.pk), "grade_subject": str(self.plan.pk),
            "section": str(self.section.pk), "start_date": str(self.today), **extra,
        }

    def bulk_payload(self):
        return {
            "teacher": str(self.other_teacher.pk), "start_date": str(self.today),
            "items": [{
                "grade_subject": str(self.plan.pk), "sections": [str(self.section.pk)],
            }],
        }

    def detail(self, assignment, action=""):
        return f"{self.url}{assignment.pk}/{action}"


class AssignmentWithHomeworkTests(AssignmentFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.assignment = self.assign()
        Homework.objects.create(
            teacher_assignment=self.assignment, title="واجب", description="وصف",
            homework_date=self.today, due_date=self.today, created_by=self.teacher,
        )

    def test_delete_is_blocked_with_a_clear_message(self):
        response = self.client.delete(self.detail(self.assignment))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "TEACHER_ASSIGNMENT_DELETE_BLOCKED")
        self.assertTrue(TeacherAssignment.objects.filter(pk=self.assignment.pk).exists())
        self.assertFalse(AuditLog.objects.exists())

    def test_teacher_and_section_cannot_change(self):
        for field, value in (
            ("teacher", self.other_teacher), ("section", self.other_section),
        ):
            with self.subTest(field):
                response = self.client.patch(
                    self.detail(self.assignment), {field: str(value.pk)}, format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["code"], "TEACHER_ASSIGNMENT_HAS_HOMEWORK")
                self.assertIn(field, response.data["errors"])
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.teacher, self.teacher)
        self.assertEqual(self.assignment.section, self.section)

    def test_dates_and_unchanged_values_can_still_be_sent(self):
        response = self.client.patch(self.detail(self.assignment), {
            "teacher": str(self.teacher.pk), "section": str(self.section.pk),
            "end_date": str(self.today + timedelta(days=5)),
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)


class AssignmentAvailabilityTests(AssignmentFixtureMixin, TestCase):
    def test_inactive_choices_are_rejected_by_both_endpoints(self):
        self.other_teacher.is_active = False
        self.other_teacher.save()
        cases = (
            ("teacher", lambda: None, lambda: None),
            ("section",
             lambda: Section.objects.update(is_active=False),
             lambda: Section.objects.update(is_active=True)),
            ("grade_subject",
             lambda: GradeSubject.objects.update(is_active=False),
             lambda: GradeSubject.objects.update(is_active=True)),
            ("grade_subject",
             lambda: AcademicYear.objects.update(status="closed"),
             lambda: AcademicYear.objects.update(status="draft")),
        )
        for field, disable, restore in cases:
            with self.subTest(field):
                disable()
                teacher = self.other_teacher if field == "teacher" else self.teacher
                single = self.client.post(
                    self.url, self.payload(teacher=str(teacher.pk)), format="json",
                )
                self.assertEqual(single.status_code, 400)
                self.assertEqual(set(single.data["errors"]), {field})
                bulk = self.client.post(f"{self.url}bulk/", {
                    **self.bulk_payload(), "teacher": str(teacher.pk),
                }, format="json")
                self.assertEqual(bulk.status_code, 400)
                restore()
        self.assertFalse(TeacherAssignment.objects.exists())

    def test_assignment_of_a_deactivated_teacher_can_be_ended(self):
        assignment = self.assign()
        self.teacher.is_active = False
        self.teacher.save()
        Section.objects.update(is_active=False)
        response = self.client.post(
            self.detail(assignment, "end/"), {"end_date": str(self.today)}, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)


class AssignmentPeriodTests(AssignmentFixtureMixin, TestCase):
    def end(self, assignment, days):
        return self.client.post(
            self.detail(assignment, "end/"),
            {"end_date": str(self.today + timedelta(days=days))}, format="json",
        )

    def test_future_or_current_end_can_move_but_a_past_one_cannot(self):
        self.assertEqual(self.end(self.assign(end=20), 10).status_code, 200)
        self.assertEqual(
            self.end(self.assign(end=0, section=self.other_section), 3).status_code, 200,
        )
        TeacherAssignment.objects.all().delete()
        past = self.end(self.assign(end=-1), 10)
        self.assertEqual(past.status_code, 400)
        self.assertEqual(past.data["code"], "TEACHER_ASSIGNMENT_ALREADY_ENDED")

    def test_moving_the_end_cannot_overlap_the_next_assignment(self):
        assignment = self.assign(end=5)
        self.assign(start=6, teacher=self.other_teacher)
        self.assertEqual(self.end(assignment, 6).status_code, 400)

    def test_status_filter(self):
        rows = {
            "ended": self.assign(start=-30, end=-1),
            "active": self.assign(start=0, end=0),
            "upcoming": self.assign(start=1),
        }
        for value, expected in rows.items():
            with self.subTest(value):
                response = self.client.get(self.url, {"status": value})
                self.assertEqual(
                    [row["id"] for row in response.data["data"]["results"]],
                    [str(expected.pk)],
                )
        self.assertEqual(self.client.get(self.url, {"status": "x"}).status_code, 400)


class AssignmentConcurrencyTests(AssignmentFixtureMixin, TransactionTestCase):
    def test_simultaneous_single_and_bulk_requests_cannot_overlap(self):
        """The bulk request arrives after the single one validated, before it saved."""
        validated, release = threading.Event(), threading.Event()
        statuses = {}
        original = TeacherAssignmentViewSet.perform_create

        def paused_create(view, serializer):
            validated.set()
            release.wait(10)
            original(view, serializer)

        def send(name, url, body):
            try:
                statuses[name] = self.make_client().post(url, body, format="json").status_code
            finally:
                connection.close()

        with patch.object(TeacherAssignmentViewSet, "perform_create", paused_create):
            single = threading.Thread(
                target=send, args=("single", self.url, self.payload()),
            )
            bulk = threading.Thread(
                target=send, args=("bulk", f"{self.url}bulk/", self.bulk_payload()),
            )
            single.start()
            self.assertTrue(validated.wait(10))
            bulk.start()
            # Without the lock the bulk request would finish within this wait.
            bulk.join(1)
            release.set()
            single.join(10)
            bulk.join(10)

        self.assertEqual(statuses, {"single": 201, "bulk": 400})
        self.assertEqual(TeacherAssignment.objects.count(), 1)
