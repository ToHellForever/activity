
from celery import shared_task
from core.models import Ticket, Order, Event, RobokassaPayment
import logging
from django.apps import apps
from django.core.exceptions import FieldDoesNotExist
import os
import time
import hashlib
from django.utils import timezone
from django.conf import settings
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.db import transaction
from django.core.management import call_command
from core.utils import get_from_email

logger = logging.getLogger(__name__)

@shared_task
def cleanup_stale_unverified_accounts():
    """
    Удаляет незавершённые регистрации, просроченные более чем на час.

    Аккаунт считается незавершённым, если is_verified=False и с последней
    РЕАЛЬНОЙ отправки письма с кодом прошло больше UNVERIFIED_ACCOUNT_TTL_MINUTES
    (60 минут). Отправка засчитывается только при успешной доставке на SMTP,
    поэтому спам кнопкой «отправить код снова» не продлевает резервацию
    чужого email (плюс жёсткий лимит VERIFICATION_MAX_SENDS = 3 отправки).

    Задача освобождает email для настоящего владельца: после удаления он
    может зарегистрироваться заново, не видя «email уже занят».
    """
    from core.models import CustomUser

    User = CustomUser
    cutoff = timezone.now() - timezone.timedelta(
        minutes=CustomUser.UNVERIFIED_ACCOUNT_TTL_MINUTES
    )
    stale = CustomUser.objects.filter(
        is_verified=False,
        last_verification_sent_at__lt=cutoff,
    )
    # Никогда не трогаем сотрудников/админов — у них свои механизмы доступа
    stale = stale.exclude(is_staff=True).exclude(is_superuser=True)
    count = stale.count()
    if count:
        logger.info(
            "Удаление просроченных незавершённых регистраций: %d аккаунт(ов)",
            count,
        )
        stale.delete()
    return f"Удалено незавершённых регистраций: {count}"

@shared_task
def check_race_conditions_task():
    """
    Периодическая задача для проверки согласованности данных и обнаружения гонок.
    Запускается через Celery Beat.
    """
    logger.info("Starting scheduled race condition check...")

    try:
        # Вызываем команду Django для проверки
        call_command("check_race_conditions")
        logger.info("Scheduled race condition check completed successfully")
        return "Success: No race condition issues detected"
    except Exception as e:
        logger.error("Error during scheduled race condition check: %s", e, exc_info=True)
        return f"Error: {str(e)}"

@shared_task
def monitor_ticket_consistency():
    """
    Расширенный мониторинг согласованности данных о билетах.
    """
    logger.info("Starting ticket consistency monitoring...")

    issues = []

    try:
        # Проверяем все билеты
        for ticket in Ticket.objects.all():
            # Прямой расчет проданных билетов (исключая отменённые и возвраты)
            db_sold = sum(order.quantity for order in ticket.orders.exclude(payment_status__in=["refunded", "canceled"]))
            calc_available = ticket.available_quantity - db_sold

            # Расчет через метод модели
            model_available = ticket.get_available_count()

            if calc_available != model_available:
                issues.append(
                    {
                        "ticket_id": ticket.id,
                        "name": ticket.name,
                        "direct_calc": calc_available,
                        "model_calc": model_available,
                        "type": "calculation_mismatch",
                    }
                )

            # Проверяем на отрицательное количество
            if model_available < 0:
                issues.append(
                    {
                        "ticket_id": ticket.id,
                        "name": ticket.name,
                        "available": model_available,
                        "type": "negative_quantity",
                    }
                )

        if issues:
            error_msg = f"Found {len(issues)} consistency issues: {issues}"
            logger.error(error_msg)
            return error_msg
        else:
            logger.info("Ticket consistency monitoring: All tickets are consistent")
            return "Success: All tickets are consistent"

    except Exception as e:
        logger.error(f"Ticket consistency monitoring error: {str(e)}")
        return f"Error: {str(e)}"

@shared_task
def clean_up_inconsistent_tickets():
    """
    Исправление несогласованных данных о билетах.
    """
    logger.info("Starting ticket data cleanup...")

    try:
        fixed_count = 0

        for ticket in Ticket.objects.all():
            # Проверяем на отрицательное доступное количество
            available = ticket.get_available_count()
            if available < 0:
                # Исправляем, увеличивая available_quantity
                needed = abs(available)
                ticket.available_quantity += needed
                ticket.save()
                fixed_count += 1
                logger.warning(
                    f"Fixed ticket {ticket.id}: added {needed} to available_quantity"
                )

        logger.info(f"Ticket data cleanup: Fixed {fixed_count} tickets")
        return f"Success: Fixed {fixed_count} tickets"

    except Exception as e:
        logger.error(f"Ticket data cleanup error: {str(e)}")
        return f"Error: {str(e)}"

def wait_for_file(file_path, max_attempts=20, delay=1):
    for _ in range(max_attempts):
        if os.path.exists(file_path):
            return True
        time.sleep(delay)
    return False


def _resolve_status_field(model, requested=None):
    """
    Проверяет, что поле статуса обработки видео реально существует в модели.

    Модель может не иметь поля статуса (или иметь поле с другим именем), а
    update_fields с несуществующим полем приводит к ValueError внутри save().
    Поэтому имя статуса приводим к фактически существующему concrete-полю,
    иначе возвращаем None — статус просто не обновляем.
    """
    candidates = []
    if requested:
        candidates.append(requested)
    # Резервные имена, принятые в проекте
    candidates += ["video_processing_status", "video_status"]

    for name in candidates:
        try:
            field = model._meta.get_field(name)
        except FieldDoesNotExist:
            continue
        if field.concrete and not field.many_to_many:
            return name
        logger.warning(
            "CELERY TASK: поле %s у модели %s не является concrete — статус не обновляем",
            name, model.__name__,
        )

    logger.warning(
        "CELERY TASK: у модели %s нет поля статуса обработки видео "
        "(запрошено: %s) — статус не будет обновляться",
        model.__name__, requested,
    )
    return None


def _set_video_status(instance, status_field_name, value):
    """Ставит статус обработки видео, если у модели есть такое поле."""
    if not status_field_name:
        return False
    setattr(instance, status_field_name, value)
    instance.save(update_fields=[status_field_name])
    return True


def _get_video_status(instance, status_field_name):
    """Читает статус обработки видео, возвращает None если поля нет."""
    if not status_field_name:
        return None
    return getattr(instance, status_field_name, None)


@shared_task(bind=True)
def process_video_task(
    self, model_name, instance_id, video_field_name, hash_field_name, status_field_name=None
):
    """
    Асинхронная обработка видео:
    1. Сжимает видео
    2. Добавляет водяной знак
    3. Загружает в Яндекс Cloud (если включен)
    4. Удаляет временный локальный файл

    status_field_name — имя поля статуса у конкретной модели. Если поле не
    передано или не существует в модели, обработка выполняется без записи
    статуса (иначе save(update_fields=[...]) упал бы с ValueError).
    """
    logger.info(f"CELERY TASK STARTED: process_video_task for {model_name} {instance_id}, status_field={status_field_name}")
    try:
        # Разбираем model_name в формате "app_label.model_name"
        if isinstance(model_name, str) and "." in model_name:
            parts = model_name.split(".")
            if len(parts) == 2:
                app_label, model_name = parts
            else:
                if "Venue" in model_name:
                    app_label = "venues"
                else:
                    app_label = "core"
        else:
            if "Venue" in str(model_name):
                app_label = "venues"
            elif "PartnerProfile" in str(model_name):
                app_label = "partner_app"
            else:
                app_label = "core"

        model = apps.get_model(app_label, model_name)
        # Имя поля статуса приводим к реально существующему полю модели,
        # иначе save(update_fields=[...]) упадёт с ValueError
        status_field_name = _resolve_status_field(model, status_field_name)
        try:
            instance = model.objects.get(pk=instance_id)
        except model.DoesNotExist:
            logger.error(f"CELERY TASK: {model_name} {instance_id} does not exist")
            return f"{model_name} {instance_id} does not exist"

        # Устанавливаем статус в processing
        _set_video_status(instance, status_field_name, 'processing')
        logger.info(f"CELERY TASK: Set status to processing for {model_name} {instance_id}")

        video_field = getattr(instance, video_field_name)
        hash_field = getattr(instance, hash_field_name)

        if not video_field:
            logger.info(f"CELERY TASK: No video for {model_name} {instance_id}")
            return f"Видео не требуется: {model_name} {instance_id}"

        # Получаем путь к временному файлу. Видео-обработчик хранит исходник
        # в MEDIA_TEMP_DIR, поэтому путь storage может указывать на MEDIA_ROOT.
        try:
            video_path = video_field.path
        except (NotImplementedError, AttributeError, ValueError):
            video_path = None

        if not video_path or not os.path.exists(video_path):
            temp_root = getattr(
                settings,
                'MEDIA_TEMP_DIR',
                os.path.join(settings.BASE_DIR, 'media_temp'),
            )
            video_name = str(video_field.name).replace('/', os.sep)
            temp_candidates = [
                os.path.join(temp_root, video_name),
                os.path.join(temp_root, os.path.basename(video_name)),
            ]
            for candidate in temp_candidates:
                if os.path.exists(candidate):
                    logger.info(
                        "CELERY TASK: Using temporary video path fallback: %s",
                        candidate,
                    )
                    video_path = candidate
                    break

        logger.info(f"CELERY TASK: Processing video for {model_name} {instance_id}")
        logger.info(f"CELERY TASK: video_field={video_field}")
        logger.info(f"CELERY TASK: video_field.name={video_field.name}")
        logger.info(f"CELERY TASK: video_path={video_path}")
        logger.info(f"CELERY TASK: file exists={os.path.exists(video_path)}")

        if not os.path.exists(video_path):
            logger.error(f"Файл видео не найден: {video_path}")
            # Перечитываем из БД: возможно, другая задача уже обработала видео
            fresh_instance = model.objects.get(pk=instance_id)
            if _get_video_status(fresh_instance, status_field_name) == 'completed':
                logger.info(f"CELERY TASK: {model_name} {instance_id} already completed by another task, skipping")
                return f"Видео уже обработано другой задачей: {instance_id}"
            _set_video_status(fresh_instance, status_field_name, 'failed')
            logger.error(f"CELERY TASK: Set status to failed - file not found: {video_path}")
            return f"Файл не найден: {video_path}"

        # Проверяем размер файла
        file_size = os.path.getsize(video_path)
        logger.info(f"CELERY TASK: Video file size: {file_size} bytes")
        if file_size == 0:
            logger.error(f"Файл видео пуст: {video_path}")
            return f"Файл видео пуст: {video_path}"

        # Пути для временных файлов
        base_dir = os.path.dirname(video_path)
        base_name = os.path.splitext(os.path.basename(video_path))[0]
        compressed_video_path = os.path.join(base_dir, f"{base_name}_compressed.mp4")
        watermarked_video_path = os.path.join(base_dir, f"{base_name}_watermarked.mp4")

        # 1. Сжимаем видео
        logger.info(f"CELERY TASK: Compressing video {video_path}")
        from .utils import compress_video
        if not compress_video(video_path, compressed_video_path):
            logger.error(f"Ошибка при сжатии видео: {video_path}")
            _set_video_status(instance, status_field_name, 'failed')
            return f"Ошибка при сжатии видео: {video_path}"
        logger.info(f"CELERY TASK: Video compressed to {compressed_video_path}")

        # 2. Добавляем водяной знак
        # Используем абсолютный путь к watermark
        watermark_path = os.path.join(os.path.dirname(__file__), '..', 'media', 'watermark.png')
        watermark_path = os.path.abspath(watermark_path)
        logger.info(f"CELERY TASK: Looking for watermark at {watermark_path}")
        if not os.path.exists(watermark_path):
            # Пробуем альтернативный путь
            watermark_path = os.path.join(settings.BASE_DIR, 'media', 'watermark.png')
            logger.info(f"CELERY TASK: Trying alternative path: {watermark_path}")
        if not os.path.exists(watermark_path):
            logger.error(f"Файл водяного знака не найден: {watermark_path}")
            # Удаляем сжатое видео и возвращаем ошибку
            if os.path.exists(compressed_video_path):
                os.remove(compressed_video_path)
            _set_video_status(instance, status_field_name, 'failed')
            return f"Файл водяного знака не найден: {watermark_path}"

        logger.info(f"CELERY TASK: Adding watermark to {compressed_video_path}")
        from .utils import add_watermark_to_video
        if not add_watermark_to_video(compressed_video_path, watermark_path, watermarked_video_path):
            logger.error(f"Ошибка при добавлении водяного знака: {compressed_video_path}")
            # Удаляем сжатое видео и возвращаем ошибку
            if os.path.exists(compressed_video_path):
                os.remove(compressed_video_path)
            _set_video_status(instance, status_field_name, 'failed')
            return f"Ошибка при добавлении водяного знака: {compressed_video_path}"
        logger.info(f"CELERY TASK: Watermark added to {watermarked_video_path}")

        # 3. Загружаем в Яндекс Cloud если включен
        if getattr(settings, 'USE_YANDEX_CLOUD', False):
            logger.info(f"CELERY TASK: Uploading to Yandex Cloud")
            try:
                import boto3
                from botocore.client import Config
                
                # Создаем S3 клиент для Yandex Cloud
                s3_client = boto3.client(
                    's3',
                    endpoint_url=settings.AWS_S3_ENDPOINT_URL,
                    aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
                    aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
                    region_name=settings.AWS_S3_REGION_NAME,
                    config=Config(signature_version='s3v4'),
                )

                # Загружаем файл напрямую через boto3
                cloud_name = video_field.name
                with open(watermarked_video_path, 'rb') as f:
                    file_content = f.read()
                    s3_client.put_object(
                        Bucket=settings.AWS_STORAGE_BUCKET_NAME,
                        Key=cloud_name,
                        Body=file_content,
                        ContentType='video/mp4',
                    )
                logger.info(f"CELERY TASK: Uploaded to Yandex Cloud at {cloud_name}")
                
                # Обновляем путь в модели на Cloud путь
                setattr(instance, video_field_name, cloud_name)
                instance.save(update_fields=[video_field_name])
                
                # Удаляем локальный файл из media_temp после успешной загрузки
                if os.path.exists(video_path):
                    os.remove(video_path)
                    logger.info(f"CELERY TASK: Deleted local video file {video_path}")
                    
            except Exception as e:
                logger.error(f"Ошибка при загрузке в Yandex Cloud: {e}", exc_info=True)
                # Удаляем временные файлы
                for p in [compressed_video_path, watermarked_video_path, video_path]:
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except Exception:
                            pass
                _set_video_status(instance, status_field_name, 'failed')
                return f"Ошибка при загрузке в Cloud: {e}"
        else:
            # Локальный режим - перемещаем обработанный файл
            logger.info(f"CELERY TASK: Local mode, replacing video file")
            try:
                os.replace(watermarked_video_path, video_path)
                # Удаляем исходный файл
                if os.path.exists(video_path + '.bak'):
                    os.remove(video_path + '.bak')
            except Exception as e:
                logger.error(f"Ошибка при замене файла: {e}")
                return f"Ошибка при замене файла: {e}"

        # 4. Обновляем хэш и статус обработки видео
        # Хэш генерируем из имени облачного файла (поскольку _get_video_hash не работает с облаком)
        cloud_name = getattr(instance, video_field_name)
        if cloud_name:
            # Используем имя облачного файла как хэш (или MD5 от имени)
            new_hash = hashlib.md5(str(cloud_name).encode()).hexdigest()
        else:
            new_hash = None
        save_fields = [hash_field_name]
        if status_field_name:
            setattr(instance, status_field_name, 'completed')
            save_fields.append(status_field_name)
        setattr(instance, hash_field_name, new_hash)
        instance.save(update_fields=save_fields)
        logger.info(f"CELERY TASK: Updated hash to {new_hash} and status to completed")

        # 5. Удаляем временные локальные файлы (сжатое и с водяным знаком)
        # video_path уже удалён после загрузки в Cloud
        for p in [compressed_video_path, watermarked_video_path]:
            if os.path.exists(p):
                try:
                    os.remove(p)
                    logger.info(f"CELERY TASK: Deleted temp file {p}")
                except Exception as e:
                    logger.warning(f"Не удалось удалить {p}: {e}")

        logger.info(f"CELERY TASK: Successfully processed video for {model_name} {instance_id}")
        return f"Видео успешно обработано: {instance_id}"
    except Exception as e:
        logger.error(f"Исключение при обработке видео: {str(e)}", exc_info=True)
        # Устанавливаем статус failed при ошибке.
        # ВАЖНО: перечитываем инстанс из БД — к этому моменту другая задача
        # могла уже успешно обработать видео, и нельзя перезаписать
        # 'completed' на 'failed' устаревшим объектом.
        try:
            fresh_instance = model.objects.get(pk=instance_id)
            if _get_video_status(fresh_instance, status_field_name) == 'completed':
                logger.info(
                    f"CELERY TASK: {model_name} {instance_id} already completed by another task, not downgrading to failed"
                )
                return f"Видео уже обработано другой задачей: {instance_id}"
            _set_video_status(fresh_instance, status_field_name, 'failed')
            logger.error(f"CELERY TASK: Set status to failed for {model_name} {instance_id}")
        except Exception:
            pass
        return f"Исключение при обработке видео: {str(e)}"

@shared_task
def close_event_sales():
    """
    Задача Celery для автоматического закрытия продаж билетов
    за указанное количество часов до начала мероприятия.
    Использует значение auto_close_sales_hours из модели Event.
    """

    now = timezone.now()
    events = Event.objects.filter(status="active")

    for event in events:
        # Проверяем, нужно ли автоматически закрывать продажи для этого мероприятия
        if event.auto_close_sales_hours > 0:
            # Вычисляем время закрытия продаж на основе настроек мероприятия
            close_time = event.date_time - timezone.timedelta(
                hours=event.auto_close_sales_hours
            )

            # Если текущее время больше или равно времени закрытия
            if now >= close_time:
                logger.info(
                    f"Продажи билетов для мероприятия {event.title} закрыты за {event.auto_close_sales_hours} часов до начала."
                )

    return f"Проверка и закрытие продаж выполнены: {now}"

@shared_task
def check_unpaid_tickets():
    """
    Задача Celery для проверки неоплаченных билетов.
    Возвращает билет в продажу после подтверждения провайдером отмены платежа.
    """
    from django.utils import timezone
    from core.models import Order, Ticket, RobokassaPayment
    from django.core.mail import send_mail
    from django.template.loader import render_to_string
    from django.utils.html import strip_tags
    from django.conf import settings

    now = timezone.now()
    unpaid_orders = Order.objects.filter(
        payment_status__in=["pending"],
        is_paid=False,
        created_at__lte=now - timezone.timedelta(minutes=15)
    ).select_related("ticket__event")

    checked_robokassa_payments = {}
    for order in unpaid_orders:
        if order.payment_id:
            if settings.ROBOKASSA_TEST_MODE:
                payment = RobokassaPayment.objects.filter(
                    pk=order.payment_id
                ).first()
                if payment and payment.status == "succeeded":
                    continue
                if payment and payment.status == "pending":
                    if payment.created_at > now - timezone.timedelta(minutes=15):
                        continue
                    RobokassaPayment.objects.filter(
                        pk=payment.pk,
                        status="pending",
                    ).update(status="canceled")
            try:
                if not settings.ROBOKASSA_TEST_MODE:
                    inv_id = int(order.payment_id)
                    if inv_id not in checked_robokassa_payments:
                        from payment.robokassa import get_operation_state

                        checked_robokassa_payments[inv_id] = get_operation_state(inv_id)
                    operation_state = checked_robokassa_payments[inv_id]
            except Exception:
                logger.exception(
                    "Не удалось проверить платёж Робокассы для заказа #%s",
                    order.id,
                )
                continue

            if not settings.ROBOKASSA_TEST_MODE and operation_state not in (10, 60):
                if operation_state == 100:
                    logger.warning(
                        "Робокасса подтверждает оплату InvId=%s, ожидается ResultURL",
                        inv_id,
                    )
                continue
            if not settings.ROBOKASSA_TEST_MODE:
                RobokassaPayment.objects.filter(
                    pk=inv_id,
                    status="pending",
                ).update(status="canceled")

        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order.pk)
            if order.payment_status != "pending" or order.is_paid:
                continue
            ticket = Ticket.objects.select_for_update().get(pk=order.ticket_id)
            ticket.available_quantity += order.quantity
            ticket.save(update_fields=["available_quantity"])
            order.payment_status = "canceled"
            order.save(update_fields=["payment_status"])

        # Уведомляем пользователя
        email = order.participant_data.get("email")
        if email:
            try:
                subject = f"Срок оплаты заказа #{order.id} истёк"
                context = {
                    "order": order,
                    "event": order.ticket.event,
                }
                html = render_to_string("emails/order_canceled.html", context)
                send_mail(
                    subject,
                    strip_tags(html),
                    get_from_email("tickets"),
                    [email],
                    html_message=html,
                )
            except Exception as e:
                logger.error(f"Ошибка отправки уведомления для заказа {order.id}: {e}")

        logger.info(f"Заказ {order.id} отменен из-за неоплаты. Билеты возвращены в продажу.")


@shared_task
def check_robokassa_refunds():
    """Synchronize pending refund requests and release tickets after confirmation."""
    from decimal import Decimal, InvalidOperation

    from core.models import Order, OrderTicket, RobokassaRefund, Ticket
    from payment.robokassa import get_refund_status

    completed = 0
    refunds = RobokassaRefund.objects.filter(
        status="processing",
        request_id__isnull=False,
    )
    for refund in refunds.iterator():
        try:
            result = get_refund_status(refund.request_id)
        except Exception:
            logger.exception(
                "[robokassa-refund] Не удалось проверить возврат #%s",
                refund.pk,
            )
            continue

        with transaction.atomic():
            refund = RobokassaRefund.objects.select_for_update().get(pk=refund.pk)
            if refund.status != "processing":
                continue

            state = result["label"]
            if state == "processing":
                continue
            if state == "canceled":
                refund.status = "canceled"
                refund.response_data = result
                refund.save(
                    update_fields=["status", "response_data", "updated_at"]
                )
                continue
            if state != "finished":
                logger.warning(
                    "[robokassa-refund] Неизвестный статус возврата #%s: %s",
                    refund.pk,
                    state,
                )
                refund.status = "unknown"
                refund.response_data = result
                refund.save(
                    update_fields=["status", "response_data", "updated_at"]
                )
                continue
            try:
                returned_amount = Decimal(str(result["amount"])).quantize(
                    Decimal("0.01")
                )
            except (KeyError, InvalidOperation, TypeError, ValueError):
                refund.status = "unknown"
                refund.response_data = result
                refund.save(
                    update_fields=["status", "response_data", "updated_at"]
                )
                logger.error(
                    "[robokassa-refund] В ответе возврата #%s отсутствует корректная сумма",
                    refund.pk,
                )
                continue
            if returned_amount != refund.amount:
                refund.status = "unknown"
                refund.response_data = result
                refund.save(
                    update_fields=["status", "response_data", "updated_at"]
                )
                logger.error(
                    "[robokassa-refund] Сумма возврата #%s не совпала: expected=%s, received=%s",
                    refund.pk,
                    refund.amount,
                    returned_amount,
                )
                continue

            if refund.order_ticket_id:
                order = Order.objects.select_for_update().get(pk=refund.order_id)
                ticket = Ticket.objects.select_for_update().get(pk=order.ticket_id)
                order_ticket = OrderTicket.objects.select_for_update().get(
                    pk=refund.order_ticket_id
                )
                if not order_ticket.is_refunded:
                    order_ticket.is_refunded = True
                    order_ticket.save(update_fields=["is_refunded"])
                    ticket.available_quantity += 1
                    ticket.save(update_fields=["available_quantity"])
                if not order.tickets.filter(is_refunded=False).exists():
                    order.payment_status = "refunded"
                    order.save(update_fields=["payment_status"])
            else:
                orders = list(refund.orders.order_by("id")) or [refund.order]
                locked_orders = [
                    Order.objects.select_for_update().get(pk=order.pk)
                    for order in orders
                ]
                for order in locked_orders:
                    ticket = Ticket.objects.select_for_update().get(pk=order.ticket_id)
                    order_tickets = list(
                        OrderTicket.objects.select_for_update().filter(order=order)
                    )
                    active_tickets = [
                        order_ticket
                        for order_ticket in order_tickets
                        if not order_ticket.is_refunded
                    ]
                    for order_ticket in active_tickets:
                        order_ticket.is_refunded = True
                        order_ticket.save(update_fields=["is_refunded"])
                    ticket.available_quantity += (
                        len(active_tickets) if order_tickets else order.quantity
                    )
                    ticket.save(update_fields=["available_quantity"])
                    order.payment_status = "refunded"
                    order.save(update_fields=["payment_status"])

            refund.status = "succeeded"
            refund.response_data = result
            refund.save(update_fields=["status", "response_data", "updated_at"])
            completed += 1

    return f"Подтверждено возвратов Robokassa: {completed}"


@shared_task
def check_reserved_tickets():
    """
    Задача Celery для проверки забронированных билетов.
    Отправляет напоминания об оплате за 48 и 24 часа до мероприятия.
    """
    now = timezone.now()

    # Получаем все забронированные заказы, которые еще не оплачены
    reserved_order_ids = Order.objects.filter(
        payment_status="reserved", is_paid=False
    ).values_list("pk", flat=True)

    for order_id in reserved_order_ids:
        expired_order = None
        reminder_hours = None
        with transaction.atomic():
            candidate = Order.objects.filter(pk=order_id).values("payment_id").first()
            if candidate is None:
                continue
            payment_id = candidate["payment_id"]
            payment = None
            if payment_id:
                try:
                    payment = RobokassaPayment.objects.select_for_update().filter(
                        pk=int(payment_id)
                    ).first()
                except (TypeError, ValueError):
                    logger.warning(
                        "Некорректный payment_id у брони %s: %s",
                        order_id,
                        payment_id,
                    )

            order = Order.objects.select_for_update().filter(pk=order_id).first()
            if (
                order is None
                or order.payment_status != "reserved"
                or order.is_paid
                or order.payment_id != payment_id
            ):
                continue

            if payment and payment.status == "succeeded":
                order.payment_status = "succeeded"
                order.is_paid = True
                order.save(update_fields=["payment_status", "is_paid"])
                continue

            if order.payment_deadline and now >= order.payment_deadline:
                ticket = Ticket.objects.select_for_update().get(pk=order.ticket_id)
                if payment and payment.status == "pending":
                    payment.status = "canceled"
                    payment.save(update_fields=["status", "updated_at"])
                order.payment_status = "canceled"
                order.is_paid = False
                order.save(update_fields=["payment_status", "is_paid"])
                ticket.available_quantity += order.quantity
                ticket.save(update_fields=["available_quantity"])
                expired_order = order
            else:
                time_until_event = (
                    order.ticket.event.date_time - now
                ).total_seconds() / 3600
                if 48 >= time_until_event > 47 and not order.reminder_48_sent:
                    order.reminder_48_sent = True
                    reminder_hours = 48
                elif 24 >= time_until_event > 23 and not order.reminder_24_sent:
                    order.reminder_24_sent = True
                    reminder_hours = 24
                if reminder_hours:
                    order.save(
                        update_fields=[
                            "reminder_48_sent" if reminder_hours == 48
                            else "reminder_24_sent"
                        ]
                    )

        if expired_order:
            try:
                send_reservation_cancelation(expired_order)
            except Exception:
                logger.exception(
                    "Не удалось отправить уведомление об отмене заказа %s",
                    expired_order.pk,
                )
            logger.info(
                "Заказ %s отменен из-за просрочки оплаты. Билеты возвращены в продажу",
                expired_order.pk,
            )
        elif reminder_hours:
            try:
                send_reservation_reminder(order, reminder_hours)
            except Exception:
                logger.exception(
                    "Не удалось отправить напоминание об оплате заказа %s",
                    order.pk,
                )
            else:
                logger.info(
                    "Отправлено напоминание за %s часов для заказа %s",
                    reminder_hours,
                    order.pk,
                )

    return f"Проверка забронированных билетов выполнена: {now}"

def send_reservation_reminder(order, hours_until_event):
    """Отправляет уведомление о необходимости оплаты забронированного билета."""
    user_email = order.participant_data.get("email")
    if not user_email:
        return

    event = order.ticket.event

    # Генерируем ссылку для оплаты
    payment_link = generate_payment_link(order)

    subject = f"Напоминание об оплате билета на мероприятие {event.title}"

    context = {
        "order": order,
        "event": event,
        "hours_until_event": hours_until_event,
        "payment_link": payment_link,
        "site_name": "Платформа мероприятий",
    }

    html_message = render_to_string("emails/reservation_reminder.html", context)
    plain_message = strip_tags(html_message)

    send_mail(
        subject,
        plain_message,
        get_from_email("tickets"),
        [user_email],
        html_message=html_message,
    )

def send_reservation_cancelation(order):
    """Отправляет уведомление об отмене бронирования из-за просрочки оплаты."""
    user_email = order.participant_data.get("email")
    if not user_email:
        return

    event = order.ticket.event

    subject = f"Отмена бронирования билета на мероприятие {event.title}"

    context = {
        "order": order,
        "event": event,
    }

    html_message = render_to_string("emails/reservation_canceled.html", context)
    plain_message = strip_tags(html_message)

    send_mail(
        subject,
        plain_message,
        get_from_email("tickets"),
        [user_email],
        html_message=html_message,
    )

def generate_payment_link(order, request=None):
    """
    Генерирует ссылку для оплаты забронированного билета.

    Ведёт на pay_reserved_order — эндпоинт, который создаёт платёж в ЮКассе
    для конкретного заказа (тот же, что используется в письме о бронировании).
    """
    from django.urls import reverse

    path = reverse("payment:pay_reserved_order", args=[order.id])
    if request:
        return request.build_absolute_uri(path)

    base_url = getattr(settings, "SITE_URL", "https://bizafisha.ru")
    return f"{base_url.rstrip('/')}{path}"

@shared_task
def manage_event_statuses():
    """
    Задача Celery для автоматического управления статусами мероприятий.
    1. Если наступило время начала мероприятия → ставим статус "active"
    2. Если время окончания (дата + длительность) прошло → ставим статус "completed"
    """
    from core.models import Event
    from django.utils import timezone

    now = timezone.now()
    updated_count = 0

    # 1. Активируем мероприятия, которые должны начаться
    events_to_activate = Event.objects.filter(
        status__in=["on_moderation", "active"],
        date_time__lte=now,
    )
    for event in events_to_activate:
        if event.status != "active":
            event.status = "active"
            event.save(update_fields=["status"])
            logger.info(f"Мероприятие {event.title} активировано (наступило время начала)")
            updated_count += 1

    # 2. Завершаем прошедшие мероприятия
    events_to_complete = Event.objects.filter(
        status="active",
    )
    for event in events_to_complete:
        ends_at = event.ends_at
        if ends_at and now >= ends_at:
            event.status = "completed"
            event.save(update_fields=["status"])
            logger.info(
                f"Мероприятие {event.title} завершено "
                f"(дата: {event.date_time}, окончание: {ends_at})"
            )
            updated_count += 1

    logger.info(f"manage_event_statuses: обновлено {updated_count} мероприятий")
    return f"Updated {updated_count} events"


@shared_task
def check_and_apply_scheduled_package_changes():
    """
    Задача Celery для обслуживания подписок на пакеты.

    1. Завершает истёкшие подписки: если у подписки запланирована смена
       пакета — применяет её (новый пакет активен, старый закрыт),
       иначе просто деактивирует подписку. Без этого подписка с прошедшим
       end_date оставалась бы активной в БД бесконечно.
    2. Применяет запланированные смены пакетов, у которых наступила дата.

    Порядок важен: сначала применяем запланированную смену для истёкшей
    подписки, и только потом деактивируем то, что осталось без смены.
    """
    from core.models import UserPackageSubscription
    from django.utils import timezone

    logger.info("Starting scheduled package change check...")

    try:
        now = timezone.now()
        applied_changes = 0
        expired_count = 0

        # 1. Истёкшие активные подписки
        expired_subscriptions = UserPackageSubscription.objects.filter(
            is_active=True,
            end_date__lte=now,
        )

        for subscription in expired_subscriptions:
            try:
                if subscription.scheduled_change_to_id:
                    # Запланированная смена: создаём активную подписку
                    # на новый пакет, старую закрываем
                    new_subscription = subscription.apply_scheduled_change()
                    if new_subscription:
                        applied_changes += 1
                        logger.info(
                            "Applied scheduled package change for user %s: %s -> %s",
                            subscription.user.email,
                            subscription.package.name,
                            new_subscription.package.name,
                        )
                else:
                    subscription.is_active = False
                    subscription.save(update_fields=["is_active"])
                    expired_count += 1
                    logger.info(
                        "Deactivated expired subscription %s (package %s, user %s)",
                        subscription.id,
                        subscription.package.name,
                        subscription.user.email,
                    )
            except Exception as e:
                logger.error(
                    "Error processing subscription %s: %s",
                    subscription.id,
                    str(e),
                )
                continue

        # 2. Запланированные смены, чья дата наступила
        # (подписка ещё активна — смена может наступить раньше end_date)
        subscriptions = UserPackageSubscription.objects.filter(
            scheduled_change_to__isnull=False,
            scheduled_change_date__lte=now,
            is_active=True,
        )

        for subscription in subscriptions:
            try:
                new_subscription = subscription.apply_scheduled_change()
                if new_subscription:
                    applied_changes += 1
                    logger.info(f"Applied scheduled package change for user {subscription.user.email}: {subscription.package.name} -> {new_subscription.package.name}")
            except Exception as e:
                logger.error(f"Error applying scheduled package change for subscription {subscription.id}: {str(e)}")
                continue

        logger.info(f"Scheduled package change check completed. Applied {applied_changes} changes, deactivated {expired_count} expired subscriptions.")
        return f"Success: Applied {applied_changes} scheduled package changes, deactivated {expired_count} expired subscriptions"

    except Exception as e:
        logger.error(f"Error during scheduled package change check: {str(e)}")
        return f"Error: {str(e)}"


def _clean_single_event_media(event):
    """
    Удаляет второстепенные медиа у одного архивного мероприятия.

    Сохраняются: основное фото мероприятия (event.image), одно главное фото
    галереи (is_primary), сами записи Event/Ticket/Order и история участников.
    Удаляются: остальные фото галереи, видео и файл программы.

    Возвращает dict со статистикой по одному мероприятию:
    {"title", "date", "photos_deleted", "video_deleted", "program_deleted"}.
    """
    from core.models import EventImage

    stats = {
        "title": event.title,
        "date": event.date_time,
        "photos_deleted": 0,
        "video_deleted": False,
        "program_deleted": False,
    }

    # 1. Галерея: оставляем одно главное фото, остальные удаляем.
    gallery = list(event.images.order_by("-is_primary", "id"))
    if gallery:
        primary = next((img for img in gallery if img.is_primary), gallery[0])
        # Если главное фото не было размечено — размечаем и синхронизируем.
        if not primary.is_primary:
            EventImage.objects.filter(event=event).update(is_primary=False)
            primary.is_primary = True
            primary.save(update_fields=["is_primary"])
            event.set_primary_from_event_images()
        for img in gallery:
            if img.pk == primary.pk:
                continue
            img.delete()  # delete() сам удаляет файл из хранилища
            stats["photos_deleted"] += 1

    # 2. Видео: удаляем файл и обнуляем поле с хэшем.
    if event.video_url:
        event.delete_file_field("video_url")
        event.video_url = None
        event.processed_video_url_hash = None
        event.save(update_fields=["video_url", "processed_video_url_hash"])
        stats["video_deleted"] = True

    # 3. Программа (PDF): удаляем файл и обнуляем поле.
    if event.program_file:
        event.delete_file_field("program_file")
        event.program_file = None
        event.save(update_fields=["program_file"])
        stats["program_deleted"] = True

    return stats


def _send_media_cleanup_notification(organizer, cleaned_events):
    """
    Отправляет организатору одно дайджест-письмо об очистке медиа
    его архивных мероприятий. Ошибка отправки не прерывает чистку.
    """
    if not organizer or not getattr(organizer, "email", None) or not cleaned_events:
        return

    from django.core.mail import send_mail
    from django.template.loader import render_to_string
    from django.utils.html import strip_tags

    subject = "Очистка медиа архивных мероприятий"
    context = {
        "organizer": organizer,
        "cleaned_events": cleaned_events,
        "total_events": len(cleaned_events),
        "site_url": getattr(settings, "SITE_URL", "https://bizafisha.ru"),
    }

    try:
        html_message = render_to_string(
            "emails/archived_media_cleanup.html", context
        )
        plain_message = strip_tags(html_message)
        send_mail(
            subject,
            plain_message,
            get_from_email("support"),
            [organizer.email],
            html_message=html_message,
        )
        logger.info(
            "cleanup_archived_event_media: отправлено уведомление %s (%d мероприятий)",
            organizer.email,
            len(cleaned_events),
        )
    except Exception as e:
        logger.error(
            "cleanup_archived_event_media: ошибка отправки уведомления %s: %s",
            getattr(organizer, "email", "?"),
            e,
            exc_info=True,
        )


@shared_task
def cleanup_archived_event_media():
    """
    Периодическая очистка медиа архивных мероприятий.

    Для мероприятий в статусах completed / on_moderation / rejected,
    прошедших дату более ARCHIVED_EVENT_MEDIA_RETENTION_DAYS (~полгода) назад:
    - в галерее оставляем только главное фото, остальные удаляем;
    - удаляем видео и файл программы.

    Активные (status="active") мероприятия не затрагиваются.

    Сами мероприятия, билеты, заказы и история участников НЕ удаляются.
    Каждому организатору отправляется дайджест-письмо.
    """
    from core.models import Event

    retention_days = getattr(settings, "ARCHIVED_EVENT_MEDIA_RETENTION_DAYS", 183)
    cutoff = timezone.now() - timezone.timedelta(days=retention_days)

    events = Event.objects.filter(
        status__in=["completed", "on_moderation", "rejected"],
        date_time__lte=cutoff,
    ).select_related("organizer")

    logger.info(
        "cleanup_archived_event_media: найдено %d архивных мероприятий "
        "(старше %d дней)",
        events.count(),
        retention_days,
    )

    # Группируем статистику по организатору для дайджест-писем.
    by_organizer = {}
    total = {"events": 0, "photos": 0, "videos": 0, "programs": 0}

    for event in events:
        try:
            stats = _clean_single_event_media(event)
        except Exception as e:
            logger.error(
                "cleanup_archived_event_media: ошибка обработки мероприятия %s: %s",
                event.pk,
                e,
                exc_info=True,
            )
            continue

        # Уведомляем только если что-то реально удалено.
        if (
            stats["photos_deleted"]
            or stats["video_deleted"]
            or stats["program_deleted"]
        ):
            by_organizer.setdefault(event.organizer_id, []).append(stats)
            total["events"] += 1
            total["photos"] += stats["photos_deleted"]
            total["videos"] += int(stats["video_deleted"])
            total["programs"] += int(stats["program_deleted"])

    # Отправляем по дайджест-письму на каждого организатора.
    organizers_map = {e.organizer_id: e.organizer for e in events}
    for organizer_id, cleaned in by_organizer.items():
        organizer = organizers_map.get(organizer_id)
        _send_media_cleanup_notification(organizer, cleaned)

    result = (
        f"Success: очищено {total['events']} мероприятий, "
        f"удалено фото {total['photos']}, видео {total['videos']}, "
        f"программ {total['programs']}"
    )
    logger.info("cleanup_archived_event_media: %s", result)
    return result