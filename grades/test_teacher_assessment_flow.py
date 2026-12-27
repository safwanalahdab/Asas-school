from datetime import timedelta
from importlib import import_module

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from academics.models import (
    AcademicYear, GradeLevel, GradeSubject, Section, Subject, Term,
)
from accounts.models import User
from accounts.permission_catalog import ALL_MANAGEABLE_PERMISSIONS
from accounts.permissions import has_direct_permission
from accounts.services import _permissions_for_role
from students.models import Enrollment, Student
from teaching.models import TeacherAssignment


ASSESSMENTS_URL = "/api/v1/grades/assessments/"
LOOKUPS = (
    "academic-years", "terms", "grade-levels", "sections", "subjects",
    "grade-subjects",
)


class TeacherAssessmentFlowTests(TestCase):
    """The teacher role alone covers the whole assessment form."""

    def setUp(self):
        self.today = timezone.localdate()
        self.teacher = self.make_user("flow-teacher", User.Role.TEACHER)
        self.other_teacher = self.make_user("flow-other", User.Role.TEACHER)
        self.admin = self.make_user("flow-admin", User.Role.SCHOOL_ADMIN)

        self.mine = self.make_scope("active", 0, "الأول", "الرياضيات")
        self.old = self.make_scope("closed", 400, "الثاني", "العلوم")
        year, grade = self.mine["year"], self.mine["grade"]
        self.other_section = Section.objects.create(
            academic_year=year, grade_level=grade, name="ب",
        )
        self.other_subject = GradeSubject.objects.create(
            academic_year=year, grade_level=grade,
            subject=Subject.objects.create(name="الفيزياء"),
        )
        self.assign(self.teacher, self.mine["section"], self.mine["grade_subject"])
        self.assign(self.other_teacher, self.other_section, self.other_subject)
        self.assign(
            self.teacher, self.old["section"], self.old["grade_subject"],
            start=self.today - timedelta(days=420),
            end=self.today - timedelta(days=380),
        )
        student = Student.objects.create(
            first_name="أحمد", father_name="محمود", mother_name="سارة",
            last_name="خالد", gender=Student.Gender.MALE,
            birth_date=self.today - timedelta(days=3650),
        )
        self.enrollment = Enrollment.objects.create(
            student=student, academic_year=year, section=self.mine["section"],
            enrollment_date=self.today - timedelta(days=20),
        )

    def make_user(self, username, role):
        return User.objects.create_user(
            username=username, password="x", role=role, must_change_password=False,
        )

    def make_scope(self, status, days_ago, grade_name, subject_name):
        middle = self.today - timedelta(days=days_ago)
        start, end = middle - timedelta(days=60), middle + timedelta(days=60)
        year = AcademicYear.objects.create(
            start_date=start, end_date=end, status=status,
        )
        grade = GradeLevel.objects.create(
            stage=GradeLevel.Stage.PRIMARY, name=grade_name,
        )
        subject = Subject.objects.create(name=subject_name)
        return {
            "year": year,
            "grade": grade,
            "subject": subject,
            "term": Term.objects.create(
                academic_year=year, number=1, start_date=start, end_date=end,
            ),
            "section": Section.objects.create(
                academic_year=year, grade_level=grade, name="أ",
            ),
            "grade_subject": GradeSubject.objects.create(
                academic_year=year, grade_level=grade, subject=subject,
            ),
        }

    def assign(self, teacher, section, grade_subject, *, start=None, end=None):
        return TeacherAssignment.objects.create(
            teacher=teacher, section=section, grade_subject=grade_subject,
            start_date=start or self.today - timedelta(days=30), end_date=end,
        )

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user, token={"client": "web"})
        return client

    def lookup_ids(self, user, route):
        response = self.client_for(user).get(f"/api/v1/academics/{route}/")
        self.assertEqual(response.status_code, 200, route)
        return {str(item["id"]) for item in response.data["data"]["results"]}

    def payload(self, **overrides):
        return {
            "section": str(self.mine["section"].pk),
            "grade_subject": str(self.mine["grade_subject"].pk),
            "term": str(self.mine["term"].pk),
            "title": "مذاكرة",
            "max_score": "20",
            "assessment_date": str(self.today),
            **overrides,
        }

    def assert_only_assigned_lookups(self):
        keys = ("year", "term", "grade", "section", "subject", "grade_subject")
        for route, key in zip(LOOKUPS, keys, strict=True):
            with self.subTest(route=route):
                self.assertEqual(
                    self.lookup_ids(self.teacher, route), {str(self.mine[key].pk)},
                )

    def test_lookups_show_only_assigned_resources(self):
        self.assert_only_assigned_lookups()

    def test_admin_permissions_do_not_widen_teacher_lookups(self):
        self.teacher.user_permissions.set(
            _permissions_for_role(User.Role.SCHOOL_ADMIN)
        )
        self.assert_only_assigned_lookups()
        url = f"/api/v1/academics/sections/{self.other_section.pk}/"
        self.assertEqual(self.client_for(self.teacher).get(url).status_code, 404)

    def test_other_roles_still_see_everything(self):
        self.assertEqual(len(self.lookup_ids(self.admin, "sections")), 3)
        self.assertEqual(len(self.lookup_ids(self.admin, "terms")), 2)

    def test_unassigned_teacher_sees_empty_lookups(self):
        newcomer = self.make_user("flow-new", User.Role.TEACHER)
        for route in LOOKUPS:
            with self.subTest(route=route):
                self.assertEqual(self.lookup_ids(newcomer, route), set())

    def test_section_students_count_is_not_inflated_by_assignments(self):
        self.assign(self.teacher, self.mine["section"], self.other_subject)
        response = self.client_for(self.teacher).get("/api/v1/academics/sections/")
        results = response.data["data"]["results"]
        self.assertEqual([item["students_count"] for item in results], [1])

    def test_teacher_completes_assessment_with_values_from_lookups(self):
        client = self.client_for(self.teacher)
        created = client.post(ASSESSMENTS_URL, self.payload(
            section=self.lookup_ids(self.teacher, "sections").pop(),
            grade_subject=self.lookup_ids(self.teacher, "grade-subjects").pop(),
            term=self.lookup_ids(self.teacher, "terms").pop(),
        ), format="json")
        self.assertEqual(created.status_code, 201, created.data)
        assessment_id = created.data["data"]["id"]
        listed = client.get(ASSESSMENTS_URL).data["data"]["results"]
        self.assertEqual([str(item["id"]) for item in listed], [str(assessment_id)])

    def test_teacher_cannot_create_outside_assignment(self):
        client = self.client_for(self.teacher)
        for overrides in (
            {"section": str(self.other_section.pk)},
            {"grade_subject": str(self.other_subject.pk)},
        ):
            with self.subTest(overrides=overrides):
                response = client.post(
                    ASSESSMENTS_URL, self.payload(**overrides), format="json",
                )
                self.assertEqual(response.status_code, 403)

    def test_teacher_lookups_stay_read_only(self):
        client = self.client_for(self.teacher)
        url = f"/api/v1/academics/sections/{self.mine['section'].pk}/"
        self.assertEqual(client.patch(url, {}, format="json").status_code, 403)
        self.assertEqual(client.delete(url).status_code, 403)

    def test_backfill_adds_lookups_and_keeps_manual_permissions(self):
        migration = import_module(
            "academics.migrations.0006_backfill_teacher_lookup_permissions"
        )
        manual = next(
            permission
            for permission in _permissions_for_role(User.Role.SCHOOL_ADMIN)
            if permission.codename == "view_behaviornote"
        )
        self.teacher.user_permissions.set([manual])
        self.admin.user_permissions.clear()

        class SchemaEditor:
            pass

        SchemaEditor.connection = connection
        migration.grant_existing_teachers_lookup_permissions(apps, SchemaEditor)

        expected = {f"academics.view_{model}" for model, _ in migration.LOOKUP_MODELS}
        self.assertLessEqual(expected, ALL_MANAGEABLE_PERMISSIONS)
        for code in expected | {"behavior.view_behaviornote"}:
            self.assertTrue(has_direct_permission(self.teacher, code), code)
        self.assertFalse(self.admin.user_permissions.exists())
