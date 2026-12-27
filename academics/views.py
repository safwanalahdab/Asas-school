from django.db.models.deletion import ProtectedError
from django.db import transaction
from django.db.models import Count, Q
from rest_framework import viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from config.api_responses import ArabicApiResponseMixin
from audit_logs.models import AuditLog
from audit_logs.services import get_actor_display, record_audit_event

from accounts.permissions import ActionBusinessPermission, PasswordChangeGate
from behavior.permissions import IsWebClientToken

from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import OrderingFilter, SearchFilter

from .models import (
    AcademicYear,
    Term,
    GradeLevel,
    Section,
    Subject,
    GradeSubject,
)

from .serializers import (
    AcademicYearSerializer,
    TermSerializer,
    GradeLevelSerializer,
    SectionSerializer,
    SubjectSerializer,
    GradeSubjectSerializer,
)

ACADEMIC_HTTP_METHODS = (
    "get",
    "post",
    "patch",
    "delete",
    "head",
    "options",
)
from .supervisor_academic_scope import (
    can_access_grade_level,
    can_change_grade_level_stage,
    can_manage_global_academic_resources,
    filter_queryset_by_stage,
    is_stage_allowed,
)
from .teacher_student_scope import (
    filter_assigned_academic_years,
    filter_assigned_grade_levels,
    filter_assigned_grade_subjects,
    filter_assigned_sections,
    filter_assigned_subjects,
    filter_assigned_terms,
)

ACADEMIC_PERMISSION_CLASSES = [
    IsAuthenticated,
    PasswordChangeGate,
    IsWebClientToken,
    ActionBusinessPermission,
]


def academic_action_permissions(model_name):
    return {
        "list": f"academics.view_{model_name}",
        "retrieve": f"academics.view_{model_name}",
        "create": f"academics.add_{model_name}",
        "partial_update": f"academics.change_{model_name}",
        "destroy": f"academics.delete_{model_name}",
    }


class _AtomicCrudMixin:
    @transaction.atomic
    def perform_create(self, serializer):
        serializer.save()

    @transaction.atomic
    def perform_update(self, serializer):
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        instance.delete()


class _TeacherAssignedResourceMixin:
    """Teachers see only what their assignments cover, whatever they are granted."""

    teacher_scope_filter = None

    def get_queryset(self):
        return self.teacher_scope_filter(super().get_queryset(), self.request.user)


class _SupervisorGlobalAcademicWriteMixin:
    supervisor_scope_denied_message = {
        "code": "SUPERVISOR_ACADEMIC_SCOPE_DENIED",
        "detail": "لا يسمح نطاق الموجّه المحدد بالمراحل بتعديل هذا المورد الأكاديمي العام.",
    }

    def _check_supervisor_global_write(self):
        if not can_manage_global_academic_resources(self.request.user):
            raise PermissionDenied(self.supervisor_scope_denied_message)

    def create(self, request, *args, **kwargs):
        self._check_supervisor_global_write()
        return super().create(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._check_supervisor_global_write()
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._check_supervisor_global_write()
        return super().destroy(request, *args, **kwargs)


class _SupervisorStageResourceMixin:
    supervisor_stage_lookup = "stage"
    supervisor_scope_denied_message = {
        "code": "SUPERVISOR_ACADEMIC_SCOPE_DENIED",
        "detail": "السجل الأكاديمي المحدد خارج نطاق مراحل الموجّه.",
    }

    def get_queryset(self):
        return filter_queryset_by_stage(
            super().get_queryset(),
            self.request.user,
            stage_lookup=self.supervisor_stage_lookup,
        )

    def _check_supervisor_write_target(self, serializer):
        raise NotImplementedError

    def perform_create(self, serializer):
        self._check_supervisor_write_target(serializer)
        return super().perform_create(serializer)

    def perform_update(self, serializer):
        self._check_supervisor_write_target(serializer)
        return super().perform_update(serializer)

    def _deny_out_of_scope(self):
        raise PermissionDenied(self.supervisor_scope_denied_message)


class _SupervisorGradeLevelScopeMixin(_SupervisorStageResourceMixin):
    def _check_supervisor_write_target(self, serializer):
        stage = serializer.validated_data.get(
            "stage", getattr(serializer.instance, "stage", None)
        )
        if serializer.instance is None:
            if not is_stage_allowed(self.request.user, stage):
                self._deny_out_of_scope()
            return
        if not can_change_grade_level_stage(
            self.request.user, serializer.instance, stage
        ):
            self._deny_out_of_scope()


class _SupervisorGradeLevelRelationScopeMixin(_SupervisorStageResourceMixin):
    supervisor_stage_lookup = "grade_level__stage"

    def _check_supervisor_write_target(self, serializer):
        grade_level = serializer.validated_data.get(
            "grade_level", getattr(serializer.instance, "grade_level", None)
        )
        if grade_level is None or not can_access_grade_level(
            self.request.user, grade_level
        ):
            self._deny_out_of_scope()


class AcademicYearViewSet(
    ArabicApiResponseMixin,
    _TeacherAssignedResourceMixin,
    _SupervisorGlobalAcademicWriteMixin,
    _AtomicCrudMixin,
    viewsets.ModelViewSet,
):
    response_messages = {
        "list": ("ACADEMIC_YEARS_RETRIEVED", "تم جلب قائمة السنوات الدراسية بنجاح."),
        "retrieve": ("ACADEMIC_YEAR_RETRIEVED", "تم جلب السنة الدراسية بنجاح."),
        "create": ("ACADEMIC_YEAR_CREATED", "تمت إضافة السنة الدراسية بنجاح."),
        "partial_update": ("ACADEMIC_YEAR_UPDATED", "تم تحديث السنة الدراسية بنجاح."),
        "destroy": ("ACADEMIC_YEAR_DELETED", "تم حذف السنة الدراسية بنجاح."),
    }
    queryset = AcademicYear.objects.all()
    serializer_class = AcademicYearSerializer
    teacher_scope_filter = staticmethod(filter_assigned_academic_years)
    permission_classes = ACADEMIC_PERMISSION_CLASSES
    action_permissions = academic_action_permissions("academicyear")
    http_method_names = ACADEMIC_HTTP_METHODS

    filter_backends = [
        DjangoFilterBackend,
        OrderingFilter,
    ]

    filterset_fields = [
        "status",
    ]

    ordering_fields = [
        "start_date",
        "end_date",
        "created_at",
    ]

    ordering = [
        "-start_date",
    ]

    @transaction.atomic
    def perform_update(self, serializer):
        old_status = serializer.instance.status
        academic_year = serializer.save()
        new_status = academic_year.status
        action = None
        if old_status != new_status == AcademicYear.Status.ACTIVE:
            action = AuditLog.Action.ACTIVATE
        elif old_status != new_status == AcademicYear.Status.CLOSED:
            action = AuditLog.Action.CLOSE
        if action:
            actor_name = get_actor_display(self.request.user)
            record_audit_event(
                actor=self.request.user, module=AuditLog.Module.ACADEMICS,
                action=action,
                message=f"{actor_name} {'فعّل' if action == AuditLog.Action.ACTIVATE else 'أغلق'} السنة الدراسية {academic_year}.",
                target=academic_year,
                metadata={"old_status": old_status, "new_status": new_status},
            )

    def destroy(self, request, *args, **kwargs):
        academic_year = self.get_object()

        try:
            return super().destroy(request, *args, **kwargs)

        except ProtectedError:
            raise ValidationError(
                {
                    "code": "ACADEMIC_YEAR_DELETE_BLOCKED",
                    "detail": (
                        "لا يمكن حذف السنة الدراسية لوجود فصول أو شعب أو تسجيلات أو بيانات أكاديمية مرتبطة بها."
                    )
                }
            )


class TermViewSet(
    ArabicApiResponseMixin,
    _TeacherAssignedResourceMixin,
    _SupervisorGlobalAcademicWriteMixin,
    _AtomicCrudMixin,
    viewsets.ModelViewSet,
):
    response_messages = {
        "list": ("TERMS_RETRIEVED", "تم جلب قائمة الفصول الدراسية بنجاح."),
        "retrieve": ("TERM_RETRIEVED", "تم جلب الفصل الدراسي بنجاح."),
        "create": ("TERM_CREATED", "تمت إضافة الفصل الدراسي بنجاح."),
        "partial_update": ("TERM_UPDATED", "تم تحديث الفصل الدراسي بنجاح."),
        "destroy": ("TERM_DELETED", "تم حذف الفصل الدراسي بنجاح."),
    }
    queryset = Term.objects.select_related(
        "academic_year",
    ).all()

    serializer_class = TermSerializer
    teacher_scope_filter = staticmethod(filter_assigned_terms)
    permission_classes = ACADEMIC_PERMISSION_CLASSES
    action_permissions = academic_action_permissions("term")
    http_method_names = ACADEMIC_HTTP_METHODS

    filter_backends = [
        DjangoFilterBackend,
        OrderingFilter,
    ]

    filterset_fields = [
        "academic_year",
        "number",
        "status",
    ]

    ordering_fields = [
        "number",
        "start_date",
        "end_date",
        "created_at",
    ]

    ordering = [
        "number",
    ]

    def destroy(self, request, *args, **kwargs):
        term = self.get_object()

        try:
            return super().destroy(
                request,
                *args,
                **kwargs,
            )

        except ProtectedError:
            raise ValidationError(
                {
                    "code": "TERM_DELETE_BLOCKED",
                    "detail": (
                        "لا يمكن حذف الفصل الدراسي لأنه " "مرتبط ببيانات أكاديمية."
                    )
                }
            )


class GradeLevelViewSet(
    ArabicApiResponseMixin,
    _TeacherAssignedResourceMixin,
    _SupervisorGradeLevelScopeMixin,
    _AtomicCrudMixin,
    viewsets.ModelViewSet,
):
    response_messages = {
        "list": ("GRADE_LEVELS_RETRIEVED", "تم جلب قائمة الصفوف الدراسية بنجاح."),
        "retrieve": ("GRADE_LEVEL_RETRIEVED", "تم جلب الصف الدراسي بنجاح."),
        "create": ("GRADE_LEVEL_CREATED", "تمت إضافة الصف الدراسي بنجاح."),
        "partial_update": ("GRADE_LEVEL_UPDATED", "تم تحديث الصف الدراسي بنجاح."),
        "destroy": ("GRADE_LEVEL_DELETED", "تم حذف الصف الدراسي بنجاح."),
    }
    queryset = GradeLevel.objects.annotate(
        students_count=Count(
            "sections__student_enrollments__student",
            filter=Q(
                sections__academic_year__status=AcademicYear.Status.ACTIVE,
                sections__student_enrollments__academic_year__status=(
                    AcademicYear.Status.ACTIVE
                ),
                sections__student_enrollments__student__is_active=True,
            ),
            distinct=True,
        )
    )

    serializer_class = GradeLevelSerializer
    teacher_scope_filter = staticmethod(filter_assigned_grade_levels)
    permission_classes = ACADEMIC_PERMISSION_CLASSES
    action_permissions = academic_action_permissions("gradelevel")
    http_method_names = ACADEMIC_HTTP_METHODS

    filter_backends = [
        DjangoFilterBackend,
        SearchFilter,
        OrderingFilter,
    ]

    filterset_fields = [
        "stage",
        "is_active",
    ]

    search_fields = [
        "name",
    ]

    ordering_fields = [
        "name",
        "stage",
        "created_at",
    ]

    ordering = [
        "stage",
        "name",
    ]

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(
                request,
                *args,
                **kwargs,
            )

        except ProtectedError:
            raise ValidationError(
                {"code": "GRADE_LEVEL_DELETE_BLOCKED", "detail": "لا يمكن حذف الصف لوجود شعب أو خطط أو بيانات دراسية مرتبطة به."}
            )


class SectionViewSet(
    ArabicApiResponseMixin,
    _TeacherAssignedResourceMixin,
    _SupervisorGradeLevelRelationScopeMixin,
    _AtomicCrudMixin,
    viewsets.ModelViewSet,
):
    response_messages = {
        "list": ("SECTIONS_RETRIEVED", "تم جلب قائمة الشعب بنجاح."),
        "retrieve": ("SECTION_RETRIEVED", "تم جلب الشعبة بنجاح."),
        "create": ("SECTION_CREATED", "تمت إضافة الشعبة بنجاح."),
        "partial_update": ("SECTION_UPDATED", "تم تحديث الشعبة بنجاح."),
        "destroy": ("SECTION_DELETED", "تم حذف الشعبة بنجاح."),
    }
    queryset = Section.objects.select_related(
        "academic_year",
        "grade_level",
    ).annotate(
        students_count=Count(
            "student_enrollments__student",
            filter=Q(
                academic_year__status=AcademicYear.Status.ACTIVE,
                student_enrollments__academic_year__status=AcademicYear.Status.ACTIVE,
                student_enrollments__student__is_active=True,
            ),
            distinct=True,
        )
    )

    serializer_class = SectionSerializer
    teacher_scope_filter = staticmethod(filter_assigned_sections)
    permission_classes = ACADEMIC_PERMISSION_CLASSES
    action_permissions = academic_action_permissions("section")
    http_method_names = ACADEMIC_HTTP_METHODS

    filter_backends = [
        DjangoFilterBackend,
        SearchFilter,
        OrderingFilter,
    ]

    filterset_fields = [
        "academic_year",
        "grade_level",
        "is_active",
    ]

    search_fields = [
        "name",
        "grade_level__name",
    ]

    ordering_fields = [
        "name",
        "created_at",
    ]

    ordering = [
        "name",
    ]

    def destroy(self, request, *args, **kwargs):
        section = self.get_object()

        try:
            return super().destroy(
                request,
                *args,
                **kwargs,
            )

        except ProtectedError:
            raise ValidationError(
                {"code": "SECTION_DELETE_BLOCKED", "detail": "لا يمكن حذف الشعبة لأنها تحتوي على طلاب أو تكليفات تعليمية مرتبطة بها."}
            )


class SubjectViewSet(
    ArabicApiResponseMixin,
    _TeacherAssignedResourceMixin,
    _SupervisorGlobalAcademicWriteMixin,
    _AtomicCrudMixin,
    viewsets.ModelViewSet,
):
    response_messages = {
        "list": ("SUBJECTS_RETRIEVED", "تم جلب قائمة المواد بنجاح."),
        "retrieve": ("SUBJECT_RETRIEVED", "تم جلب المادة بنجاح."),
        "create": ("SUBJECT_CREATED", "تمت إضافة المادة بنجاح."),
        "partial_update": ("SUBJECT_UPDATED", "تم تحديث المادة بنجاح."),
        "destroy": ("SUBJECT_DELETED", "تم حذف المادة بنجاح."),
    }
    queryset = Subject.objects.all()
    serializer_class = SubjectSerializer
    teacher_scope_filter = staticmethod(filter_assigned_subjects)
    permission_classes = ACADEMIC_PERMISSION_CLASSES
    action_permissions = academic_action_permissions("subject")
    http_method_names = ACADEMIC_HTTP_METHODS

    filter_backends = [
        DjangoFilterBackend,
        SearchFilter,
        OrderingFilter,
    ]

    filterset_fields = [
        "is_active",
    ]

    search_fields = [
        "name",
    ]

    ordering_fields = [
        "name",
        "created_at",
    ]

    ordering = [
        "name",
    ]

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(
                request,
                *args,
                **kwargs,
            )

        except ProtectedError:
            raise ValidationError(
                {
                    "code": "SUBJECT_DELETE_BLOCKED",
                    "detail": (
                        "لا يمكن حذف المادة لأنها "
                        "مرتبطة بخطة دراسية أو بيانات أكاديمية."
                    )
                }
            )


class GradeSubjectViewSet(
    ArabicApiResponseMixin,
    _TeacherAssignedResourceMixin,
    _SupervisorGradeLevelRelationScopeMixin,
    _AtomicCrudMixin,
    viewsets.ModelViewSet,
):
    response_messages = {
        "list": ("GRADE_SUBJECTS_RETRIEVED", "تم جلب الخطة الدراسية بنجاح."),
        "retrieve": ("GRADE_SUBJECT_RETRIEVED", "تم جلب مادة الخطة الدراسية بنجاح."),
        "create": ("GRADE_SUBJECT_CREATED", "تمت إضافة المادة إلى الخطة الدراسية بنجاح."),
        "partial_update": ("GRADE_SUBJECT_UPDATED", "تم تحديث مادة الخطة الدراسية بنجاح."),
        "destroy": ("GRADE_SUBJECT_DELETED", "تم حذف المادة من الخطة الدراسية بنجاح."),
    }
    queryset = GradeSubject.objects.select_related(
        "academic_year",
        "grade_level",
        "subject",
    ).all()

    serializer_class = GradeSubjectSerializer
    teacher_scope_filter = staticmethod(filter_assigned_grade_subjects)
    permission_classes = ACADEMIC_PERMISSION_CLASSES
    action_permissions = academic_action_permissions("gradesubject")
    http_method_names = ACADEMIC_HTTP_METHODS

    filter_backends = [
        DjangoFilterBackend,
        SearchFilter,
        OrderingFilter,
    ]

    filterset_fields = [
        "academic_year",
        "grade_level",
        "subject",
        "is_active",
    ]

    search_fields = [
        "subject__name",
        "grade_level__name",
    ]

    ordering_fields = [
        "created_at",
    ]

    ordering = [
        "-created_at",
    ]

    def destroy(self, request, *args, **kwargs):
        grade_subject = self.get_object()

        try:
            return super().destroy(
                request,
                *args,
                **kwargs,
            )

        except ProtectedError:
            raise ValidationError(
                {
                    "code": "GRADE_SUBJECT_DELETE_BLOCKED",
                    "detail": (
                        "لا يمكن حذف المادة من الخطة " "لأنها مرتبطة ببيانات أكاديمية."
                    )
                }
            )
