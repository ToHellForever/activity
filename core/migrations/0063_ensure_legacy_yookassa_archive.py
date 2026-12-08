from django.db import migrations


def ensure_archive_table(apps, schema_editor):
    Archive = apps.get_model("core", "LegacyYooKassaPaymentData")
    tables = schema_editor.connection.introspection.table_names()
    if Archive._meta.db_table not in tables:
        schema_editor.create_model(Archive)


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0062_order_reservation_reminders"),
    ]

    operations = [
        migrations.RunPython(
            ensure_archive_table,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
