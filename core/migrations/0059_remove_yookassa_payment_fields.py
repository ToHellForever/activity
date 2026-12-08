from django.db import migrations, models


def archive_legacy_payment_data(apps, schema_editor):
    Order = apps.get_model("core", "Order")
    Archive = apps.get_model("core", "LegacyYooKassaPaymentData")
    database = schema_editor.connection.alias

    for order in Order.objects.using(database).iterator():
        if order.yookassa_payment_id or order.yookassa_payment_data is not None:
            Archive.objects.using(database).update_or_create(
                order_id=order.pk,
                defaults={
                    "payment_id": order.yookassa_payment_id,
                    "payment_data": order.yookassa_payment_data,
                },
            )


def restore_legacy_payment_data(apps, schema_editor):
    Order = apps.get_model("core", "Order")
    Archive = apps.get_model("core", "LegacyYooKassaPaymentData")
    database = schema_editor.connection.alias

    for payment in Archive.objects.using(database).iterator():
        Order.objects.using(database).filter(pk=payment.order_id).update(
            yookassa_payment_id=payment.payment_id,
            yookassa_payment_data=payment.payment_data,
        )


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0058_robokassa_payment"),
    ]

    operations = [
        migrations.CreateModel(
            name="LegacyYooKassaPaymentData",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("order_id", models.PositiveBigIntegerField(unique=True)),
                ("payment_id", models.CharField(blank=True, max_length=255, null=True)),
                ("payment_data", models.JSONField(blank=True, null=True)),
                ("archived_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "verbose_name": "Архивные данные платежа YooKassa",
                "verbose_name_plural": "Архивные данные платежей YooKassa",
            },
        ),
        migrations.RunPython(
            archive_legacy_payment_data,
            reverse_code=restore_legacy_payment_data,
        ),
        migrations.RemoveField(
            model_name="order",
            name="yookassa_payment_id",
        ),
        migrations.RemoveField(
            model_name="order",
            name="yookassa_payment_data",
        ),
    ]
