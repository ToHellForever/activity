from dotenv import load_dotenv
import os

from pathlib import Path

load_dotenv()
# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent
# encoding='utf-8-sig' автоматически убирает BOM, если файл сохранён в UTF-8 with BOM
load_dotenv(os.path.join(BASE_DIR, ".env"), encoding="utf-8-sig")
# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.0/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv("SECRET_KEY", "")
YANDEX_MAPS_API_KEY = os.getenv("YANDEX_MAPS_API_KEY")
# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv("DEBUG_MODE", "False").lower() in ("1", "true", "yes")

ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
    "201.51.30.31",
    "bizafisha.ru",
    "biznesafisha.ru",
    "бизафиша.рф",
    "бизнесафиша.рф",
    # Punycode-версии кириллических доменов — браузер присылает Host в ASCII
    "xn--80aabyec7f7a.xn--p1ai",
    "xn--80aabqjfd1bzb5a9b.xn--p1ai",
]
CSRF_TRUSTED_ORIGINS = [
    "http://localhost",
    "http://127.0.0.1",
    "http://201.51.30.31",
    "https://201.51.30.31",
    "https://bizafisha.ru",
    "https://biznesafisha.ru",
    "https://бизафиша.рф",
    "https://бизнесафиша.рф",
    "http://bizafisha.ru",
    "http://biznesafisha.ru",
    "http://бизафиша.рф",
    "http://бизнесафиша.рф",
    # Punycode-версии кириллических доменов
    "https://xn--80aabyec7f7a.xn--p1ai",
    "https://xn--80aabqjfd1bzb5a9b.xn--p1ai",
    "http://xn--80aabyec7f7a.xn--p1ai",
    "http://xn--80aabqjfd1bzb5a9b.xn--p1ai",
]
if not DEBUG:
    CSRF_TRUSTED_ORIGINS = [
        origin for origin in CSRF_TRUSTED_ORIGINS if origin.startswith("https://")
    ]
# URL сайта для генерации QR-кодов
SITE_URL = os.getenv("SITE_URL", "https://bizafisha.ru")

# Nginx/reverse proxy сообщает Django исходную схему запроса.
# Это позволяет sitemap.xml и canonical URL использовать HTTPS в production.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Application definition

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sitemaps",
    "django.contrib.postgres",
    "taggit",
    "visitor_app",
    "partner_app",
    "venues",
    "core",
    "payment",
    "storages",
    "imagekit",
    "django_celery_beat",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "activity.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.admin_quick_links",
                "core.context_processors.unread_badges",
                "core.context_processors.favorite_event_ids",
            ],
        },
    },
]

WSGI_APPLICATION = "activity.wsgi.application"

# Database
# https://docs.djangoproject.com/en/6.0/ref/settings/#databases

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME", "activity_db"),
        "USER": os.getenv("DB_USER", "postgres"),
        "PASSWORD": os.getenv("DB_PASSWORD"),
        "HOST": os.getenv("DB_HOST", "localhost"),
        "PORT": os.getenv("DB_PORT", "5432"),
    }
}

AUTH_USER_MODEL = "core.CustomUser"

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]
AUTHENTICATION_BACKENDS = [
    "core.backends.EmailBackend",
    "django.contrib.auth.backends.ModelBackend",
]
LANGUAGE_CODE = "ru"

TIME_ZONE = "UTC"

USE_I18N = True

USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [
    os.path.join(BASE_DIR, "static"),
]

# MIME types для .js.html файлов (чтобы Django отдавал их как JavaScript)
import mimetypes

mimetypes.add_type("text/javascript", ".js.html")
mimetypes.add_type("text/javascript", ".js")

# MIME types для .css.html файлов
mimetypes.add_type("text/css", ".css.html")

FIXTURE_DIRS = [
    os.path.join(BASE_DIR, "fixtures"),
]

USE_YANDEX_CLOUD = os.getenv("USE_YANDEX_CLOUD", "False").lower() == "true"

# Путь к водяному знаку
WATERMARK_PATH = os.path.join(BASE_DIR, "media", "watermark.png")

# Временная директория для обработки файлов
MEDIA_TEMP_DIR = os.path.join(BASE_DIR, "media_temp")

if USE_YANDEX_CLOUD:
    # Используем кастомные хранилища с обработкой
    DEFAULT_FILE_STORAGE = "core.storage_backends.YandexCloudWithProcessingStorage"

    # Специальные хранилища для разных типов файлов
    EVENT_IMAGE_STORAGE = "core.image_storage.YandexEventImageProcessingStorage"
    EVENT_VIDEO_STORAGE = "core.video_storage.YandexVideoProcessingStorage"
    EVENT_DOCUMENT_STORAGE = "core.document_storage.YandexDocumentProcessingStorage"
    VENUE_IMAGE_STORAGE = "core.image_storage.YandexImageProcessingStorage"
    VENUE_VIDEO_STORAGE = "core.video_storage.YandexVideoProcessingStorage"
    # Настройки Yandex Object Storage (S3-совместимый)
    AWS_ACCESS_KEY_ID = os.getenv("YANDEX_CLOUD_ACCESS_KEY_ID")
    AWS_SECRET_ACCESS_KEY = os.getenv("YANDEX_CLOUD_SECRET_ACCESS_KEY")
    AWS_STORAGE_BUCKET_NAME = os.getenv("YANDEX_CLOUD_BUCKET_NAME")
    AWS_S3_ENDPOINT_URL = os.getenv(
        "YANDEX_CLOUD_ENDPOINT_URL", "https://storage.yandexcloud.net"
    )
    AWS_S3_REGION_NAME = "ru-central1"
    AWS_S3_FILE_OVERWRITE = False
    AWS_DEFAULT_ACL = None  # Yandex Cloud не требует ACL

    # CDN URL для изображений (опционально)
    YANDEX_CLOUD_CDN_URL = os.getenv("YANDEX_CLOUD_CDN_URL", "")

    # Отключаем локальное хранение медиа в продакшене (опционально)
    MEDIA_ROOT = ""
else:
    # Локальное хранилище для разработки
    DEFAULT_FILE_STORAGE = "django.core.files.storage.FileSystemStorage"

    # Для локального режима тоже создаем медиа-директорию
    MEDIA_ROOT = os.path.join(BASE_DIR, "media")

STORAGES = {
    "default": {"BACKEND": DEFAULT_FILE_STORAGE},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

CELERY_BROKER_URL = "redis://localhost:6379/0"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Бэкенд отправки писем.
# По умолчанию используется core.mail_logging.LoggingEmailBackend — обёртка
# над штатным SMTP-бэкендом Django, которая пишет в debug.log от кого, куда,
# тема письма и сколько писем реально принял SMTP-сервер (см. строки "MAIL"
# в логе). Это позволяет видеть отказы вроде
# "550-5.7.26 Your email has been blocked because the sender is ..."
# ещё до того, как пользователь принесёт отчёт о недоставке.
# EMAIL_BACKEND для SMTP отправки использует failover-бэкенд ниже.
EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", "core.mail_logging.LoggingEmailBackend")
if EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend":
    EMAIL_BACKEND = "core.mail_logging.LoggingEmailBackend"

# smtplib пишет полную SMTP-переписку (команды и ответы сервера, включая
# тексты ошибок 550) на уровне DEBUG в свой логгер — подключаем его к
# файлу, чтобы видеть точную причину отказа доставки.
SMTP_DEBUG = DEBUG and os.getenv("SMTP_DEBUG", "True").lower() in (
    "1",
    "true",
    "yes",
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.yandex.ru")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True") == "True"
EMAIL_USE_SSL = os.getenv("EMAIL_USE_SSL", "False") == "True"
EMAIL_TIMEOUT = int(os.getenv("EMAIL_TIMEOUT", "5"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "")

# Резервный SMTP Mail.ru. Для включения достаточно указать почту аккаунта
# и пароль приложения; параметры сервера Mail.ru заданы по умолчанию.
MAILRU_EMAIL = os.getenv("MAILRU_EMAIL", "")
MAILRU_APP_PASSWORD = os.getenv("MAILRU_APP_PASSWORD", "")
MAILRU_EMAIL_HOST = os.getenv("MAILRU_EMAIL_HOST", "smtp.mail.ru")
MAILRU_EMAIL_PORT = int(os.getenv("MAILRU_EMAIL_PORT", "465"))
MAILRU_EMAIL_USE_TLS = os.getenv("MAILRU_EMAIL_USE_TLS", "False") == "True"
MAILRU_EMAIL_USE_SSL = os.getenv("MAILRU_EMAIL_USE_SSL", "True") == "True"
MAILRU_EMAIL_TIMEOUT = int(os.getenv("MAILRU_EMAIL_TIMEOUT", "5"))

# Раздельные адреса отправителя.
# TICKETS_FROM_EMAIL — письма, связанные с билетами и покупкой
# (подтверждение заказа, бронирование, напоминания об оплате, отмена
# неоплаченного/просроченного заказа, возврат).
# SUPPORT_FROM_EMAIL — сервисные письма (восстановление пароля,
# верификация почты, модерация, уведомления партнёрам, отчёты о продажах,
# «все билеты выкуплены», очистка медиа, заявки на площадки).
# Fallback на DEFAULT_FROM_EMAIL — письма уходят без ошибок,
# даже если переменные ещё не добавлены в .env.
TICKETS_FROM_EMAIL = os.getenv("TICKETS_FROM_EMAIL", DEFAULT_FROM_EMAIL)
SUPPORT_FROM_EMAIL = os.getenv("SUPPORT_FROM_EMAIL", DEFAULT_FROM_EMAIL)


# Настройка логирования
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "file": {
            "level": "DEBUG",
            "class": "logging.FileHandler",
            "filename": os.path.join(BASE_DIR, "debug.log"),
        },
    },
    "loggers": {
        "core": {
            "handlers": ["file"],
            "level": "DEBUG",
        },
        "venues": {
            "handlers": ["file"],
            "level": "DEBUG",
        },
        "visitor_app": {
            "handlers": ["file"],
            "level": "DEBUG",
        },
        "ticket_purchase": {
            "handlers": ["file"],
            "level": "DEBUG",
        },
        "payment": {
            "handlers": ["file"],
            "level": "DEBUG",
        },
        # Логгер логирования почты (core/mail_logging.py) — строки "MAIL ..."
        "mail": {
            "handlers": ["file"],
            "level": "DEBUG",
            "propagate": False,
        },
        # Полная SMTP-переписка (ответы сервера с текстами ошибок доставки)
        "smtplib": {
            "handlers": ["file"],
            "level": "DEBUG" if SMTP_DEBUG else "WARNING",
            "propagate": False,
        },
    },
}

# Redis Configuration
REDIS_CONFIG = {
    "host": "localhost",
    "port": 6379,
    "db": 0,
    "socket_timeout": 5,
    "socket_connect_timeout": 2,
}

# Celery Configuration
CELERY_BROKER_URL = "redis://localhost:6379/0"
CELERY_RESULT_BACKEND = "redis://localhost:6379/0"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "Europe/Moscow"
CELERY_BEAT_SCHEDULE = {
    "check-race-conditions-hourly": {
        "task": "core.tasks.check_race_conditions_task",
        "schedule": 3600.0,
    },
    "check-unpaid-tickets-every-minute": {
        "task": "core.tasks.check_unpaid_tickets",
        "schedule": 60.0,
    },
    "check-robokassa-refunds-every-minute": {
        "task": "core.tasks.check_robokassa_refunds",
        "schedule": 60.0,
    },
    "check-reserved-tickets-every-10-minutes": {
        "task": "core.tasks.check_reserved_tickets",
        "schedule": 600.0,
    },
    "send-scheduled-reports-every-12-hours": {
        "task": "partner_app.tasks.send_scheduled_reports",
        "schedule": 43200.0,
    },
    "check-scheduled-package-changes-every-5-minutes": {
        "task": "core.tasks.check_and_apply_scheduled_package_changes",
        "schedule": 300.0,
    },
    "manage-event-statuses-every-5-minutes": {
        "task": "core.tasks.manage_event_statuses",
        "schedule": 300.0,
    },
    "cleanup-archived-event-media-daily": {
        "task": "core.tasks.cleanup_archived_event_media",
        "schedule": 86400.0,
    },
    # Удаление незавершённых регистраций (не ввели код за час) — каждые
    # 10 минут, чтобы email владельца освобождался почти сразу после часа.
    "cleanup-stale-unverified-accounts-every-10-minutes": {
        "task": "core.tasks.cleanup_stale_unverified_accounts",
        "schedule": 600.0,
    },
    # Ежемесячные отчёты агента перед принципалами: задача запускается
    # ежедневно, но сама формирует отчёты только 1–5 числа за прошлый месяц.
    "generate-monthly-agent-reports-daily": {
        "task": "partner_app.tasks.generate_monthly_agent_reports",
        "schedule": 86400.0,
    },
}

# Сколько дней должно пройти после даты мероприятия, чтобы считать его
# архивным и очистить второстепенные медиа (~полгода).
ARCHIVED_EVENT_MEDIA_RETENTION_DAYS = 183
# === Robokassa ===
ROBOKASSA_MERCHANT_LOGIN = os.getenv("ROBOKASSA_MERCHANT_LOGIN")
ROBOKASSA_PASSWORD1 = os.getenv("ROBOKASSA_PASSWORD1")
ROBOKASSA_PASSWORD2 = os.getenv("ROBOKASSA_PASSWORD2")
ROBOKASSA_PASSWORD3 = os.getenv("ROBOKASSA_PASSWORD3")
ROBOKASSA_TEST_MERCHANT_LOGIN = os.getenv("ROBOKASSA_TEST_MERCHANT_LOGIN")
ROBOKASSA_TEST_PASSWORD1 = os.getenv("ROBOKASSA_TEST_PASSWORD1")
ROBOKASSA_TEST_PASSWORD2 = os.getenv("ROBOKASSA_TEST_PASSWORD2")
ROBOKASSA_SNO = os.getenv("ROBOKASSA_SNO", "usn_income")
ROBOKASSA_TICKET_TAX = os.getenv("ROBOKASSA_TICKET_TAX", "vat0")
ROBOKASSA_HASH_ALGORITHM = os.getenv("ROBOKASSA_HASH_ALGORITHM", "MD5").upper()
ROBOKASSA_TEST_MODE = os.getenv(
    "ROBOKASSA_TEST_MODE", "True" if DEBUG else "False"
).lower() in (
    "1", "true", "yes"
)

# === Атол Онлайн (облачная касса, агентская схема) ===
# Фискализация включается флагом ATOL_ENABLED; остальные данные — из ЛК Атола.
ATOL_ENABLED = os.getenv("ATOL_ENABLED", "False").lower() in ("1", "true", "yes")
ATOL_API_URL = os.getenv("ATOL_API_URL", "https://online.atol.ru/possystem/v4")
ATOL_GROUP_CODE = os.getenv("ATOL_GROUP_CODE", "")
ATOL_LOGIN = os.getenv("ATOL_LOGIN", "")
ATOL_PASSWORD = os.getenv("ATOL_PASSWORD", "")
# Данные нашей точки продаж (агента) для чеков
ATOL_INN = os.getenv("ATOL_INN", "")
ATOL_PAYMENT_ADDRESS = os.getenv("ATOL_PAYMENT_ADDRESS", "")
ATOL_COMPANY_EMAIL = os.getenv("ATOL_COMPANY_EMAIL", "")
ATOL_SNO = os.getenv("ATOL_SNO", "patent")
# Тип агента в чеке: payment_agent — платёжный агент
ATOL_AGENT_SIGN = os.getenv("ATOL_AGENT_SIGN", "payment_agent")

# === Агентский договор: ежемесячный отчёт агента перед принципалом ===
# Отчёт формируется не позднее 5 числа месяца, следующего за отчётным,
# и размещается в личном кабинете организатора (принципала).
AGENT_COMPANY_NAME = os.getenv("AGENT_COMPANY_NAME", "ООО «БизнесАфиша»")
AGENT_INN = os.getenv("AGENT_INN", "")
AGENT_OGRN = os.getenv("AGENT_OGRN", "")
# Номер агентского договора (одинаков для всех принципалов)
AGENT_CONTRACT_NUMBER = os.getenv("AGENT_CONTRACT_NUMBER", "")
# Вознаграждение агента, % от чистой выручки
AGENT_FEE_PERCENT = float(os.getenv("AGENT_FEE_PERCENT", "10"))
# Не позднее какого числа месяца формируется отчёт за прошлый месяц
AGENT_REPORT_DUE_DAY = int(os.getenv("AGENT_REPORT_DUE_DAY", "5"))

USE_L10N = True
LANGUAGE_CODE = "ru-ru"

# === ВАЛИДАЦИЯ ОБЯЗАТЕЛЬНЫХ ПЕРЕМЕННЫХ ===
from django.core.exceptions import ImproperlyConfigured

REQUIRED_ENV_VARS = {
    "SECRET_KEY": SECRET_KEY,
    "EMAIL_HOST": EMAIL_HOST,
    "EMAIL_HOST_USER": EMAIL_HOST_USER,
    "EMAIL_HOST_PASSWORD": EMAIL_HOST_PASSWORD,
    "DEFAULT_FROM_EMAIL": DEFAULT_FROM_EMAIL,
}
if not DEBUG:
    if ROBOKASSA_TEST_MODE:
        raise ImproperlyConfigured(
            "ROBOKASSA_TEST_MODE должен быть False в production."
        )

    REQUIRED_ENV_VARS["DB_PASSWORD"] = os.getenv("DB_PASSWORD")
    REQUIRED_ENV_VARS.update({
        "ROBOKASSA_MERCHANT_LOGIN": ROBOKASSA_MERCHANT_LOGIN,
        "ROBOKASSA_PASSWORD1": ROBOKASSA_PASSWORD1,
        "ROBOKASSA_PASSWORD2": ROBOKASSA_PASSWORD2,
        "ROBOKASSA_PASSWORD3": ROBOKASSA_PASSWORD3,
    })
    if USE_YANDEX_CLOUD:
        REQUIRED_ENV_VARS.update({
            "YANDEX_CLOUD_ACCESS_KEY_ID": AWS_ACCESS_KEY_ID,
            "YANDEX_CLOUD_SECRET_ACCESS_KEY": AWS_SECRET_ACCESS_KEY,
            "YANDEX_CLOUD_BUCKET_NAME": AWS_STORAGE_BUCKET_NAME,
        })
    if ATOL_ENABLED:
        REQUIRED_ENV_VARS.update({
            "ATOL_GROUP_CODE": ATOL_GROUP_CODE,
            "ATOL_LOGIN": ATOL_LOGIN,
            "ATOL_PASSWORD": ATOL_PASSWORD,
            "ATOL_INN": ATOL_INN,
            "ATOL_PAYMENT_ADDRESS": ATOL_PAYMENT_ADDRESS,
            "ATOL_COMPANY_EMAIL": ATOL_COMPANY_EMAIL,
        })

for var, value in REQUIRED_ENV_VARS.items():
    if not value or value.startswith("your-") or value == "change-me":
        raise ImproperlyConfigured(
            f"Отсутствует обязательная переменная окружения '{var}'. "
            f"Скопируйте .env.example в .env и заполните данные."
        )


SECURE_SSL_REDIRECT = not DEBUG
SECURE_HSTS_SECONDS = 31536000 if not DEBUG else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
SECURE_HSTS_PRELOAD = not DEBUG

SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
