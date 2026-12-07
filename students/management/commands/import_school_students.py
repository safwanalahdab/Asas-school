"""
One-off import of the school's 2026/2027 student workbook.

The school no longer provides national IDs. Each family is identified by the
guardian phone number, which becomes the guardian account username. A random
temporary password is issued per new guardian account and written to the
credentials workbook given with --output, for the administration to hand out.

Rows that need data from the school are skipped and listed with the reason in
the same workbook; nothing is guessed.

Run with --dry-run first: everything is executed inside a transaction that is
rolled back, and no passwords are generated.
"""

import collections
import datetime
import re
from dataclasses import dataclass, field

import openpyxl
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from academics.models import AcademicYear, Section
from accounts.models import User
from accounts.services import assign_temporary_password
from finance.services import ensure_financial_account_for_enrollment
from students.models import Enrollment, GuardianStudent, Student
from students.serializers import EnrollmentSerializer
from students.services import ensure_student_health_profile


ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

GENDERS = {
    "ذكر": Student.Gender.MALE,
    "انثى": Student.Gender.FEMALE,
    "أنثى": Student.Gender.FEMALE,
}

# Agreed with the school: obvious year typos in the birth date column.
YEAR_FIXES = {
    "20219": "2019",
    "20113": "2013",
    "2912": "2012",
}

# File grade name -> system grade name, when they differ beyond spelling.
GRADE_ALIASES = {
    "الثالث الثانوي": "البكالوريا",
}

# Registry numbers are unique per stage in the school's records.
STAGE_BY_GRADE = {
    "الاول": "primary",
    "الثاني": "primary",
    "الثالث": "primary",
    "الرابع": "primary",
    "الخامس": "primary",
    "السادس": "primary",
    "السابع": "preparatory",
    "الثامن": "preparatory",
    "التاسع": "preparatory",
    "العاشر": "secondary",
    "الحادي عشر": "secondary",
    "البكالوريا": "secondary",
}

MIN_BIRTH_YEAR = 2005
MAX_BIRTH_YEAR = 2023

GUARDIAN_RELATIONSHIP = "ولي الأمر"

HEADERS = {
    "registry": "رقم السجل العام",
    "first_name": "اسم الطالب",
    "last_name": "الكنية",
    "father_name": "اسم الاب",
    "mother_name": "اسم الام",
    "gender": "الجنس",
    "birth_date": "تاريخ الولادة",
    "phone": "رقم الهاتف",
    "class": "الصف",
    "joined": "تاريخ انتسابه الى المدرسة",
}


def clean_text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", str(value)).strip()


def normalize_arabic(value):
    """Spelling-insensitive key used only for comparisons, never stored."""
    value = re.sub(r"[أإآ]", "ا", value or "")
    value = value.replace("ة", "ه").replace("ى", "ي").replace(" ", "")
    # "عبد الله" / "عبدالله" / "عبدلله" are the same name.
    value = value.replace("عبدال", "عبدل")
    return re.sub(r"^ال", "", value)


def _first_word(value):
    words = (value or "").split()
    return normalize_arabic(words[0]) if words else ""


def normalize_grade(value):
    value = clean_text(value)
    value = GRADE_ALIASES.get(value, value)
    return re.sub(r"[أإآ]", "ا", value)


def parse_date(value):
    """Return (date, error). Accepts Excel dates and d\\m\\yyyy text."""
    if value is None or clean_text(value) == "":
        return None, "missing"
    if isinstance(value, datetime.datetime):
        return value.date(), None
    if isinstance(value, datetime.date):
        return value, None
    text = clean_text(value).translate(ARABIC_DIGITS)
    text = text.replace("/", "\\").replace("-", "\\")
    # Stray letters or diacritics typed next to the digits (e.g. "2026س").
    text = re.sub(r"[^\d\\]", "", text)
    match = re.fullmatch(r"(\d{1,2})\\(\d{1,2})\\(\d{4,5})", text)
    if not match:
        return None, f"صيغة غير معروفة: {text}"
    day, month, year = match.groups()
    year = YEAR_FIXES.get(year, year)
    try:
        return datetime.date(int(year), int(month), int(day)), None
    except ValueError:
        return None, f"تاريخ غير صالح: {text}"


def normalize_phone(value):
    """Return (phone as 09XXXXXXXX, error)."""
    text = clean_text(value).translate(ARABIC_DIGITS)
    digits = re.sub(r"\D", "", text)
    if not digits:
        return None, "missing"
    if digits.startswith("00963"):
        digits = "0" + digits[5:]
    elif digits.startswith("963") and len(digits) == 12:
        digits = "0" + digits[3:]
    if re.fullmatch(r"9\d{8}", digits):
        digits = "0" + digits
    if re.fullmatch(r"09\d{8}", digits):
        return digits, None
    return None, f"رقم غير صالح: {text}"


def split_class(value):
    """'الأول A' -> ('الاول', 'A')."""
    match = re.fullmatch(r"(.*?)\s*([A-Za-z])", clean_text(value))
    if not match:
        return None, None
    return normalize_grade(match.group(1)), match.group(2).upper()


@dataclass
class Row:
    sheet: str
    row_number: int
    registry: str
    first_name: str
    last_name: str
    father_name: str
    mother_name: str
    gender_raw: str
    birth_raw: object
    phone_raw: object
    class_raw: str
    joined_raw: object
    gender: str = ""
    birth_date: datetime.date = None
    phone: str = ""
    grade: str = ""
    letter: str = ""
    joined: datetime.date = None
    section: Section = None
    errors: list = field(default_factory=list)
    student: Student = None
    status: str = ""

    @property
    def where(self):
        return f"{self.sheet} / صف {self.row_number}"

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()


def read_workbook(path):
    try:
        workbook = openpyxl.load_workbook(path, data_only=True, read_only=True)
    except Exception as exc:  # noqa: BLE001 - surfaced to the operator
        raise CommandError(f"تعذر فتح الملف: {exc}") from exc

    rows = []
    for sheet in workbook.worksheets:
        iterator = sheet.iter_rows(values_only=True)
        header = next(iterator, None)
        if header is None:
            continue
        index = {clean_text(name): i for i, name in enumerate(header) if clean_text(name)}
        missing = [h for h in HEADERS.values() if h not in index and h != HEADERS["joined"]]
        if missing:
            raise CommandError(
                f"الورقة {sheet.title} ينقصها الأعمدة: {'، '.join(missing)}"
            )

        def get(values, key):
            position = index.get(HEADERS[key])
            if position is None or position >= len(values):
                return None
            return values[position]

        for number, values in enumerate(iterator, start=2):
            values = list(values)
            if not any(clean_text(get(values, key)) for key in ("first_name", "last_name", "class")):
                continue
            rows.append(
                Row(
                    sheet=clean_text(sheet.title),
                    row_number=number,
                    registry=clean_text(get(values, "registry")).translate(ARABIC_DIGITS),
                    first_name=clean_text(get(values, "first_name")),
                    last_name=clean_text(get(values, "last_name")),
                    father_name=clean_text(get(values, "father_name")),
                    mother_name=clean_text(get(values, "mother_name")),
                    gender_raw=clean_text(get(values, "gender")),
                    birth_raw=get(values, "birth_date"),
                    phone_raw=get(values, "phone"),
                    class_raw=clean_text(get(values, "class")),
                    joined_raw=get(values, "joined"),
                )
            )
    workbook.close()
    return rows


def validate_rows(rows, sections_by_grade):
    for row in rows:
        if not row.first_name:
            row.errors.append("اسم الطالب ناقص")
        if not row.last_name:
            row.errors.append("الكنية ناقصة")
        if not row.father_name:
            row.errors.append("اسم الأب ناقص")

        row.gender = GENDERS.get(row.gender_raw, "")
        if not row.gender_raw:
            row.errors.append("الجنس ناقص")
        elif not row.gender:
            row.errors.append(f"قيمة جنس غير معروفة: {row.gender_raw}")

        row.birth_date, error = parse_date(row.birth_raw)
        if error == "missing":
            row.errors.append("تاريخ الولادة ناقص")
        elif error:
            row.errors.append(f"تاريخ الولادة: {error}")
        elif not MIN_BIRTH_YEAR <= row.birth_date.year <= MAX_BIRTH_YEAR:
            row.errors.append(f"تاريخ الولادة خارج المجال المتوقع: {row.birth_date}")

        row.phone, error = normalize_phone(row.phone_raw)
        if error == "missing":
            row.errors.append("رقم الهاتف ناقص")
        elif error:
            row.errors.append(f"رقم الهاتف: {error}")

        if row.joined_raw is not None and clean_text(row.joined_raw):
            row.joined, error = parse_date(row.joined_raw)
            if error:
                row.errors.append(f"تاريخ الانتساب: {error}")

        row.grade, row.letter = split_class(row.class_raw)
        if not row.class_raw:
            row.errors.append("الصف ناقص")
        elif not row.grade:
            row.errors.append(f"صيغة الصف غير معروفة: {row.class_raw}")
        else:
            matches = [
                section
                for section in sections_by_grade.get(row.grade, [])
                if section.name.split()[0].upper() == row.letter
            ]
            if len(matches) == 1:
                row.section = matches[0]
            elif not matches:
                row.errors.append(f"لا توجد شعبة فعالة مطابقة في النظام: {row.class_raw}")
            else:
                row.errors.append(f"أكثر من شعبة مطابقة في النظام: {row.class_raw}")

    _flag_duplicates(rows)
    _flag_phone_conflicts(rows)


def _flag_duplicates(rows):
    by_student = collections.defaultdict(list)
    by_registry = collections.defaultdict(list)
    for row in rows:
        if row.first_name and row.last_name and row.birth_date:
            key = (
                normalize_arabic(row.first_name),
                normalize_arabic(row.last_name),
                normalize_arabic(row.father_name),
                row.birth_date,
            )
            by_student[key].append(row)
        stage = STAGE_BY_GRADE.get(row.grade)
        if row.registry and stage:
            by_registry[(stage, row.registry)].append(row)

    for group in by_student.values():
        if len(group) > 1:
            for row in group:
                others = "؛ ".join(o.where for o in group if o is not row)
                row.errors.append(f"طالب مكرر في الملف: {others}")
    for (_, registry), group in by_registry.items():
        if len(group) > 1:
            for row in group:
                others = "؛ ".join(o.where for o in group if o is not row)
                row.errors.append(f"رقم السجل العام {registry} مكرر: {others}")


def _same_family(group):
    """Two of father / mother / surname agree across the group.

    Works on import rows and on Student instances alike. The mother's
    first name alone is accepted with the father, because the school writes
    the mother's surname inconsistently.
    """
    fathers = {normalize_arabic(r.father_name) for r in group}
    mothers = {normalize_arabic(r.mother_name) for r in group}
    mother_first_names = {_first_word(r.mother_name) for r in group}
    surnames = {normalize_arabic(r.last_name) for r in group}
    return (
        (len(fathers) == 1 and len(mothers) == 1)
        or (len(fathers) == 1 and len(surnames) == 1)
        or (len(mothers) == 1 and len(surnames) == 1)
        or (len(fathers) == 1 and len(mother_first_names) == 1 and "" not in mother_first_names)
    )


def _flag_phone_conflicts(rows):
    by_phone = collections.defaultdict(list)
    for row in rows:
        if row.phone:
            by_phone[row.phone].append(row)
    for phone, group in by_phone.items():
        if len(group) > 1 and not _same_family(group):
            for row in group:
                row.errors.append(f"الهاتف {phone} مشترك بين عائلات مختلفة")


def most_common_spelling(values):
    counts = collections.Counter(v for v in values if v)
    if not counts:
        return ""
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


class Command(BaseCommand):
    help = "استيراد طلاب ملف المدرسة 2026/2027 لمرة واحدة، مع حسابات أولياء الأمور برقم الهاتف."

    def add_arguments(self, parser):
        parser.add_argument("path", help="ملف إكسل المدرسة")
        parser.add_argument("--actor", required=True, help="اسم مستخدم المنفّذ (يسجَّل كمنشئ للحسابات)")
        parser.add_argument("--output", required=True, help="مسار ملف الإكسل الناتج (الحسابات والمرفوض)")
        parser.add_argument(
            "--academic-year-start",
            help="تاريخ بداية السنة الدراسية YYYY-MM-DD. الافتراضي: السنة الفعالة",
        )
        parser.add_argument(
            "--default-enrollment-date",
            help="تاريخ الانتساب للطلاب الذين لا يوجد لهم تاريخ بالملف YYYY-MM-DD",
        )
        parser.add_argument("--dry-run", action="store_true", help="تنفيذ كامل ثم تراجع، بدون كلمات سر")

    def handle(self, *args, **options):
        actor = User.objects.filter(username=options["actor"]).first()
        if actor is None:
            raise CommandError("المستخدم المنفّذ غير موجود.")

        academic_year = self._academic_year(options["academic_year_start"])
        default_date = None
        if options["default_enrollment_date"]:
            try:
                default_date = datetime.date.fromisoformat(options["default_enrollment_date"])
            except ValueError as exc:
                raise CommandError("صيغة --default-enrollment-date يجب أن تكون YYYY-MM-DD") from exc

        sections_by_grade = collections.defaultdict(list)
        for section in Section.objects.filter(
            academic_year=academic_year,
            is_active=True,
        ).select_related("grade_level"):
            sections_by_grade[normalize_grade(section.grade_level.name)].append(section)

        rows = read_workbook(options["path"])
        validate_rows(rows, sections_by_grade)
        for row in rows:
            if not row.errors and row.joined is None:
                if default_date is None:
                    row.errors.append("تاريخ الانتساب غير موجود بالملف ولم يُحدَّد تاريخ افتراضي")
                else:
                    row.joined = default_date

        dry_run = options["dry_run"]
        accounts = []
        if dry_run:
            with transaction.atomic():
                accounts = self._import(rows, academic_year, actor, dry_run=True)
                transaction.set_rollback(True)
        else:
            accounts = self._import(rows, academic_year, actor, dry_run=False)

        self._write_output(options["output"], rows, accounts, dry_run)
        self._print_summary(rows, accounts, dry_run, options["output"])

    def _academic_year(self, start):
        if start:
            try:
                start_date = datetime.date.fromisoformat(start)
            except ValueError as exc:
                raise CommandError("صيغة --academic-year-start يجب أن تكون YYYY-MM-DD") from exc
            year = AcademicYear.objects.filter(start_date=start_date).first()
        else:
            year = AcademicYear.objects.filter(status=AcademicYear.Status.ACTIVE).first()
        if year is None:
            raise CommandError("لم يتم العثور على السنة الدراسية.")
        if year.status == AcademicYear.Status.CLOSED:
            raise CommandError("السنة الدراسية مغلقة.")
        return year

    def _import(self, rows, academic_year, actor, *, dry_run):
        families = collections.defaultdict(list)
        for row in rows:
            if row.errors:
                row.status = "مرفوض"
            else:
                families[row.phone].append(row)

        accounts = []
        for phone, members in families.items():
            for row in members:
                if self._existing_student(row) is not None:
                    row.status = "موجود مسبقًا"
            pending = [r for r in members if not r.status]
            if not pending:
                continue
            account = self._import_family(phone, members, pending, academic_year, actor, dry_run=dry_run)
            if account is not None:
                accounts.append(account)
        return accounts

    def _existing_student(self, row):
        return Student.objects.filter(
            first_name=row.first_name,
            last_name=row.last_name,
            father_name=row.father_name,
            birth_date=row.birth_date,
            gender=row.gender,
        ).first()

    def _import_family(self, phone, members, pending, academic_year, actor, *, dry_run):
        father = most_common_spelling([r.father_name for r in members])
        surname = most_common_spelling([r.last_name for r in members])

        try:
            with transaction.atomic():
                guardian, password, guardian_status = self._guardian(
                    phone, father, surname, members, actor, dry_run=dry_run
                )
                for row in pending:
                    self._create_student(row, guardian, academic_year, actor)
                    row.status = "تم"
        except _RowError as exc:
            for row in pending:
                row.status = "مرفوض"
                row.errors.append(str(exc))
            return None

        return {
            "phone": phone,
            "guardian_name": f"{guardian.first_name} {guardian.last_name}".strip(),
            "username": guardian.username,
            "password": password,
            "guardian_status": guardian_status,
            "students": pending,
        }

    def _guardian(self, phone, father, surname, members, actor, *, dry_run):
        existing = User.objects.filter(username__iexact=phone).first()
        if existing is not None:
            if existing.role != User.Role.GUARDIAN:
                raise _RowError(f"اسم المستخدم {phone} مستخدم لحساب ليس ولي أمر")
            linked_students = list(
                Student.objects.filter(guardian_link__guardian=existing)
            )
            same_family = (
                normalize_arabic(existing.first_name) == normalize_arabic(father)
                or any(
                    _same_family([member, student])
                    for member in members
                    for student in linked_students
                )
            )
            if not same_family:
                raise _RowError(
                    f"يوجد حساب ولي أمر بالرقم {phone} باسم مختلف ({existing.get_full_name()})"
                )
            return existing, "", "حساب موجود مسبقًا"

        guardian = User(
            username=phone,
            phone_number=phone,
            role=User.Role.GUARDIAN,
            first_name=father,
            last_name=surname,
            created_by=actor,
        )
        if dry_run:
            # Hashing is slow and the transaction is rolled back anyway.
            guardian.set_unusable_password()
            password = ""
        else:
            password = assign_temporary_password(guardian)
        guardian.save()
        return guardian, password, "حساب جديد"

    def _create_student(self, row, guardian, academic_year, actor):
        student = Student.objects.create(
            first_name=row.first_name,
            last_name=row.last_name,
            father_name=row.father_name,
            mother_name=row.mother_name,
            birth_date=row.birth_date,
            gender=row.gender,
        )
        ensure_student_health_profile(student)
        GuardianStudent.objects.create(
            guardian=guardian,
            student=student,
            relationship=GUARDIAN_RELATIONSHIP,
        )
        serializer = EnrollmentSerializer(
            data={
                "student": student.pk,
                "academic_year": academic_year.pk,
                "section": row.section.pk,
                "enrollment_date": row.joined.isoformat(),
            }
        )
        if not serializer.is_valid():
            raise _RowError(f"{row.where}: تعذر التسجيل: {serializer.errors}")
        enrollment = serializer.save()
        ensure_financial_account_for_enrollment(enrollment=enrollment, actor=actor)
        row.student = student
        return enrollment

    def _write_output(self, path, rows, accounts, dry_run):
        workbook = openpyxl.Workbook()
        head_fill = PatternFill("solid", fgColor="2F5597")
        head_font = Font(name="Arial", bold=True, color="FFFFFF")

        def sheet(ws, title, headers, widths):
            ws.title = title
            ws.sheet_view.rightToLeft = True
            ws.append(headers)
            for i, width in enumerate(widths, start=1):
                cell = ws.cell(1, i)
                cell.fill = head_fill
                cell.font = head_font
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                ws.column_dimensions[get_column_letter(i)].width = width
            ws.freeze_panes = "A2"

        accounts_ws = workbook.active
        sheet(
            accounts_ws,
            "الحسابات",
            ["اسم الطالب", "الصف والشعبة", "اسم ولي الأمر", "اسم المستخدم", "كلمة السر", "حالة الحساب"],
            [28, 18, 26, 16, 14, 18],
        )
        for account in sorted(accounts, key=lambda a: a["guardian_name"]):
            for row in account["students"]:
                accounts_ws.append(
                    [
                        row.full_name,
                        f"{row.section.grade_level.name} - {row.section.name}",
                        account["guardian_name"],
                        account["username"],
                        account["password"] or ("(تجربة)" if dry_run else "كلمة السر السابقة"),
                        account["guardian_status"],
                    ]
                )

        rejected_ws = workbook.create_sheet()
        sheet(
            rejected_ws,
            "لم يُدخل",
            ["الورقة", "رقم الصف", "اسم الطالب", "الصف", "الحالة", "السبب"],
            [16, 10, 28, 16, 16, 70],
        )
        for row in rows:
            if row.status in ("مرفوض", "موجود مسبقًا"):
                rejected_ws.append(
                    [
                        row.sheet,
                        row.row_number,
                        row.full_name,
                        row.class_raw,
                        row.status,
                        "؛ ".join(row.errors),
                    ]
                )
        workbook.save(path)

    def _print_summary(self, rows, accounts, dry_run, output):
        statuses = collections.Counter(row.status for row in rows)
        reasons = collections.Counter()
        for row in rows:
            for error in row.errors:
                reasons[_reason_category(error)] += 1
        new_accounts = sum(1 for a in accounts if a["guardian_status"] == "حساب جديد")

        write = self.stdout.write
        write("تجربة فقط (تم التراجع عن كل شيء)" if dry_run else "تنفيذ فعلي")
        write(f"عدد الصفوف بالملف: {len(rows)}")
        write(f"طلاب تم إدخالهم: {statuses.get('تم', 0)}")
        write(f"موجودون مسبقًا: {statuses.get('موجود مسبقًا', 0)}")
        write(f"مرفوضون: {statuses.get('مرفوض', 0)}")
        write(f"حسابات أولياء أمور جديدة: {new_accounts}")
        write(f"حسابات موجودة أعيد استخدامها: {len(accounts) - new_accounts}")
        write("أسباب الرفض:")
        for reason, count in reasons.most_common():
            write(f"  {count}  {reason}")
        write(f"الملف الناتج: {output}")


def _reason_category(error):
    if "مشترك بين عائلات" in error:
        return "هاتف مشترك بين عائلات مختلفة"
    if error.startswith("رقم السجل العام"):
        return "رقم سجل عام مكرر"
    return error.split(":")[0]


class _RowError(Exception):
    pass
