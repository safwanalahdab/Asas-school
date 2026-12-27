from datetime import date
from uuid import uuid4

from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from academics.models import (
    AcademicYear, GradeLevel, GradeSubject, Section, Subject,
    SupervisorScope, SupervisorScopeStage,
)
from accounts.models import User
from audit_logs.models import AuditLog

from .models import TeacherAssignment


class TeacherAssignmentBulkCreateTests(TestCase):
    url = "/api/v1/teaching/assignments/bulk/"

    def setUp(self):
        self.year = AcademicYear.objects.create(
            start_date=date(2026, 9, 1), end_date=date(2027, 6, 30),
        )
        self.subjects = [Subject.objects.create(name=f"مادة {n}") for n in range(5)]
        self.primary, self.primary_sections, self.primary_plans = self.make_grade("primary")
        self.prep, self.prep_sections, self.prep_plans = self.make_grade("preparatory")
        self.teacher = self.make_user("bulk-teacher", User.Role.TEACHER)
        self.other_teacher = self.make_user("bulk-other", User.Role.TEACHER)
        self.admin = self.make_user("bulk-admin", User.Role.SCHOOL_ADMIN)
        self.admin.user_permissions.set(
            Permission.objects.filter(codename="add_teacherassignment")
        )
        self.client = APIClient()
        self.login(self.admin)

    def make_grade(self, stage):
        grade = GradeLevel.objects.create(stage=stage, name=f"صف {stage}")
        sections = [
            Section.objects.create(academic_year=self.year, grade_level=grade, name=name)
            for name in "ABCDEFGHIJK"
        ]
        plans = [
            GradeSubject.objects.create(
                academic_year=self.year, grade_level=grade, subject=subject,
            )
            for subject in self.subjects
        ]
        return grade, sections, plans

    def make_user(self, username, role):
        return User.objects.create_user(
            username=username, password="x", role=role, must_change_password=False,
        )

    def login(self, user):
        self.client.force_authenticate(user, token={"client": "web"})

    def item(self, plan, *sections):
        return {"grade_subject": str(plan.pk), "sections": [str(s.pk) for s in sections]}

    def post(self, *items, **extra):
        return self.client.post(self.url, {
            "teacher": str(self.teacher.pk), "start_date": "2026-09-01",
            "items": list(items), **extra,
        }, format="json")

    def assert_rejected(self, response, status_code=400):
        self.assertEqual(response.status_code, status_code, response.data)
        self.assertFalse(TeacherAssignment.objects.filter(teacher=self.teacher).exists())
        self.assertFalse(AuditLog.objects.exists())

    def test_creates_several_subjects_grades_and_sections(self):
        a, b = self.primary_sections[:2]
        response = self.post(
            self.item(self.primary_plans[0], a, b),
            self.item(self.primary_plans[1], b),
            self.item(self.prep_plans[0], self.prep_sections[0]),
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["code"], "TEACHER_ASSIGNMENTS_CREATED")
        self.assertEqual(len(response.data["data"]), 4)
        self.assertEqual(
            set(TeacherAssignment.objects.values_list(
                "teacher_id", "grade_subject_id", "section_id", "end_date",
            )),
            {
                (self.teacher.pk, self.primary_plans[0].pk, a.pk, None),
                (self.teacher.pk, self.primary_plans[0].pk, b.pk, None),
                (self.teacher.pk, self.primary_plans[1].pk, b.pk, None),
                (self.teacher.pk, self.prep_plans[0].pk, self.prep_sections[0].pk, None),
            },
        )
        self.assertEqual(
            set(AuditLog.objects.filter(action="CREATE", actor=self.admin)
                .values_list("target_id", flat=True)),
            {row["id"] for row in response.data["data"]},
        )

    def test_one_overlap_saves_nothing_and_names_the_pair(self):
        a, b = self.primary_sections[:2]
        plan = self.primary_plans[0]
        TeacherAssignment.objects.create(
            teacher=self.other_teacher, grade_subject=plan, section=b,
            start_date=date(2026, 9, 1),
        )
        response = self.post(self.item(self.primary_plans[1], a), self.item(plan, a, b))
        self.assert_rejected(response)
        first, second = response.data["errors"]["items"]
        self.assertEqual(first, {})
        self.assertEqual(set(second["sections"]), {str(b.pk)})
        self.assertIn("متداخل", second["sections"][str(b.pk)][0])

    def test_another_pair_of_the_same_subject_and_section_is_not_an_overlap(self):
        a, b = self.primary_sections[:2]
        first, second = self.primary_plans[:2]
        for plan, section in ((first, b), (second, a)):
            TeacherAssignment.objects.create(
                teacher=self.other_teacher, grade_subject=plan, section=section,
                start_date=date(2026, 9, 1),
            )
        response = self.post(self.item(first, a), self.item(second, b))
        self.assertEqual(response.status_code, 201, response.data)

    def test_period_after_an_ended_assignment(self):
        a, plan = self.primary_sections[0], self.primary_plans[0]
        TeacherAssignment.objects.create(
            teacher=self.other_teacher, grade_subject=plan, section=a,
            start_date=date(2026, 9, 1), end_date=date(2026, 12, 31),
        )
        self.assert_rejected(self.post(self.item(plan, a), start_date="2026-12-31"))
        self.assertEqual(
            self.post(self.item(plan, a), start_date="2027-01-01").status_code, 201,
        )

    def test_invalid_requests_save_nothing(self):
        a, plan = self.primary_sections[0], self.primary_plans[0]
        good = self.item(plan, a)
        cases = {
            "no items": self.post(),
            "no sections": self.post(self.item(plan)),
            "duplicate in one item": self.post(self.item(plan, a, a)),
            "duplicate across items": self.post(good, good),
            "section of another grade": self.post(self.item(plan, self.prep_sections[0])),
            "unknown section": self.post({**good, "sections": [str(uuid4())]}),
            "unknown subject": self.post({**good, "grade_subject": str(uuid4())}),
            "start outside year": self.post(good, start_date="2026-08-01"),
            "end before start": self.post(good, start_date="2026-10-01", end_date="2026-09-15"),
            "not a teacher": self.post(good, teacher=str(self.admin.pk)),
            "over the limit": self.post(*(
                self.item(p, *self.primary_sections) for p in self.primary_plans
            )),
        }
        for name, response in cases.items():
            with self.subTest(name):
                self.assert_rejected(response)

    def test_requires_add_permission_and_web_session(self):
        item = self.item(self.primary_plans[0], self.primary_sections[0])
        self.client.force_authenticate(self.admin, token={"client": "mobile"})
        self.assert_rejected(self.post(item), 403)
        self.login(self.teacher)
        self.assert_rejected(self.post(item), 403)

    def test_supervisor_cannot_include_another_stage(self):
        supervisor = self.make_user("bulk-supervisor", User.Role.SUPERVISOR)
        supervisor.user_permissions.set(
            Permission.objects.filter(codename="add_teacherassignment")
        )
        self.login(supervisor)
        inside = self.item(self.primary_plans[0], self.primary_sections[0])
        outside = self.item(self.prep_plans[0], self.prep_sections[0])
        self.assert_rejected(self.post(inside), 403)
        scope = SupervisorScope.objects.create(
            supervisor=supervisor, scope_type="selected_stages",
        )
        SupervisorScopeStage.objects.create(scope=scope, stage="primary")
        self.assert_rejected(self.post(inside, outside), 403)
        self.assertEqual(self.post(inside).status_code, 201)

    def test_query_count_does_not_grow_with_assignments(self):
        def count(*items):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.post(*items).status_code, 201)
            return len(queries)

        one = count(self.item(self.primary_plans[0], self.primary_sections[0]))
        fifty = count(*(
            self.item(plan, *self.prep_sections[:10]) for plan in self.prep_plans
        ))
        self.assertEqual(TeacherAssignment.objects.count(), 51)
        self.assertEqual(one, fifty)
