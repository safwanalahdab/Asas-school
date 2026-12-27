from django.db import migrations


LOOKUP_MODELS = (
    ("academicyear", "Can view academic year"),
    ("gradelevel", "Can view grade level"),
    ("gradesubject", "Can view grade subject"),
    ("section", "Can view section"),
    ("subject", "Can view subject"),
    ("term", "Can view term"),
)


def grant_existing_teachers_lookup_permissions(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    Permission = apps.get_model("auth", "Permission")
    User = apps.get_model("accounts", "User")
    database_alias = schema_editor.connection.alias

    permissions = []
    for model, name in LOOKUP_MODELS:
        content_type, _ = ContentType.objects.using(database_alias).get_or_create(
            app_label="academics",
            model=model,
        )
        permission, _ = Permission.objects.using(database_alias).get_or_create(
            content_type=content_type,
            codename=f"view_{model}",
            defaults={"name": name},
        )
        permissions.append(permission)

    for teacher in User.objects.using(database_alias).filter(
        role="teacher",
    ).iterator():
        teacher.user_permissions.add(*permissions)


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("accounts", "0011_user_unique_user_username_case_insensitive"),
        ("academics", "0005_backfill_supervisor_scopes"),
    ]

    operations = [
        migrations.RunPython(
            grant_existing_teachers_lookup_permissions,
            migrations.RunPython.noop,
        ),
    ]
