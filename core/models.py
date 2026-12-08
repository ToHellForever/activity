from decimal import Decimal

from django.contrib.auth.models import AbstractUser
from django.contrib.postgres.indexes import GinIndex
from django.db import models
import os
import logging
from django.contrib.auth import get_user_model
from django.core.validators import FileExtensionValidator, MinValueValidator
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from core.mixins import VideoWatermarkMixin, ImageWatermarkMixin

try:
    from core.redis_utils import get_lock

    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False

logger = logging.getLogger(__name__)


def validate_partner_agreement_size(uploaded_file):
    max_size = 10 * 1024 * 1024
    if uploaded_file.size > max_size:
        raise ValidationError("Размер файла договора не должен превышать 10 МБ.")


def validate_faq_icon_size(uploaded_file):
    max_size = 2 * 1024 * 1024
    if uploaded_file.size > max_size:
        raise ValidationError("Размер иконки FAQ не должен превышать 2 МБ.")


class CustomUser(AbstractUser, VideoWatermarkMixin):
    USER_TYPE_CHOICES = (
        ("guest", "Гость"),
        ("visitor", "Посетитель"),
        ("partner", "Партнёр"),
    )
    email = models.EmailField(max_length=254, verbose_name="Email", unique=True)
    user_type = models.CharField(
        max_length=10,
        choices=USER_TYPE_CHOICES,
        default="guest",
        verbose_name="Тип пользователя",
    )
    username = models.CharField(max_length=150, unique=True, verbose_name="Логин")
    phone = models.CharField(
        max_length=30, blank=True, null=True, verbose_name="Телефон"
    )
    is_verified = models.BooleanField(default=False, verbose_name="Подтверждено")
    verification_status = models.CharField(
        max_length=20,
        choices=[
            ("not_submitted", "Не отправлено"),
            ("pending", "На рассмотрении"),
            ("approved", "Подтверждено"),
            ("rejected", "Отклонено"),
        ],
        default="not_submitted",
        verbose_name="Статус партнёра",
    )

    # Статус "Проверенный организатор" (на основе загруженных документов)
    organizer_status = models.CharField(
        max_length=20,
        choices=[
            ("none", "Нет отметки"),
            ("pending", "На рассмотрении"),
            ("approved", "Подтверждено"),
            ("rejected", "Отклонено"),
        ],
        default="none",
        verbose_name="Статус проверенного организатора",
    )
    organizer_rejection_reason = models.TextField(
        blank=True,
        null=True,
        verbose_name="Причина отклонения документов организатора",
    )

    # Права доступа партнёра (выдаются админом при одобрении)
    permissions = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Права доступа",
        help_text="Функции, доступные партнёру: создание ивентов, отчёты, выплаты и т.д.",
    )

    # Причина отказа (заполняется админом при отклонении)
    rejection_reason = models.TextField(
        blank=True,
        null=True,
        verbose_name="Причина отказа",
        help_text="Причина, по которой заявка партнёра была отклонена",
    )

    # Токен для восстановления пароля (временно, удаляется после использования)
    password_reset_token = models.CharField(
        max_length=64,
        blank=True,
        null=True,
        verbose_name="Токен восстановления пароля",
        help_text="Временный токен для сброса пароля по ссылке из письма",
    )
    password_reset_created_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name="Дата создания токена восстановления",
    )

    # ─── Согласия пользователя (152-ФЗ) ───────────────────────────────
    consent_personal_data = models.BooleanField(
        default=False,
        verbose_name="Согласие на обработку персональных данных",
    )
    consent_personal_data_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name="Дата согласия на обработку ПД",
    )
    consent_marketing = models.BooleanField(
        default=False,
        verbose_name="Согласие на рассылку",
    )
    consent_marketing_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name="Дата согласия на рассылку",
    )

    # ─── Жизненный цикл незавершённой регистрации ────────────────────
    # Когда последний раз реально уходило письмо с кодом. От этой даты
    # считается час до автоудаления неподтверждённого аккаунта. Обновляется
    # только при успешной отправке — спам кнопкой «отправить снова» не
    # продлевает жизнь резервации чужого email.
    last_verification_sent_at = models.DateTimeField(
        blank=True,
        null=True,
        verbose_name="Последняя отправка кода подтверждения",
    )

    # Сколько писем с кодом ушло с момента регистрации. Лимит —
    # VERIFICATION_MAX_SENDS (3). После лимита повторные отправки
    # отклоняются, и аккаунт удаляется по сроку.
    verification_send_count = models.PositiveIntegerField(
        default=0,
        verbose_name="Количество отправок кода",
    )

    # Незавершённая регистрация живёт час с последней реальной отправки
    # письма. Дальше аккаунт удаляется, и email освобождается для владельца.
    UNVERIFIED_ACCOUNT_TTL_MINUTES = 60
    # Максимум писем с кодом на одну незавершённую регистрацию
    VERIFICATION_MAX_SENDS = 3

    def unverified_expires_at(self):
        """Момент, когда незавершённая регистрация будет удалена."""
        if self.is_verified or self.last_verification_sent_at is None:
            return None
        return self.last_verification_sent_at + timezone.timedelta(
            minutes=self.UNVERIFIED_ACCOUNT_TTL_MINUTES
        )

    @property
    def is_verified_organizer(self):
        """Подтверждён ли пользователь как организатор по документам."""
        return self.user_type == "partner" and self.organizer_status == "approved"

    def is_stale_unverified(self):
        """Незавершённая регистрация просрочена и подлежит удалению."""
        expires_at = self.unverified_expires_at()
        return expires_at is not None and timezone.now() > expires_at

    def set_marketing_consent(
        self, consent, *, changed_at=None, record_unchanged=False
    ):
        """Persist a consent change and append it to the audit history."""
        if not self.pk:
            raise ValueError(
                "Нельзя записать согласие для несохранённого пользователя."
            )

        consent = bool(consent)
        changed_at = changed_at or timezone.now()

        with transaction.atomic():
            current = type(self).objects.select_for_update().get(pk=self.pk)
            if current.consent_marketing == consent and not record_unchanged:
                self.consent_marketing = current.consent_marketing
                self.consent_marketing_at = current.consent_marketing_at
                return False

            current.consent_marketing = consent
            current.consent_marketing_at = changed_at
            current.save(update_fields=["consent_marketing", "consent_marketing_at"])
            MarketingConsentEvent.objects.create(
                user=current,
                email=current.email,
                consent=consent,
                changed_at=changed_at,
            )

        self.consent_marketing = consent
        self.consent_marketing_at = changed_at
        return True

    def delete(self, *args, **kwargs):
        """Удаляет все связанные объекты перед удалением пользователя."""
        # Удаляем все подписки пользователя
        self.userpackagesubscription_set.all().delete()
        super().delete(*args, **kwargs)


User = get_user_model()


class MarketingConsentEvent(models.Model):
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="marketing_consent_events",
        verbose_name="Пользователь",
    )
    email = models.EmailField("Почта")
    consent = models.BooleanField("Статус согласия")
    changed_at = models.DateTimeField("Дата изменения")

    class Meta:
        verbose_name = "История согласия на рассылку"
        verbose_name_plural = "История согласий на рассылку"
        ordering = ("-changed_at", "-pk")

    def __str__(self):
        status = "Согласен" if self.consent else "Не согласен"
        return f"{self.email} — {status} ({self.changed_at})"


class PartnerDocument(models.Model):
    """
    Модель для хранения документов партнёра, загруженных для верификации.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, verbose_name="Партнёр")
    document = models.FileField(
        upload_to="partner_documents/",
        verbose_name="Документ",
        storage=None,  # Будет установлено в apps.py
    )
    uploaded_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата загрузки")
    is_approved = models.BooleanField(
        default=False, verbose_name="Подтверждено модератором"
    )
    reviewed_at = models.DateTimeField(
        blank=True, null=True, verbose_name="Дата проверки"
    )
    reviewer = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_documents",
        verbose_name="Модератор",
    )
    rejection_reason = models.TextField(
        blank=True, null=True, verbose_name="Причина отклонения"
    )

    def __str__(self):
        status = (
            "подтверждён"
            if self.is_approved
            else ("отклонён" if self.rejection_reason else "на проверке")
        )
        return f"Документ {self.user.get_full_name()} - {status}"

    def get_user_name(self):
        """Возвращает имя пользователя для админки."""
        return self.user.get_full_name() or self.user.email

    class Meta:
        verbose_name = "Документ партнёра"
        verbose_name_plural = "Документы партнёров"
        ordering = ["-uploaded_at"]


class Category(models.Model):
    """Модель для категорий мероприятий."""

    name = models.CharField(
        max_length=100, unique=True, verbose_name="Название категории"
    )

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "Категория"
        verbose_name_plural = "Категории"
        ordering = ["name"]


class Format(models.Model):
    """Модель для форматов мероприятий."""

    name = models.CharField(
        max_length=100, unique=True, verbose_name="Название формата"
    )

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "Формат"
        verbose_name_plural = "Форматы"
        ordering = ["name"]


class EventPackage(models.Model):
    """Модель для пакетов мероприятий."""

    name = models.CharField(max_length=100, unique=True, verbose_name="Название пакета")
    price = models.DecimalField(
        max_digits=10, decimal_places=2, default=0.00, verbose_name="Цена пакета"
    )
    max_active_events = models.PositiveIntegerField(
        default=1, verbose_name="Максимум активных мероприятий"
    )
    event_card_type = models.CharField(
        max_length=20,
        choices=[
            ("basic", "Базовая"),
            ("extended", "Расширенная"),
            ("priority", "Приоритетная"),
        ],
        default="basic",
        verbose_name="Тип карточки события",
    )
    description_type = models.CharField(
        max_length=20,
        choices=[
            ("short", "Краткое"),
            ("detailed", "Подробное"),
        ],
        default="short",
        verbose_name="Тип описания",
    )
    max_description_length = models.PositiveIntegerField(
        default=1500,
        validators=[MinValueValidator(1)],
        verbose_name="Максимум символов в описании мероприятия",
        help_text="Укажите максимальное количество символов в описании мероприятий этого пакета.",
    )
    description = models.TextField(
        verbose_name="Описание", default="", blank=True, null=True
    )
    priority_description = models.TextField(
        verbose_name="Описание приоритета", default="", blank=True, null=True
    )
    has_program_and_speakers = models.BooleanField(
        default=True, verbose_name="Программа и спикеры"
    )
    max_photos = models.PositiveIntegerField(default=1, verbose_name="Максимум фото")
    has_video = models.BooleanField(default=False, verbose_name="Видео")
    has_platform_request = models.BooleanField(
        default=True, verbose_name="Заявка внутри платформы"
    )
    has_free_registration = models.BooleanField(
        default=True, verbose_name="Зарегистрироваться (бесплатное мероприятие)"
    )
    has_ticket_sales = models.BooleanField(default=True, verbose_name="Покупка билета")
    visibility_level = models.CharField(
        max_length=20,
        choices=[
            ("basic", "Базовая"),
            ("enhanced", "Повышенная"),
            ("priority", "Приоритетная"),
        ],
        default="basic",
        verbose_name="Видимость в каталоге",
    )
    has_collection_participation = models.BooleanField(
        default=False, verbose_name="Участие в подборках"
    )
    is_monthly = models.BooleanField(default=False, verbose_name="Ежемесячная подписка")

    class Meta:
        verbose_name = "Пакет мероприятия"
        verbose_name_plural = "Пакеты мероприятий"

    def __str__(self):
        return self.name

    @classmethod
    def ordered_by_priority(cls):
        """
        Пакеты от «крутого» к «обычному»: priority > extended > basic.
        Единственный источник порядка для всех карточек тарифов
        (дашборд партнёра, дашборд посетителя, форма мероприятия).
        """
        package_order = {"priority": 0, "extended": 1, "basic": 2}
        return sorted(
            cls.objects.all(),
            key=lambda package: package_order.get(package.event_card_type, 99),
        )

    def can_create_event(self, user):
        """Проверяет, может ли пользователь создать новое мероприятие с этим пакетом"""
        active_events_count = Event.objects.filter(
            organizer=user, status__in=["active", "on_moderation"], package=self
        ).count()
        return active_events_count < self.max_active_events


class UserPackageSubscription(models.Model):
    """Модель для хранения информации о подписках пользователей на пакеты."""

    user = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, verbose_name="Пользователь"
    )
    package = models.ForeignKey(
        EventPackage,
        on_delete=models.CASCADE,
        verbose_name="Пакет",
        related_name="active_subscriptions",
    )
    applicant_name = models.CharField(
        max_length=255, blank=True, default="", verbose_name="Имя заявителя"
    )
    applicant_phone = models.CharField(
        max_length=30, blank=True, default="", verbose_name="Телефон заявителя"
    )
    applicant_email = models.EmailField(
        blank=True, default="", verbose_name="Email заявителя"
    )
    start_date = models.DateTimeField(
        default=timezone.now, verbose_name="Дата начала подписки"
    )
    end_date = models.DateTimeField(verbose_name="Дата окончания подписки")
    is_active = models.BooleanField(default=True, verbose_name="Активна")
    subscription_type = models.CharField(
        max_length=20,
        choices=[
            ("monthly", "Ежемесячная подписка"),
        ],
        default="monthly",
        verbose_name="Тип подписки",
    )
    scheduled_change_to = models.ForeignKey(
        EventPackage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Запланированный пакет",
        help_text="Пакет, на который будет переключена подписка после окончания текущей",
        related_name="scheduled_subscriptions",
    )
    scheduled_change_date = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Дата запланированного изменения",
        help_text="Дата, когда должен вступить в силу запланированный пакет",
    )

    class Meta:
        verbose_name = "Подписка на пакет"
        verbose_name_plural = "Подписки на пакеты"

    def __str__(self):
        return f"{self.user.email} - {self.package.name}"

    def save(self, *args, **kwargs):
        """Обновляем статус активности подписки и дату окончания при сохранении."""
        # Автоматический срок задаём только если дата не была передана явно.
        # Это важно для выдачи пакета администратором на произвольный срок.
        if not self.pk and not self.end_date:
            if self.subscription_type == "monthly":
                self.end_date = timezone.now() + timezone.timedelta(days=30)
            else:  # one_time
                self.end_date = timezone.now() + timezone.timedelta(days=365)

        # Обновляем is_active, если подписка просрочена
        if self.end_date and self.end_date < timezone.now():
            self.is_active = False

        super().save(*args, **kwargs)

    def is_expired(self):
        """Проверяет, истекла ли подписка."""
        return self.end_date and self.end_date < timezone.now()

    def can_change_package(self):
        """Проверяет, может ли пользователь изменить пакет."""
        return self.is_active

    def schedule_package_change(self, new_package):
        """Планирует изменение пакета после окончания текущего."""
        if not self.is_active:
            raise ValidationError("Нельзя запланировать смену для неактивной подписки.")
        if new_package.pk == self.package_id:
            raise ValidationError("Нельзя запланировать смену на текущий пакет.")

        self.scheduled_change_to = new_package
        self.scheduled_change_date = self.end_date
        # Сохраняем точечно: полный save() при просроченном end_date
        # выставил бы is_active=False, и задача Celery (фильтр is_active=True)
        # не нашла бы подписку для применения запланированной смены.
        self.save(update_fields=["scheduled_change_to", "scheduled_change_date"])

    def apply_scheduled_change(self):
        """Применяет запланированное изменение пакета."""
        if self.scheduled_change_to and self.scheduled_change_date <= timezone.now():
            # Create new subscription with the scheduled package
            new_subscription = UserPackageSubscription.objects.create(
                user=self.user,
                package=self.scheduled_change_to,
                subscription_type=(
                    "monthly" if self.scheduled_change_to.is_monthly else "one_time"
                ),
                is_active=True,
            )

            # Clear scheduled change
            self.scheduled_change_to = None
            self.scheduled_change_date = None
            self.is_active = False
            self.save()

            return new_subscription
        return None


class MainTag(models.Model):
    """Модель для основных тегов (категорий тегов)."""

    name = models.CharField(
        max_length=50, unique=True, verbose_name="Название основного тега"
    )

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "Основной тег"
        verbose_name_plural = "Основные теги"
        ordering = ["name"]


class Tag(models.Model):
    """Модель для подтегов мероприятий."""

    name = models.CharField(max_length=50, unique=True, verbose_name="Название подтега")
    main_tag = models.ForeignKey(
        MainTag,
        on_delete=models.CASCADE,
        related_name="subtags",
        verbose_name="Основной тег",
        help_text="Основной тег, к которому относится этот подтег",
    )

    def __str__(self):
        return f"{self.main_tag.name} - {self.name}"

    class Meta:
        verbose_name = "Подтег"
        verbose_name_plural = "Подтеги"
        ordering = ["main_tag__name", "name"]


class Event(models.Model, VideoWatermarkMixin, ImageWatermarkMixin):
    """Модель для мероприятия."""

    STATUS_CHOICES = [
        ("on_moderation", "На модерации"),
        ("active", "Активно"),
        ("completed", "Завершено"),
        ("rejected", "Отклонено"),
    ]

    organizer = models.ForeignKey(
        User, on_delete=models.CASCADE, verbose_name="Организатор"
    )
    title = models.CharField(
        max_length=100, verbose_name="Название", help_text="Максимум 100 символов"
    )
    description = models.TextField(
        verbose_name="Описание",
        help_text="Лимит символов определяется пакетом мероприятия",
    )
    description_font_size = models.PositiveSmallIntegerField(
        choices=[
            (13, "13 px — стандартный размер"),
            (14, "14 px — немного крупнее"),
            (15, "15 px — крупнее"),
            (16, "16 px — большой"),
            (17, "17 px — ещё больше"),
            (18, "18 px — очень большой"),
            (19, "19 px — почти максимальный"),
            (20, "20 px — максимальный"),
        ],
        default=13,
        verbose_name="Размер текста по умолчанию",
        help_text=(
            "Стандартный размер новых абзацев. В редакторе можно назначить "
            "другой размер отдельному абзацу."
        ),
    )
    date_time = models.DateTimeField(
        verbose_name="Дата и время",
        help_text="Мероприятие должно быть не ранее чем через 24 часа от текущего момента",
    )
    VIDEO_PROCESSING_STATUS_CHOICES = (
        ("pending", "Ожидает обработки"),
        ("processing", "Обрабатывается"),
        ("completed", "Обработка завершена"),
        ("failed", "Ошибка обработки"),
    )

    video_processing_status = models.CharField(
        max_length=20,
        choices=VIDEO_PROCESSING_STATUS_CHOICES,
        default="pending",
        verbose_name="Статус обработки видео",
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="on_moderation",
        verbose_name="Статус",
    )
    refund_deadline_hours = models.PositiveIntegerField(
        default=24,  # По умолчанию 24 часа до начала мероприятия
        verbose_name="Срок возврата билетов (часы до начала)",
        help_text="Укажите, за сколько часов до начала мероприятия можно вернуть билет",
    )
    image = models.ImageField(
        upload_to="event_images/", verbose_name="Изображение", blank=True, null=True
    )

    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Категория",
    )
    format = models.ForeignKey(
        Format,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Формат",
    )
    tags = models.ManyToManyField(
        Tag,
        blank=True,
        verbose_name="Теги",
        help_text="Выберите до 5 тегов для мероприятия",
    )
    video_url = models.FileField(
        upload_to="event_videos/",
        blank=True,
        null=True,
        verbose_name="Видео (загрузить)",
        help_text="Максимальная длительность видео: 5 минут.",
        validators=[
            FileExtensionValidator(allowed_extensions=["mp4", "mov", "avi"]),
        ],
    )
    processed_video_url_hash = models.CharField(
        max_length=32,
        blank=True,
        null=True,
        verbose_name="Хэш обработанного видео мероприятия",
    )
    program_file = models.FileField(
        upload_to="event_programs/",
        blank=True,
        null=True,
        verbose_name="Программа (PDF)",
    )
    allow_booking_without_payment = models.BooleanField(
        default=False, verbose_name="Разрешить бронирование без оплаты"
    )
    allow_platform_requests = models.BooleanField(
        default=False,
        verbose_name="Разрешить заявки через платформу",
        help_text="Если включено, пользователи смогут оставить заявку с вопросами",
    )
    show_booking_button = models.BooleanField(
        default=True,
        verbose_name="Показывать кнопку «Оставить заявку на участие»",
        help_text="Если включено, на странице мероприятия будет отображаться кнопка подачи заявки на участие",
    )
    # Автоматическое закрытие продаж (в часах)
    auto_close_sales_hours = models.PositiveIntegerField(
        default=0,
        verbose_name="Закрыть продажи за (часов)",
        help_text="0 - не закрывать автоматически",
    )
    duration = models.CharField(
        max_length=5,
        blank=True,
        null=True,
        verbose_name="Длительность (ЧЧ:ММ)",
        help_text="Формат: ЧЧ:ММ (например, 02:30 для 2 часов 30 минут)",
    )

    @property
    def badge_text(self):
        """Текст бейджа на карточке в зависимости от типа пакета.
        basic → пусто, extended → ПАРТНЁР, priority → РЕКОМЕНДУЕМ."""
        if not self.package:
            return ""
        return {
            "extended": "ПАРТНЁР",
            "priority": "РЕКОМЕНДУЕМ",
        }.get(self.package.event_card_type, "")

    @property
    def badge_css_class(self):
        """CSS-класс бейджа: event-badge--partner / event-badge--recommended."""
        if not self.package:
            return ""
        return {
            "extended": "event-badge--partner",
            "priority": "event-badge--recommended",
        }.get(self.package.event_card_type, "")

    @property
    def badge_text_detail(self):
        """Текст бейджа на странице мероприятия.

        Бейдж «РЕКОМЕНДУЕМ» показываем только в карточках каталога,
        в деталях мероприятия он не нужен.
        """
        if self.package and self.package.event_card_type == "priority":
            return ""
        return self.badge_text

    @property
    def ends_at(self):
        """Вычисляет время окончания мероприятия на основе даты и длительности."""
        if not self.duration or not self.date_time:
            return self.date_time
        try:
            parts = self.duration.split(":")
            hours = int(parts[0])
            minutes = int(parts[1]) if len(parts) > 1 else 0
            return self.date_time + timezone.timedelta(hours=hours, minutes=minutes)
        except (ValueError, IndexError):
            return self.date_time

    commission_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=10.00,  # Ставим дефолтное значение
        verbose_name="Комиссия (%)",
    )

    @property
    def has_sold_tickets(self):
        """Проверяет, были ли когда-либо проданы билеты на мероприятии (включая возвращённые)."""
        return self.tickets.filter(
            orders__payment_status__in=["succeeded", "pending", "reserved", "refunded"]
        ).exists()

    @has_sold_tickets.setter
    def has_sold_tickets(self, value):
        """Сеттер для совместимости с существующим кодом."""
        pass  # Игнорируем, так как это вычисляемое свойство

    @property
    def has_all_tickets_sold(self):
        """Проверяет, проданы ли ВСЕ места на мероприятии.

        available_quantity — живой счётчик (декрементируется при покупке,
        восстанавливается при отмене/возврате), поэтому "все проданы"
        означает, что у каждого типа билетов счётчик достиг нуля.
        """
        tickets = list(self.tickets.all())
        if not tickets:
            return False
        return all(ticket.available_quantity == 0 for ticket in tickets)

    package = models.ForeignKey(
        EventPackage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Пакет мероприятия",
        help_text="Выберите пакет для мероприятия",
    )
    rejection_reason = models.TextField(
        blank=True,
        null=True,
        verbose_name="Причина отклонения",
        help_text="Причина, по которой мероприятие было отклонено модератором",
    )
    place_data = models.JSONField(
        verbose_name="Данные о местоположении",
        blank=True,
        null=True,
        help_text="Данные о местоположении в формате JSON (координаты, адрес, дополнительная информация)",
    )
    additional_adress = models.CharField(
        max_length=255,
        verbose_name="Дополнение к адресу",
        blank=True,
        null=True,
        default="",
    )
    address = models.CharField(
        max_length=255,
        verbose_name="Адрес",
        blank=True,
        null=True,
        default="",
    )
    city = models.CharField(max_length=100, default="", verbose_name="Город")
    district = models.CharField(max_length=100, blank=True, verbose_name="Район")
    metro = models.CharField(max_length=100, blank=True, verbose_name="Ближайшее метро")

    latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        default=None,
        verbose_name="Широта",
    )
    longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        null=True,
        blank=True,
        default=None,
        verbose_name="Широта",
    )
    requires_strict_moderation = models.BooleanField(
        default=False,
        verbose_name="Требует строгой модерации",
    )

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        # Сохраняем старые значения для проверки замены файлов — ОДИН запрос
        old_image = None
        old_video_url = None
        old_video_hash = None
        old_program_file = None

        if self.pk:
            old = Event.objects.only(
                "image",
                "video_url",
                "processed_video_url_hash",
                "program_file",
                "status",
                "date_time",
            ).get(pk=self.pk)
            old_image = old.image
            old_video_url = old.video_url
            old_video_hash = old.processed_video_url_hash
            old_program_file = old.program_file

            # Автоматически завершаем прошедшие мероприятия
            if (
                self.status == "active"
                and old.status == "active"
                and old.date_time < timezone.now()
            ):
                self.status = "completed"

        # Проверяем, было ли заменено видео ДО сохранения
        if self.pk and old_video_url != self.video_url and self.video_url:
            logger.info(
                "Event %s: Video changed! old=%s, new=%s",
                self.pk,
                old_video_url,
                self.video_url,
            )
            # Обнуляем хэш ДО сохранения, чтобы сигнал post_save увидел None и запустил задачу
            self.processed_video_url_hash = None

        super().save(*args, **kwargs)

        # Удаляем старые файлы ПОСЛЕ сохранения (чтобы не удалить новые)
        # НО не удаляем, если это внутренняя синхронизация (флаг _avoid_file_deletion)
        if self.pk and not getattr(self, "_avoid_file_deletion", False):
            # Удаляем старое видео, если оно заменено
            if old_video_url and (
                not self.video_url or old_video_url != self.video_url
            ):
                self.delete_old_video_file(old_video_url, old_video_hash)

            # Удаляем старое изображение, если оно заменено
            if old_image != self.image and old_image:
                if not self.image or old_image != self.image:
                    self.delete_old_file(old_image)

            # Удаляем старую программу, если она заменена
            if old_program_file != self.program_file and old_program_file:
                if not self.program_file or old_program_file != self.program_file:
                    self.delete_old_file(old_program_file)

        # Если есть данные о местоположении в отдельных полях, обновляем place_data
        if hasattr(self, "_place_data_updated"):
            # Преобразуем в словарь, если это строка
            place_data = {}
            if isinstance(self.place_data, str):
                try:
                    import json

                    place_data = json.loads(self.place_data)
                except json.JSONDecodeError:
                    place_data = {}
            elif isinstance(self.place_data, dict):
                place_data = self.place_data.copy()

            # Синхронизируем адрес и координаты: пустые значения удаляются из place_data
            for field in ("address", "latitude", "longitude"):
                value = getattr(self, field, None)
                if value in (None, ""):
                    place_data.pop(field, None)
                else:
                    place_data[field] = (
                        float(value) if field in ("latitude", "longitude") else value
                    )

            self.place_data = place_data

    def get_refund_deadline(self):
        """
        Возвращает крайний срок возврата билета.
        """
        return self.date_time - timezone.timedelta(hours=self.refund_deadline_hours)

    @property
    def primary_image_url(self):
        """
        Возвращает URL основного фото. Если нет — возвращает заглушку.
        """
        primary = self.primary_image
        if primary:
            return primary.image_url or "/media/icon/logo.svg"
        if self.image_url:
            return self.image_url
        return "/media/icon/logo.svg"

    @property
    def has_real_image(self):
        """Возвращает True, если есть реальное фото (не заглушка)."""
        primary = self.primary_image
        if primary and primary.image_url:
            return True
        return bool(self.image_url)

    @property
    def image_url(self):
        """URL поля image или пустая строка, если файл отсутствует."""
        if not self.image or not self.image.name:
            return ""
        try:
            return self.image.url
        except (ValueError, OSError):
            return ""

    @property
    def primary_image(self):
        """
        Возвращает EventImage с is_primary=True, если есть, иначе None.
        Также проверяет Event.image для обратной совместимости.

        Если изображения были загружены через prefetch_related("images"),
        используется кэш, чтобы не делать лишний запрос на каждое обращение.
        """
        if not self.pk:
            return None

        cached = getattr(self, "_prefetched_objects_cache", {}).get("images")
        if cached is not None:
            for image in cached:
                if image.is_primary:
                    return image
            return None

        try:
            primary = self.images.filter(is_primary=True).first()
            if primary:
                return primary
        except Exception:
            pass
        return None

    def set_primary_from_event_images(self):
        """
        Синхронизирует Event.image с EventImage.is_primary=True.
        Вызывать после сохранения EventImage записей.
        """
        if not self.pk:
            return
        primary = self.images.filter(is_primary=True).first()
        if primary:
            if not self.image or self.image.name != primary.image.name:
                self.image = primary.image
                # Устанавливаем флаг, чтобы save() не удалял старые файлы при синхронизации
                self._avoid_file_deletion = True
                self.save(update_fields=["image"])
                del self._avoid_file_deletion

    def delete_old_file(self, old_file):
        """
        Удаляет старый файл по пути.
        Args:
            old_file: старый файл (FileField/ImageField) или путь к нему.
        """
        import logging
        from django.conf import settings

        logger = logging.getLogger(__name__)

        if not old_file:
            return

        logger.info(f"delete_old_file: удаляем старый файл {old_file}")

        # Сначала пробуем удалить из S3 если включено облако
        if getattr(settings, "USE_YANDEX_CLOUD", False):
            try:
                from storages.backends.s3boto3 import S3Boto3Storage

                file_name = str(old_file)
                logger.info(f"delete_old_file: удаляем из облака {file_name}")

                # Создаём экземпляр хранилища S3
                s3_storage = S3Boto3Storage(
                    bucket_name=settings.AWS_STORAGE_BUCKET_NAME,
                    endpoint_url=settings.AWS_S3_ENDPOINT_URL,
                    access_key=settings.AWS_ACCESS_KEY_ID,
                    secret_key=settings.AWS_SECRET_ACCESS_KEY,
                    region_name=settings.AWS_S3_REGION_NAME,
                )

                if s3_storage.exists(file_name):
                    logger.info(
                        f"delete_old_file: файл {file_name} существует в облаке, удаляем"
                    )
                    s3_storage.delete(file_name)
                    logger.info(f"delete_old_file: файл {file_name} удалён из облака")
                else:
                    logger.warning(
                        f"delete_old_file: файл {file_name} не найден в облаке"
                    )
            except Exception as e:
                logger.error(
                    f"delete_old_file: ошибка удаления из облака: {e}", exc_info=True
                )

        # Затем пробуем удалить локальный файл
        try:
            file_path = old_file.path if hasattr(old_file, "path") else str(old_file)
            if os.path.exists(file_path):
                os.remove(file_path)
                logger.info(f"delete_old_file: локальный файл {file_path} удалён")
        except NotImplementedError:
            logger.info(
                f"delete_old_file: storage не поддерживает path (облачное хранилище)"
            )
        except Exception as e:
            logger.error(
                f"delete_old_file: ошибка при работе с локальным файлом: {e}",
                exc_info=True,
            )

    def delete_old_video_file(self, old_video, old_hash):
        """
        Удаляет старый видеофайл и обнуляет хэш.
        Args:
            old_video: старый видеофайл (FileField) или путь к нему.
            old_hash: хэш старого видео.
        """
        self.delete_old_file(old_video)
        # Обнуляем хэш, если это поле текущей модели
        if hasattr(self, "processed_video_url_hash"):
            self.processed_video_url_hash = None
            # Сохраняем только хэш, не затрагивая другие поля
            Event.objects.filter(pk=self.pk).update(processed_video_url_hash=None)

    def delete(self, *args, **kwargs):
        """Удаляет все связанные файлы при удалении мероприятия."""
        # Удаляем файлы основного изображения, видео и программы
        self.delete_file_field("image")
        self.delete_file_field("video_url")
        self.delete_file_field("program_file")

        # Удаляем файлы дополнительных фотографий
        # Нужно сделать это ДО удаления мероприятия, так как CASCADE удалит записи из БД
        from .models import EventImage

        for event_image in EventImage.objects.filter(event=self):
            event_image.delete_file_field("image")

        super().delete(*args, **kwargs)

    class Meta:
        verbose_name = "Мероприятие"
        verbose_name_plural = "Мероприятия"
        ordering = ["-date_time"]

    @property
    def get_place_address(self):
        """Возвращает адрес места проведения для админки"""
        if self.place_data and "address" in self.place_data:
            return self.place_data["address"]
        return "Не указано"


class Ticket(models.Model):
    """Модель для типа билета (VIP, Стандарт)."""

    TICKET_COLORS = [
        ("#4A7CF7", "Синий"),
        ("#FF6B6B", "Красный"),
        ("#51CF66", "Зелёный"),
        ("#FFD43B", "Жёлтый"),
        ("#FF8348", "Оранжевый"),
        ("#845EF7", "Фиолетовый"),
        ("#20C997", "Бирюзовый"),
        ("#F06595", "Розовый"),
        ("#339AF0", "Голубой"),
        ("#F783AC", "Малиновый"),
    ]

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="tickets",
        verbose_name="Мероприятие",
    )
    name = models.CharField(max_length=50, verbose_name="Название билета")
    color = models.CharField(
        max_length=7,
        default="",
        verbose_name="Цвет билета",
        help_text="Цвет отображается на странице покупки билета",
    )
    price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Цена")
    available_quantity = models.PositiveIntegerField(verbose_name="Количество мест")
    ticket_description = models.TextField(
        blank=False,
        verbose_name="Описание билета",
        default="",
        max_length=100,
    )
    is_per_person = models.BooleanField(
        default=False,
        verbose_name="Цена за человека",
        help_text="Отметьте для групповых билетов (от 5 чел.) — цена будет отображаться как 'руб/чел'",
    )
    min_quantity = models.PositiveIntegerField(
        default=1,
        verbose_name="Мин. количество для покупки",
        help_text="Минимальное количество билетов, которое можно купить за один раз (1 = без ограничений)",
    )

    def __str__(self):
        return f"{self.name} ({self.event.title})"

    def get_random_color(self):
        """Возвращает случайный цвет из палитры."""
        import random

        return random.choice(self.TICKET_COLORS)[0]

    def is_available(self, quantity=1):
        """Проверяет, доступно ли указанное количество билетов для покупки."""
        from django.db import transaction

        # Проверяем, что количество не меньше минимального
        if quantity < self.min_quantity:
            return False

        try:
            # Используем распределенную блокировку, если доступно
            if REDIS_AVAILABLE:
                with get_lock(self.pk, use_redis=True):
                    return self._check_availability(quantity)
            else:
                # Локальная блокировка через транзакции и SELECT FOR UPDATE
                with transaction.atomic():
                    ticket = (
                        Ticket.objects.select_for_update().filter(pk=self.pk).first()
                    )
                    if ticket is None:
                        return False
                    available = ticket._check_availability(quantity)
                    logger.debug(
                        "Checking availability for ticket %s: available_quantity=%s, quantity=%s, available=%s",
                        ticket.id,
                        ticket.available_quantity,
                        quantity,
                        available,
                    )
                    return available
        except Ticket.DoesNotExist:
            return False

    def _check_availability(self, quantity):
        """Внутренний метод для проверки доступности с уже заблокированным билетом."""
        # Проверяем, не закрыты ли продажи для мероприятия
        if self.event.auto_close_sales_hours > 0:
            close_time = self.event.date_time - timezone.timedelta(
                hours=self.event.auto_close_sales_hours
            )
            if timezone.now() >= close_time:
                logger.warning(
                    "Sales closed for event %s (auto_close_sales_hours=%s)",
                    self.event.id,
                    self.event.auto_close_sales_hours,
                )
                return False

        # available_quantity — живой счётчик: уменьшается при покупке
        # (reserve_tickets / bulk_reserve_tickets) и восстанавливается
        # при отмене/возврате. Поэтому сравниваем напрямую, БЕЗ вычитания
        # проданного из заказов (иначе двойной учёт — продажи останавливаются
        # на половине мест).
        available = self.available_quantity >= quantity
        logger.debug(
            "Ticket %s: available_quantity=%s, quantity=%s, result=%s",
            self.id,
            self.available_quantity,
            quantity,
            available,
        )
        return available

    def get_available_count(self):
        """Возвращает количество доступных билетов данного типа (без блокировки)."""
        # available_quantity — живой счётчик (см. _check_availability)
        return max(0, self.available_quantity)

    class Meta:
        verbose_name = "Билет"
        verbose_name_plural = "Билеты"


class RobokassaPayment(models.Model):
    """Payment attempt at Robokassa; its database ID is the Robokassa InvId."""

    STATUS_CHOICES = [
        ("pending", "Ожидает оплаты"),
        ("succeeded", "Оплачено"),
        ("canceled", "Отменено"),
    ]

    orders = models.ManyToManyField(
        "Order",
        related_name="robokassa_payments",
        blank=True,
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="pending",
    )
    notification_data = models.JSONField(null=True, blank=True)
    receipt_data = models.JSONField(null=True, blank=True)
    operation_key = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class RobokassaRefund(models.Model):
    STATUS_CHOICES = [
        ("requesting", "Отправляется"),
        ("processing", "В обработке"),
        ("succeeded", "Возвращён"),
        ("canceled", "Отменён"),
        ("failed", "Ошибка"),
        ("unknown", "Статус неизвестен"),
    ]

    order = models.ForeignKey(
        "Order",
        on_delete=models.CASCADE,
        related_name="robokassa_refunds",
    )
    orders = models.ManyToManyField(
        "Order",
        related_name="robokassa_refund_batches",
        blank=True,
    )
    order_ticket = models.ForeignKey(
        "OrderTicket",
        on_delete=models.CASCADE,
        related_name="robokassa_refunds",
        null=True,
        blank=True,
    )
    request_id = models.CharField(max_length=64, null=True, blank=True, unique=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES)
    response_data = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class Order(models.Model):
    """Модель для заказа (покупки)."""

    ticket = models.ForeignKey(
        Ticket, on_delete=models.CASCADE, related_name="orders", verbose_name="Билет"
    )
    participant_data = models.JSONField(
        verbose_name="Данные участника"
    )  # Хранит имя, email и т.д.
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    total_price = models.DecimalField(
        max_digits=10, decimal_places=2, verbose_name="Общая стоимость"
    )
    quantity = models.PositiveIntegerField(default=1, verbose_name="Количество билетов")
    attended = models.BooleanField(default=False, verbose_name="Посетил мероприятие")
    is_paid = models.BooleanField(default=False, verbose_name="Оплачен")
    payment_deadline = models.DateTimeField(
        null=True, blank=True, verbose_name="Срок оплаты"
    )
    reminder_48_sent = models.BooleanField(
        default=False, verbose_name="Отправлено напоминание за 48 часов"
    )
    reminder_24_sent = models.BooleanField(
        default=False, verbose_name="Отправлено напоминание за 24 часа"
    )
    payment_id = models.CharField(
        max_length=255, null=True, blank=True, verbose_name="Идентификатор платежа"
    )
    email_sent = models.BooleanField(default=False, verbose_name="Письмо отправлено")
    platform_commission = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0.00,
        verbose_name="Комиссия платформы",
        help_text="Сумма комиссии платформы, удержанная с этого заказа",
    )

    # === Снапшот данных принципала (организатора) для чека по агентской схеме ===
    # Фиксируем на момент оплаты: партнёр мог позже сменить ИНН/название,
    # а чек должен содержать данные, актуальные на дату продажи.
    principal_name = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        verbose_name="Принципал (наименование)",
        help_text="Название организации-принципала на момент продажи",
    )
    principal_inn = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        verbose_name="ИНН принципала",
    )
    principal_registration_type = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        choices=[
            ("physical", "Физическое лицо"),
            ("legal", "Юридическое лицо"),
            ("ip", "ИП"),
            ("self_employed", "Самозанятый"),
        ],
        verbose_name="Юр. статус принципала",
    )

    # === Фискализация (Атол Онлайн) ===
    fiscal_receipt_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        verbose_name="UUID фискального документа в Атоле",
    )
    fiscal_receipt_status = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        choices=[
            ("pending", "Ожидает фискализации"),
            ("succeeded", "Чек пробит"),
            ("failed", "Ошибка фискализации"),
        ],
        verbose_name="Статус фискализации",
    )
    fiscal_receipt_error = models.TextField(
        null=True,
        blank=True,
        verbose_name="Ошибка фискализации",
    )
    fiscal_data = models.JSONField(
        null=True,
        blank=True,
        verbose_name="Снимок payload чека, отправленного в кассу",
    )

    def snapshot_principal_data(self):
        """
        Заполняет снапшот данных принципала (организатора) для чека
        по агентской схеме: наименование, ИНН, юр. статус.
        """
        from django.apps import apps

        PartnerProfile = apps.get_model("partner_app", "PartnerProfile")
        profile = PartnerProfile.objects.filter(user=self.ticket.event.partner).first()
        if not profile:
            return
        self.principal_name = profile.company_name or profile.short_name or ""
        self.principal_inn = profile.inn or ""
        self.principal_registration_type = profile.registration_type or ""

    # Статус платежа
    PAYMENT_STATUS_CHOICES = [
        ("pending", "Ожидает оплаты"),
        ("succeeded", "Оплачено"),
        ("canceled", "Отменено"),
        ("refunded", "Возврат"),
        ("reserved", "Забронировано"),
    ]
    payment_status = models.CharField(
        max_length=20,
        choices=PAYMENT_STATUS_CHOICES,
        default="pending",
        verbose_name="Статус платежа",
    )

    # Тип покупки
    PURCHASE_TYPE_CHOICES = [
        ("paid_ticket", "Платный билет"),
        ("free_registration", "Бесплатная регистрация"),
        ("platform_request", "Заявка через платформу"),
    ]
    purchase_type = models.CharField(
        max_length=20,
        choices=PURCHASE_TYPE_CHOICES,
        default="paid_ticket",
        verbose_name="Тип покупки",
    )

    def save(self, *args, **kwargs):
        # Логирование изменения статуса платежа
        if self.pk:
            try:
                original = Order.objects.only("payment_status").get(pk=self.pk)
                if original.payment_status != self.payment_status:
                    admin_users = CustomUser.objects.filter(is_superuser=True)
                    for admin in admin_users:
                        logger.warning(
                            "Order #%s status changed: %s -> %s",
                            self.id,
                            original.payment_status,
                            self.payment_status,
                        )
            except Order.DoesNotExist:
                pass  # Новый заказ — пропускаем

        super().save(*args, **kwargs)

    def generate_qr_data(self, base_url=None):
        """
        Генерирует данные QR-кода "на лету" без сохранения в БД.
        Возвращает список словарей с base64-encoded изображениями QR-кодов.
        """
        import base64
        import io
        import qrcode
        from django.conf import settings

        # Определяем базовый URL
        if not base_url:
            base_url = getattr(settings, "SITE_URL", "https://bizafisha.ru")

        # Убираем trailing slash если есть
        base_url = base_url.rstrip("/")

        qr_items = []
        for i in range(self.quantity):
            ticket_number = i + 1
            qr_text_data = (
                f"{base_url}/check-ticket/{self.id}/?ticket_number={ticket_number}"
            )

            qr = qrcode.QRCode(
                version=1,
                error_correction=qrcode.constants.ERROR_CORRECT_L,
                box_size=10,
                border=4,
            )
            qr.add_data(qr_text_data)
            qr.make(fit=True)

            img = qr.make_image(fill_color="black", back_color="white")

            buffer = io.BytesIO()
            img.save(buffer, format="PNG")
            buffer.seek(0)
            qr_base64 = base64.b64encode(buffer.read()).decode("utf-8")

            qr_items.append(
                {
                    "ticket_number": ticket_number,
                    "qr_text": qr_text_data,
                    "qr_base64": qr_base64,
                }
            )

        return qr_items

    # Поля для хранения UTM-меток
    utm_source = models.CharField(
        max_length=100, blank=True, null=True, verbose_name="UTM Source"
    )
    utm_medium = models.CharField(
        max_length=100, blank=True, null=True, verbose_name="UTM Medium"
    )
    utm_campaign = models.CharField(
        max_length=100, blank=True, null=True, verbose_name="UTM Campaign"
    )
    utm_term = models.CharField(
        max_length=100, blank=True, null=True, verbose_name="UTM Term"
    )
    utm_content = models.CharField(
        max_length=100, blank=True, null=True, verbose_name="UTM Content"
    )

    def __str__(self):
        return f"Заказ #{self.id} - {self.ticket.name}"

    class Meta:
        verbose_name = "Заказ"
        verbose_name_plural = "Заказы"
        indexes = [
            GinIndex(fields=["participant_data"], name="order_participant_data_gin"),
        ]


class LegacyYooKassaPaymentData(models.Model):
    """Архив старых реквизитов YooKassa, сохранённых до перехода на Robokassa."""

    order_id = models.PositiveBigIntegerField(unique=True)
    payment_id = models.CharField(max_length=255, blank=True, null=True)
    payment_data = models.JSONField(blank=True, null=True)
    archived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Архивные данные платежа YooKassa"
        verbose_name_plural = "Архивные данные платежей YooKassa"


class OrderTicket(models.Model):
    """Модель для отдельного билета в заказе."""

    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="tickets", verbose_name="Заказ"
    )
    ticket_number = models.PositiveIntegerField(default=1, verbose_name="Номер билета")
    attended = models.BooleanField(default=False, verbose_name="Посетил мероприятие")
    is_refunded = models.BooleanField(default=False, verbose_name="Возвращён")

    @property
    def purchase_unit_price(self):
        return (self.order.total_price / self.order.quantity).quantize(
            Decimal("0.01")
        )

    def __str__(self):
        return f"Заказ #{self.order.id} — Билет #{self.ticket_number}"

    class Meta:
        verbose_name = "Билет заказа"
        verbose_name_plural = "Билеты заказов"
        ordering = ["ticket_number"]


class PayoutDetails(models.Model):
    """Модель для хранения реквизитов партнёра."""

    BANK_CHOICES = [
        ("sberbank", "Сбербанк"),
        ("tinkoff", "Тинькофф"),
        ("vtb", "ВТБ"),
        ("alfabank", "Альфа-Банк"),
        ("other", "Другой банк"),
    ]

    partner = models.ForeignKey(User, on_delete=models.CASCADE, verbose_name="Партнёр")
    bank_name = models.CharField(
        max_length=100, choices=BANK_CHOICES, verbose_name="Банк"
    )
    account_number = models.CharField(max_length=50, verbose_name="Номер счёта/карты")
    account_holder = models.CharField(max_length=255, verbose_name="Владелец счёта")
    bik = models.CharField(
        max_length=9, blank=True, null=True, verbose_name="БИК банка"
    )
    is_default = models.BooleanField(default=False, verbose_name="Основные реквизиты")

    def __str__(self):
        return (
            f"Реквизиты {self.partner.get_full_name()} - {self.get_bank_name_display()}"
        )

    class Meta:
        verbose_name = "Реквизиты для выплаты"
        verbose_name_plural = "Реквизиты для выплат"


class PayoutRequest(models.Model):
    """Модель для запроса выплаты партнером."""

    STATUS_CHOICES = [
        ("pending", "Ожидает"),
        ("processing", "В обработке"),
        ("paid", "Выплачено"),
        ("rejected", "Отклонено"),
    ]

    organizer = models.ForeignKey(
        User, on_delete=models.CASCADE, verbose_name="Партнёр"
    )
    amount = models.DecimalField(
        max_digits=10, decimal_places=2, verbose_name="Сумма к выплате"
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="processing"
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    payment_details = models.ForeignKey(
        PayoutDetails, on_delete=models.SET_NULL, null=True, verbose_name="Реквизиты"
    )
    comment = models.TextField(
        blank=True, null=True, verbose_name="Комментарий партнёра"
    )
    rejection_comment = models.TextField(
        blank=True, null=True, verbose_name="Комментарий администратора при отклонении"
    )
    balance_at_request = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="Баланс партнёра на момент запроса",
    )

    def __str__(self):
        return f"Запрос #{self.id} - {self.get_status_display()}"

    class Meta:
        verbose_name = "Запрос на выплату"
        verbose_name_plural = "Запросы на выплату"


class SupportTicket(models.Model):
    TICKET_TYPE_CHOICES = [
        ("participant", "Чат с участниками"),
        ("support", "Техническая поддержка"),
    ]

    STATUS_CHOICES = [
        ("new", "Новое"),
        ("in_progress", "В работе"),
        ("closed", "Закрыто"),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    subject = models.CharField(max_length=255, verbose_name="Тема")
    ticket_type = models.CharField(
        max_length=20,
        choices=TICKET_TYPE_CHOICES,
        default="support",
        verbose_name="Тип тикета",
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="new")
    created_at = models.DateTimeField(auto_now_add=True)
    event = models.ForeignKey(
        Event,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Связанное мероприятие",
        help_text="Мероприятие, к которому относится обращение",
    )

    def __str__(self):
        return f"Тикет #{self.id} - {self.subject}"

    # Это свойство поможет нам легко получить все сообщения чата
    @property
    def messages(self):
        return self.supportmessage_set.all().order_by("created_at")


class SupportAttachment(models.Model):
    """
    Модель для вложений в сообщениях поддержки.
    """

    # Только эти расширения отображаются в чате миниатюрами.
    IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}

    message = models.ForeignKey(
        "SupportMessage", on_delete=models.CASCADE, related_name="attachments"
    )
    file = models.FileField(upload_to="support_attachments/", verbose_name="Файл")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Вложение для сообщения #{self.message.id}"

    @property
    def filename(self):
        """Имя файла без пути относительно MEDIA_ROOT."""
        return os.path.basename(self.file.name)

    @property
    def is_image(self):
        """Показывать ли вложение как изображение в ленте чата."""
        return os.path.splitext(self.file.name)[1].lower() in self.IMAGE_EXTENSIONS


class SupportMessage(models.Model):
    """
    Модель для одного сообщения в чате поддержки.
    """

    ticket = models.ForeignKey(
        SupportTicket, on_delete=models.CASCADE, related_name="messages"
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE)  # Кто отправил сообщение
    is_from_user = models.BooleanField(
        default=True
    )  # True - Пользователь, False - Модератор
    text = models.TextField(verbose_name="Текст сообщения")
    is_read = models.BooleanField(
        default=False, verbose_name="Прочитано", db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Сообщение к тикету #{self.ticket.id}"

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = "Сообщение поддержки"
        verbose_name_plural = "Сообщения поддержки"


class EmailVerificationCode(models.Model):
    """
    Модель для хранения кодов подтверждения почты.
    """

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, verbose_name="Пользователь"
    )
    email = models.EmailField(verbose_name="Адрес электронной почты", default="")
    code = models.CharField(max_length=5, verbose_name="Код подтверждения")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    is_used = models.BooleanField(default=False, verbose_name="Использован")
    # Срок действия кода из письма (по умолчанию задают константы
    # VERIFICATION_CODE_TTL_MINUTES / UNVERIFIED_ACCOUNT_TTL_MINUTES).
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Срок действия кода",
    )

    def __str__(self):
        return f"Код подтверждения для {self.user.email}"

    # Сколько минут живёт код из письма
    CODE_TTL_MINUTES = 15

    @classmethod
    def generate_code(cls):
        """Генерирует случайный 5-значный цифровой код."""
        import secrets

        return "".join(secrets.choice("0123456789") for _ in range(5))

    @classmethod
    def create_for_user(cls, user, email):
        """Создаёт новый активный код, предварительно отменяя все прежние."""
        cls.objects.filter(user=user).update(is_used=True)
        return cls.objects.create(
            user=user,
            email=email,
            code=cls.generate_code(),
            expires_at=timezone.now()
            + timezone.timedelta(minutes=cls.CODE_TTL_MINUTES),
        )

    def is_expired(self):
        """Код истёк, если его срок действия наступил и он не подтверждён."""
        if self.is_used:
            return True
        return self.expires_at is not None and timezone.now() > self.expires_at

    class Meta:
        verbose_name = "Код подтверждения почты"
        verbose_name_plural = "Коды подтверждения почты"


class EventImage(VideoWatermarkMixin, ImageWatermarkMixin, models.Model):
    """
    Модель для хранения фотографий мероприятий.
    """

    event = models.ForeignKey(
        "Event",
        on_delete=models.CASCADE,
        related_name="images",
        verbose_name="Мероприятие",
    )

    image = models.ImageField(
        upload_to="event_images/", verbose_name="Фото мероприятия"
    )

    is_primary = models.BooleanField(
        default=False,
        verbose_name="Основное фото",
        help_text="Отметьте, если это главное фото мероприятия",
    )

    def __str__(self):
        return f"Фото для мероприятия: {self.event.title}"

    @property
    def image_url(self):
        """
        URL фото мероприятия или пустая строка, если файл отсутствует.

        В БД могут остаться записи EventImage без файла, а обращение к
        image.url в таком случае выбрасывает ValueError.
        """
        if not self.image or not self.image.name:
            return ""
        try:
            return self.image.url
        except (ValueError, OSError):
            return ""

    def save(self, *args, **kwargs):
        # Обработка водяного знака теперь выполняется на уровне хранилища
        # (YandexImageProcessingStorage или локальная обработка)
        # Не нужно добавлять водяной знак здесь
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        """Удаляет файл изображения при удалении записи."""
        self.delete_file_field("image")
        super().delete(*args, **kwargs)

    class Meta:
        verbose_name = "Фото мероприятия"
        verbose_name_plural = "Фото мероприятий"


class EventBookingRequest(models.Model):
    """Заявка на участие в мероприятии, отправленная с сайта.

    Устроена так же, как заявка на площадку (venues.BookingRequest):
    посетитель заполняет контакты, заявка сохраняется в БД и уходит
    организатору мероприятия на e-mail.
    """

    STATUS_CHOICES = [
        ("new", "Новая"),
        ("in_work", "В работе"),
        ("closed", "Закрыта"),
    ]

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="booking_requests",
        verbose_name="Мероприятие",
    )

    # Аккаунт, с которого отправлена заявка (если пользователь авторизован)
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="event_booking_requests",
        verbose_name="Пользователь",
    )
    # Ключ сессии — чтобы понимать, откуда пришла заявка у анонима
    session_key = models.CharField(
        max_length=40, blank=True, default="", verbose_name="Ключ сессии"
    )

    name = models.CharField(max_length=50, verbose_name="Имя")
    phone = models.CharField(max_length=30, verbose_name="Телефон")
    email = models.EmailField(verbose_name="E-mail")

    participants_count = models.PositiveIntegerField(
        default=1, verbose_name="Количество участников"
    )
    comment = models.TextField(blank=True, verbose_name="Комментарий")

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="new", verbose_name="Статус"
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата заявки")

    def __str__(self):
        return f"Заявка на «{self.event.title}» от {self.name}"

    class Meta:
        verbose_name = "Заявка на мероприятие"
        verbose_name_plural = "Заявки на мероприятия"
        ordering = ["-created_at"]


class LegalDocument(models.Model):
    """Текст юридической страницы сайта, редактируемый из админки.

    Набор страниц фиксирован: slug подключён к URL в core/views.py, новые
    записи создаёт миграция 0044, администратор правит только title и content.
    content хранит HTML тела документа (<h2>, <p>, <ul> ...) без обёртки
    страницы — шаблон сам добавляет вёрстку, стили и заголовки документа.
    """

    PRIVACY_POLICY = "privacy-policy"
    PERSONAL_DATA_CONSENT = "personal-data-consent"
    MAILING_CONSENT = "mailing-consent"
    OFFER_PARTICIPANT = "offer-participant"
    OFFER_ORGANIZER = "offer-organizer"
    OFFER_VENUE = "offer-venue"

    # slug -> имя URL страницы, чтобы из админки можно было её открыть
    PAGE_URL_NAMES = {
        PRIVACY_POLICY: "privacy_policy",
        PERSONAL_DATA_CONSENT: "personal_data_consent_view",
        MAILING_CONSENT: "mailing_consent_view",
        OFFER_PARTICIPANT: "offer",
        OFFER_ORGANIZER: "offer",
        OFFER_VENUE: "offer",
    }

    slug = models.SlugField("Код страницы", max_length=50, unique=True)
    title = models.CharField(
        "Название",
        max_length=200,
        help_text="Видно только в админке — на сайте заголовок задаёт шаблон",
    )
    content = models.TextField("Текст страницы (HTML)", blank=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Юридическая страница"
        verbose_name_plural = "Юридические страницы"
        ordering = ("title",)

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        url_name = self.PAGE_URL_NAMES.get(self.slug)
        return reverse(url_name) if url_name else ""


class PartnerAgreement(models.Model):
    """Договор для партнёров — файл, загружаемый через админку."""

    file = models.FileField(
        upload_to="partner_agreements/",
        verbose_name="Файл договора",
        help_text="DOCX или PDF, не более 10 МБ",
        validators=[
            FileExtensionValidator(allowed_extensions=("docx", "pdf")),
            validate_partner_agreement_size,
        ],
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name="Активен",
        help_text="Если снят — ссылка скачивания скрыта в ЛК партнёра",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Дата загрузки",
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Дата обновления",
    )

    class Meta:
        verbose_name = "Договор для партнёров"
        verbose_name_plural = "Договоры для партнёров"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Договор для партнёров ({self.file.name})"

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        saves_file = (
            update_fields is None
            or "file" in update_fields
            or self._meta.get_field("file").attname in update_fields
        )
        old_file_name = None
        if self.pk:
            old_file_name = (
                type(self)
                .objects.filter(pk=self.pk)
                .values_list("file", flat=True)
                .first()
            )

        super().save(*args, **kwargs)

        if saves_file and old_file_name and old_file_name != self.file.name:
            self.file.storage.delete(old_file_name)

    def delete(self, *args, **kwargs):
        # Удаляем файл из хранилища вместе с записью в БД
        if self.file:
            self.file.delete(save=False)
        super().delete(*args, **kwargs)


class FAQCategory(models.Model):
    """Категория FAQ — например, «Вопросы для участников»."""

    name = models.CharField(
        max_length=200,
        verbose_name="Название категории",
    )
    icon = models.FileField(
        upload_to="faq/icons/",
        blank=True,
        verbose_name="Иконка",
        help_text="Загрузите SVG, PNG, JPG или WebP, не более 2 МБ.",
        validators=[
            FileExtensionValidator(
                allowed_extensions=("svg", "png", "jpg", "jpeg", "webp")
            ),
            validate_faq_icon_size,
        ],
    )
    order = models.PositiveIntegerField(
        default=0,
        verbose_name="Порядок отображения",
    )

    class Meta:
        verbose_name = "Категория FAQ"
        verbose_name_plural = "Категории FAQ"
        ordering = ["order", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        saves_icon = (
            update_fields is None
            or "icon" in update_fields
            or self._meta.get_field("icon").attname in update_fields
        )
        old_icon_name = None
        if self.pk:
            old_icon_name = (
                type(self)
                .objects.filter(pk=self.pk)
                .values_list("icon", flat=True)
                .first()
            )

        super().save(*args, **kwargs)

        if saves_icon and old_icon_name and old_icon_name != self.icon.name:
            self.icon.storage.delete(old_icon_name)

    def delete(self, *args, **kwargs):
        if self.icon:
            self.icon.delete(save=False)
        super().delete(*args, **kwargs)


class FAQItem(models.Model):
    """Один вопрос-ответ внутри категории FAQ."""

    category = models.ForeignKey(
        FAQCategory,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name="Категория",
    )
    question = models.CharField(
        max_length=500,
        verbose_name="Вопрос",
    )
    answer = models.TextField(
        verbose_name="Ответ",
    )
    order = models.PositiveIntegerField(
        default=0,
        verbose_name="Порядок в категории",
    )
    is_active = models.BooleanField(
        default=True,
        verbose_name="Активен",
    )

    class Meta:
        verbose_name = "Вопрос FAQ"
        verbose_name_plural = "Вопросы FAQ"
        ordering = ["category__order", "order"]

    def __str__(self):
        return self.question
