from django.db.models import Q
from django.utils import timezone
from django_filters import rest_framework as filters

from .models import TeacherAssignment


class TeacherAssignmentFilter(filters.FilterSet):
    academic_year = filters.UUIDFilter(
        field_name="grade_subject__academic_year",
    )

    grade_level = filters.UUIDFilter(
        field_name="grade_subject__grade_level",
    )

    subject = filters.UUIDFilter(
        field_name="grade_subject__subject",
    )

    status = filters.ChoiceFilter(
        choices=(
            ("active", "فعال"),
            ("upcoming", "لم يبدأ"),
            ("ended", "منتهٍ"),
        ),
        method="filter_status",
    )

    def filter_status(self, queryset, name, value):
        today = timezone.localdate()
        if value == "upcoming":
            return queryset.filter(start_date__gt=today)
        if value == "ended":
            return queryset.filter(end_date__lt=today)
        return queryset.filter(start_date__lte=today).filter(
            Q(end_date__isnull=True) | Q(end_date__gte=today)
        )

    class Meta:
        model = TeacherAssignment

        fields = (
            "teacher",
            "academic_year",
            "grade_level",
            "section",
            "subject",
            "status",
        )
