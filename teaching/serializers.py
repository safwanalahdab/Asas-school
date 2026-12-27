from rest_framework import serializers

from accounts.models import User
from .models import TeacherAssignment
from .rules import (
    OVERLAP_MESSAGE,
    assignment_errors,
    availability_errors,
    lock_grade_subjects,
    overlapping_assignments,
)


class TeacherAssignmentSerializer(serializers.ModelSerializer):
    teacher_display = serializers.SerializerMethodField()

    academic_year_display = serializers.CharField(
        source="grade_subject.academic_year.name",
        read_only=True,
    )

    grade_level_display = serializers.CharField(
        source="grade_subject.grade_level.name",
        read_only=True,
    )

    subject_display = serializers.CharField(
        source="grade_subject.subject.name",
        read_only=True,
    )

    section_display = serializers.CharField(
        source="section.name",
        read_only=True,
    )

    class Meta:
        model = TeacherAssignment

        fields = (
            "id",

            "teacher",
            "teacher_display",

            "grade_subject",
            "academic_year_display",
            "grade_level_display",
            "subject_display",

            "section",
            "section_display",

            "start_date",
            "end_date",

            "created_at",
            "updated_at",
        )

        read_only_fields = (
            "id",
            "created_at",
            "updated_at",
        )

    def get_teacher_display(self, obj):
        return obj.teacher.get_full_name() or obj.teacher.username

    def validate(self, attrs):
        instance = self.instance

        teacher = attrs.get(
            "teacher",
            getattr(instance, "teacher", None),
        )

        grade_subject = attrs.get(
            "grade_subject",
            getattr(instance, "grade_subject", None),
        )

        section = attrs.get(
            "section",
            getattr(instance, "section", None),
        )

        start_date = attrs.get(
            "start_date",
            getattr(instance, "start_date", None),
        )

        end_date = attrs.get(
            "end_date",
            getattr(instance, "end_date", None),
        )

        errors = {}

        # Old assignments stay editable, so only newly chosen values must be
        # active; ending an assignment of a deactivated teacher still works.
        changed = {
            field
            for field in ("teacher", "grade_subject", "section")
            if field in attrs
            and attrs[field].pk != getattr(instance, f"{field}_id", None)
        }

        if instance and changed and instance.homeworks.exists():
            raise serializers.ValidationError({
                "code": "TEACHER_ASSIGNMENT_HAS_HOMEWORK",
                "detail": (
                    "لا يمكن تغيير المعلم أو المادة أو الشعبة لوجود واجبات "
                    "مرتبطة بالتكليف. أنهِ التكليف وأنشئ تكليفًا جديدًا."
                ),
                **{field: "لا يمكن تغيير هذا الحقل." for field in changed},
            })

        if teacher and teacher.role != User.Role.TEACHER:
            errors["teacher"] = (
                "يجب أن يكون المستخدم المختار معلّمًا."
            )
        elif "teacher" in changed and not teacher.is_active:
            errors["teacher"] = "حساب المعلم المحدد غير فعال."

        if grade_subject and section:
            errors.update(assignment_errors(
                grade_subject=grade_subject,
                section=section,
                start_date=start_date,
                end_date=end_date,
            ))

            unavailable = availability_errors(
                grade_subject=grade_subject,
                section=section,
            )
            for field in changed & unavailable.keys():
                errors.setdefault(field, []).extend(unavailable[field])

            if start_date:
                # The view holds the transaction until the row is saved.
                lock_grade_subjects([grade_subject.pk])
                overlapping = overlapping_assignments(
                    start_date=start_date,
                    end_date=end_date,
                ).filter(
                    grade_subject=grade_subject,
                    section=section,
                )

                if instance:
                    overlapping = overlapping.exclude(
                        pk=instance.pk,
                    )

                if overlapping.exists():
                    errors["start_date"] = OVERLAP_MESSAGE

        if errors:
            raise serializers.ValidationError(errors)

        return attrs


class TeacherAssignmentBulkItemSerializer(serializers.Serializer):
    # Plain UUIDs: a PrimaryKeyRelatedField here would run a query per value.
    grade_subject = serializers.UUIDField()
    sections = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
    )


class TeacherAssignmentBulkSerializer(serializers.Serializer):
    MAX_ASSIGNMENTS = 50

    teacher = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
    )
    start_date = serializers.DateField()
    end_date = serializers.DateField(
        required=False,
        allow_null=True,
        default=None,
    )
    items = TeacherAssignmentBulkItemSerializer(
        many=True,
        allow_empty=False,
    )

    def validate_teacher(self, teacher):
        if teacher.role != User.Role.TEACHER:
            raise serializers.ValidationError(
                "يجب أن يكون المستخدم المختار معلّمًا."
            )
        if not teacher.is_active:
            raise serializers.ValidationError("حساب المعلم المحدد غير فعال.")
        return teacher

    def validate_items(self, items):
        pairs = [
            (item["grade_subject"], section)
            for item in items
            for section in item["sections"]
        ]
        if len(pairs) > self.MAX_ASSIGNMENTS:
            raise serializers.ValidationError(
                f"لا يمكن إنشاء أكثر من {self.MAX_ASSIGNMENTS} تكليفًا في الطلب الواحد."
            )
        if len(set(pairs)) != len(pairs):
            raise serializers.ValidationError(
                "لا يمكن تكرار نفس المادة والشعبة في الطلب."
            )
        return items
