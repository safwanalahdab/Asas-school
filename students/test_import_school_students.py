import datetime
import os
import tempfile
from io import StringIO

import openpyxl
from django.core.management import call_command
from django.test import TestCase

from academics.models import AcademicYear, GradeLevel, Section
from accounts.models import User
from students.management.commands.import_school_students import (
    normalize_phone,
    parse_date,
)
from students.models import Enrollment, GuardianStudent, Student


HEADER = [
    "رقم التسلسل",
    "رقم السجل العام",
    "كود الطالب",
    "اسم الطالب",
    "الكنية",
    "اسم الاب",
    "اسم الام",
    "اسم الجد",
    "الجنس",
    "مكان الولادة",
    "تاريخ الولادة",
    "الجنسية",
    "رقم الهاتف",
    "الصف",
    "المرحلة",
    "مستجد ام معيد",
    "تاريخ انتسابه الى المدرسة",
]


def student_row(seq, registry, first, last, father, mother, gender, birth, phone, klass, joined=None):
    return [
        seq, registry, None, first, last, father, mother, "", gender, "حمص",
        birth, "سوري", phone, klass, "", "مستجد", joined,
    ]


class HelperTests(TestCase):
    def test_phone_normalization(self):
        self.assertEqual(normalize_phone(944123456), ("0944123456", None))
        self.assertEqual(normalize_phone("+963 944-123-456"), ("0944123456", None))
        self.assertEqual(normalize_phone("٠٩٤٤١٢٣٤٥٦"), ("0944123456", None))
        self.assertEqual(normalize_phone(None), (None, "missing"))
        self.assertIsNone(normalize_phone("96480567")[0])

    def test_date_parsing(self):
        self.assertEqual(parse_date("3\\9\\2019"), (datetime.date(2019, 9, 3), None))
        self.assertEqual(parse_date("3\\9\\20219"), (datetime.date(2019, 9, 3), None))
        self.assertEqual(parse_date("21\\9\\2026س"), (datetime.date(2026, 9, 21), None))
        self.assertEqual(
            parse_date(datetime.datetime(2015, 1, 2)),
            (datetime.date(2015, 1, 2), None),
        )
        self.assertIsNone(parse_date("31\\2\\2015")[0])


class ImportCommandTestBase(TestCase):
    def setUp(self):
        self.actor = User.objects.create_superuser("importer", password="x")
        self.year = AcademicYear.objects.create(
            start_date=datetime.date(2026, 10, 1),
            end_date=datetime.date(2027, 7, 7),
            status=AcademicYear.Status.ACTIVE,
        )
        first = GradeLevel.objects.create(stage="primary", name="الأول")
        seventh = GradeLevel.objects.create(stage="preparatory", name="السابع")
        self.first_a = Section.objects.create(academic_year=self.year, grade_level=first, name="A")
        self.seventh_c = Section.objects.create(
            academic_year=self.year, grade_level=seventh, name="C بنين"
        )
        self.tmp = tempfile.mkdtemp()
        self.output = os.path.join(self.tmp, "out.xlsx")

    def write_file(self, sheets):
        path = os.path.join(self.tmp, "school.xlsx")
        workbook = openpyxl.Workbook()
        workbook.remove(workbook.active)
        for title, rows in sheets.items():
            ws = workbook.create_sheet(title)
            ws.append(HEADER)
            for row in rows:
                ws.append(row)
        workbook.save(path)
        return path

    def run_command(self, path, *extra):
        out = StringIO()
        call_command(
            "import_school_students", path,
            "--actor", "importer",
            "--output", self.output,
            "--default-enrollment-date", "2026-10-01",
            *extra,
            stdout=out,
        )
        return out.getvalue()

    def sample_file(self):
        return self.write_file({
            "الاول": [
                student_row(1, "10", "سارة", "الخطيب", "أحمد", "منى", "انثى", "3\\9\\2019", 944111222, "الأول A"),
                # Missing phone: needs the school, must be skipped.
                student_row(2, "11", "ليث", "العلي", "خالد", "هند", "ذكر", "1\\1\\2019", None, "الأول A"),
                # Shared phone with a different family: skipped.
                student_row(3, "12", "ريم", "حسن", "سمير", "دعاء", "انثى", "1\\2\\2019", 933000000, "الأول A"),
            ],
            "السابع": [
                # Sibling of سارة (same phone), with its own join date.
                student_row(1, "10", "عمر", "الخطيب", "أحمد", "منى", "ذكر", "5\\5\\2013", "0944111222", "السابع C", "17\\9\\2026"),
                student_row(2, "20", "يزن", "منصور", "نزار", "سلمى", "ذكر", "6\\6\\2013", 933000000, "السابع C"),
            ],
        })



class ImportSchoolStudentsCommandTests(ImportCommandTestBase):
    def test_dry_run_changes_nothing(self):
        output = self.run_command(self.sample_file(), "--dry-run")

        self.assertIn("طلاب تم إدخالهم: 2", output)
        self.assertIn("مرفوضون: 3", output)
        self.assertEqual(Student.objects.count(), 0)
        self.assertFalse(User.objects.filter(role=User.Role.GUARDIAN).exists())
        self.assertTrue(os.path.exists(self.output))

    def test_imports_family_under_one_phone_account(self):
        self.run_command(self.sample_file())

        guardian = User.objects.get(role=User.Role.GUARDIAN)
        self.assertEqual(guardian.username, "0944111222")
        self.assertEqual(guardian.phone_number, "0944111222")
        self.assertEqual(guardian.get_full_name(), "أحمد الخطيب")
        self.assertTrue(guardian.must_change_password)
        self.assertEqual(guardian.created_by, self.actor)

        links = GuardianStudent.objects.filter(guardian=guardian)
        self.assertEqual(
            sorted(link.student.first_name for link in links), ["سارة", "عمر"]
        )
        sara = Student.objects.get(first_name="سارة")
        self.assertEqual(sara.gender, Student.Gender.FEMALE)
        self.assertTrue(hasattr(sara, "health_profile"))
        self.assertEqual(
            Enrollment.objects.get(student=sara).section, self.first_a
        )
        omar_enrollment = Enrollment.objects.get(student__first_name="عمر")
        self.assertEqual(omar_enrollment.section, self.seventh_c)
        self.assertEqual(omar_enrollment.enrollment_date, datetime.date(2026, 9, 17))

        self.assertFalse(Student.objects.filter(first_name__in=["ليث", "ريم", "يزن"]).exists())

        workbook = openpyxl.load_workbook(self.output)
        account_rows = list(workbook["الحسابات"].iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(account_rows), 2)
        password = account_rows[0][4]
        self.assertRegex(password, r"^\d{8}$")
        self.assertEqual({row[4] for row in account_rows}, {password})
        self.assertTrue(guardian.check_password(password))
        rejected = list(workbook["لم يُدخل"].iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(rejected), 3)

    def test_rerun_is_idempotent(self):
        path = self.sample_file()
        self.run_command(path)
        output = self.run_command(path)

        self.assertIn("طلاب تم إدخالهم: 0", output)
        self.assertIn("موجودون مسبقًا: 2", output)
        self.assertEqual(Student.objects.count(), 2)
        self.assertEqual(User.objects.filter(role=User.Role.GUARDIAN).count(), 1)

    def test_reuses_existing_guardian_without_new_password(self):
        path = self.sample_file()
        self.run_command(path)
        Student.objects.filter(first_name="عمر").update(first_name="X")
        guardian = User.objects.get(role=User.Role.GUARDIAN)
        old_hash = guardian.password

        self.run_command(path)

        guardian.refresh_from_db()
        self.assertEqual(guardian.password, old_hash)
        self.assertEqual(GuardianStudent.objects.filter(guardian=guardian).count(), 3)

    def test_phone_used_by_staff_account_is_rejected(self):
        User.objects.create_user("0944111222", password="x", role=User.Role.TEACHER)

        output = self.run_command(self.sample_file())

        self.assertIn("طلاب تم إدخالهم: 0", output)
        self.assertEqual(Student.objects.count(), 0)

    def test_missing_join_date_without_default_is_rejected(self):
        path = self.sample_file()
        out = StringIO()
        call_command(
            "import_school_students", path,
            "--actor", "importer", "--output", self.output,
            stdout=out,
        )
        self.assertEqual(
            list(Student.objects.values_list("first_name", flat=True)), ["عمر"]
        )


class FamilyMatchingTests(ImportCommandTestBase):
    """Second batch: siblings of already-imported students, spelled differently."""

    def first_batch(self):
        return self.write_file({
            "الاول": [
                student_row(1, "30", "زيد", "السباعي", "عبدلله", "مرح ادريس", "ذكر", "1\\1\\2019", 988000001, "الأول A"),
                student_row(2, "31", "امير", "مبارك", "ماهر", "نور عبد المولى", "ذكر", "1\\1\\2019", 934000002, "الأول A"),
                student_row(3, "32", "عبد الملك", "مبارك", "محمد ماهر", "نور عبد المولى", "ذكر", "1\\1\\2018", 934000002, "الأول A"),
            ],
        })

    def test_second_batch_joins_existing_family_despite_spelling(self):
        self.run_command(self.first_batch())
        second = self.write_file({
            "الاول": [
                student_row(1, "40", "تيم", "السباعي", "عبدالله", "مرح ادريس", "ذكر", "2\\2\\2019", "0988000001", "الأول A"),
                student_row(2, "41", "وفاء", "مبارك", "محمد ماهر", "نور عبد المولى", "انثى", "3\\3\\2019", 934000002, "الأول A"),
            ],
        })

        output = self.run_command(second)

        self.assertIn("طلاب تم إدخالهم: 2", output)
        self.assertEqual(User.objects.filter(role=User.Role.GUARDIAN).count(), 2)
        self.assertEqual(
            GuardianStudent.objects.get(student__first_name="تيم").guardian.username,
            "0988000001",
        )

    def test_existing_phone_of_unrelated_family_is_rejected(self):
        self.run_command(self.first_batch())
        second = self.write_file({
            "الاول": [
                student_row(1, "50", "معتصم", "أبو واصل", "محمد خالد", "مريم داكي", "ذكر", "2\\2\\2019", 988000001, "الأول A"),
            ],
        })

        output = self.run_command(second)

        self.assertIn("طلاب تم إدخالهم: 0", output)
        self.assertFalse(Student.objects.filter(first_name="معتصم").exists())

    def test_same_father_and_mother_first_name_is_one_family(self):
        path = self.write_file({
            "الاول": [
                student_row(1, "60", "ليال", "طيلمات", "إبراهيم", "شادن مجج اتاسي", "انثى", "1\\1\\2019", 993000003, "الأول A"),
            ],
            "السابع": [
                student_row(1, "61", "ربا", "طليمات", "إبراهيم", "شادن الاتاسي", "انثى", "1\\1\\2013", 993000003, "السابع C"),
            ],
        })

        output = self.run_command(path)

        self.assertIn("طلاب تم إدخالهم: 2", output)
        self.assertEqual(User.objects.filter(role=User.Role.GUARDIAN).count(), 1)
