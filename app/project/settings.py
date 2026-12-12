import logging

import os
import sys
import warnings
import contextlib

from uuid import uuid4
from pathlib import Path
from ctypes.util import find_library
from urllib.parse import quote, urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.db.backends.utils import CursorWrapper

from dotenv import load_dotenv
from environ import Env
from sentry_sdk import init as sentry_init
from celery.schedules import crontab
from corsheaders.defaults import default_headers
from sentry_sdk.integrations.redis import RedisIntegration
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

from utils.django import discover_apps, insert_middleware_after


warnings.filterwarnings(
    action='ignore',
    message=CursorWrapper.APPS_NOT_READY_WARNING_MSG,
    category=RuntimeWarning,
    module=r'orbit\..*',  # эти ребята перехватывают лог до того когда его надо перехватывать
)

BASE_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BASE_DIR.parent

env = Env()
ENV_FILE = env.str(var='APP_ENV_FILE', default='.env')
ENV_PATH = PROJECT_DIR / ENV_FILE
if ENV_PATH.exists():
    load_dotenv(ENV_PATH, interpolate=True)


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.0/howto/deployment/checklist/

SITE_ID = 1

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = env.str(var='SECRET_KEY')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = env.bool(var='DEBUG', default=False)

PREFIX = env.str(var='PREFIX', default='dvig')
DOMAIN = env.str(var='DOMAIN', default='dvig.test')
ENVIRONMENT = env.str(var='ENVIRONMENT', default='dev', choices=['dev', 'test', 'prod'])
LOAD_TEST_MODE = env.bool(var='LOAD_TEST_MODE', default=False)
if LOAD_TEST_MODE and ENVIRONMENT == 'prod':
    raise ImproperlyConfigured('LOAD_TEST_MODE запрещён в production')

# Показываем ли /dev/ страницы
DEV_PAGES = True

TESTING = 'test' in sys.argv or 'PYTEST_VERSION' in os.environ
TEST_RUNNER = 'tests.runner.ProjectTestRunner'

USE_DDT = DEBUG and not LOAD_TEST_MODE  # Django Debug Toolbar искажает результаты нагрузочного теста
USE_ORBIT = False  # Django Orbit

SQL_EXPLORER_DATABASE_URL = env.str(var='SQL_EXPLORER_DATABASE_URL', default='')
USE_SQL_EXPLORER = bool(SQL_EXPLORER_DATABASE_URL)

SENTRY_DSN = env.str(var='SENTRY_DSN', default=None)
if SENTRY_DSN and not DEBUG and not LOAD_TEST_MODE:
    sentry_init(
        dsn=SENTRY_DSN,
        environment=ENVIRONMENT,
        release=os.getenv('RELEASE', 'dvig-backend@sha'),
        integrations=[
            RedisIntegration(),
            DjangoIntegration(),
            CeleryIntegration(),
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
        traces_sample_rate=0.05,
        profiles_sample_rate=0.05,
        send_default_pii=False,
    )

ALLOWED_HOSTS = [DOMAIN, f'.{DOMAIN}', 'localhost', '127.0.0.1', '[::1]', 'django-web', 'django-daphne', 'testserver']

SECURE_SSL_REDIRECT = True
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

SECURE_HSTS_PRELOAD = True
SECURE_HSTS_SECONDS = 60 * 60 * 24 * 365
SECURE_HSTS_INCLUDE_SUBDOMAINS = True

CSRF_COOKIE_SECURE = True
SESSION_COOKIE_SECURE = True

SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True

CSRF_TRUSTED_ORIGINS = [f'https://{DOMAIN}', f'https://www.{DOMAIN}']

CORS_URLS_REGEX = r'^/api/.*$'
CORS_ALLOW_ALL_ORIGINS = env.bool(var='CORS_ALLOW_ALL_ORIGINS', default=ENVIRONMENT in {'dev', 'test'})
CORS_ALLOWED_ORIGINS = env.list(var='CORS_ALLOWED_ORIGINS', default=[f'https://{DOMAIN}', f'https://www.{DOMAIN}'])
CORS_ALLOW_CREDENTIALS = env.bool(var='CORS_ALLOW_CREDENTIALS', default=ENVIRONMENT in {'dev', 'test'})
CORS_ALLOW_HEADERS = (*default_headers, 'x-dvig-client', 'x-dvig-client-version')


# Application definition

UNFOLD_APPS = [
    'unfold',
    'unfold.contrib.forms',
    'unfold.contrib.filters',
    'unfold.contrib.inlines',
    'unfold.contrib.constance',
    'unfold.contrib.import_export',
    'unfold.contrib.simple_history',
    'unfold.contrib.hijack',
]

DEFAULT_INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.admin',
    'django.contrib.sites',
    'django.contrib.humanize',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.sitemaps',
    'django.contrib.postgres',
    'django.contrib.staticfiles',
    'django.contrib.contenttypes',
    'django.contrib.gis',
]

ALLAUTH_APPS = [
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.headless',
    'allauth.mfa',
    'allauth.socialaccount.providers.vk',
    'allauth.socialaccount.providers.yandex',
    'allauth.usersessions',
]

THIRD_PARTY_APPS = [
    'storages',
    'channels',
    'djangoql',
    'dbbackup',
    'ninja_jwt',
    'constance',
    'treebeard',
    'ninja_extra',
    'corsheaders',
    'import_export',
    'simple_history',
    'django_mailbox',
    'django_cleanup',
    'django_prometheus',
    'phonenumber_field',
    'django_json_widget',
    'django_celery_beat',
    'django_celery_results',
    'django_zxcvbn_password_validator',
    'hijack',
    'hijack.contrib.admin',
]

DJ_CONTROL_APPS = [
    'dj_control_room_base',
    'dj_urls_panel',
    'dj_redis_panel',
    'dj_cache_panel',
    'dj_celery_panel',
    'dj_signals_panel',
    'dj_control_room',
]

OWN_APPS = [
    'etl.apps.ETLConfig',
    'seo.apps.SEOConfig',
    'geo.apps.GEOConfig',
    'core.apps.CoreConfig',
    'chat.apps.ChatConfig',
    'order.apps.OrderConfig',
    'seller.apps.SellerConfig',
    'pickup.apps.PickupConfig',
    'report.apps.ReportConfig',
    'payment.apps.PaymentConfig',
    'catalog.apps.CatalogConfig',
    'vehicle.apps.VehicleConfig',
    'finance.apps.FinanceConfig',
    'shortlinks.apps.ShortLinksConfig',
    'fulfillment.apps.FulfillmentConfig',
    *discover_apps(base_dir=BASE_DIR, parent='services', exclude={'avito'}),
    *discover_apps(base_dir=BASE_DIR, parent='suppliers'),
    *discover_apps(base_dir=BASE_DIR, parent='transport_companies'),
]

INSTALLED_APPS = [
    'django_extensions',
    'daphne',
    *UNFOLD_APPS,
    *DEFAULT_INSTALLED_APPS,
    *ALLAUTH_APPS,
    *THIRD_PARTY_APPS,
    *(['explorer'] if USE_SQL_EXPLORER else []),
    *DJ_CONTROL_APPS,
    *OWN_APPS,
]

if USE_DDT:
    INSTALLED_APPS.append('debug_toolbar')

if USE_ORBIT:
    INSTALLED_APPS.append('orbit')

MIDDLEWARE = [
    'core.middlewares.RequestIDMiddleware',
    'core.middlewares.ClientIPMiddleware',
    'django_prometheus.middleware.PrometheusBeforeMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'core.middlewares.ResponseTimeMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'core.middlewares.UTMMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.http.ConditionalGetMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'allauth.usersessions.middleware.UserSessionsMiddleware',
    'core.middlewares.UserTimezoneMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'allauth.account.middleware.AccountMiddleware',
    'simple_history.middleware.HistoryRequestMiddleware',
    'core.middlewares.LastActivityMiddleware',
    'django_prometheus.middleware.PrometheusAfterMiddleware',
    'hijack.middleware.HijackUserMiddleware',
]

if USE_DDT:
    MIDDLEWARE = insert_middleware_after(
        middlewares=MIDDLEWARE,
        target='django.contrib.auth.middleware.AuthenticationMiddleware',
        new='debug_toolbar.middleware.DebugToolbarMiddleware',
    )

if USE_ORBIT:
    MIDDLEWARE = insert_middleware_after(
        middlewares=MIDDLEWARE,
        target='django_prometheus.middleware.PrometheusBeforeMiddleware',
        new='orbit.middleware.OrbitMiddleware',
    )

ROOT_URLCONF = 'project.urls'

DEFAULT_CONTEXT_PROCESSORS = [
    'django.template.context_processors.request',
    'django.contrib.auth.context_processors.auth',
    'django.contrib.messages.context_processors.messages',
]

THIRD_PARTY_CONTEXT_PROCESSORS = [
    'constance.context_processors.config',
    'pickup.context_processors.pickup_point_switcher',
]

CONTEXT_PROCESSORS = DEFAULT_CONTEXT_PROCESSORS + THIRD_PARTY_CONTEXT_PROCESSORS

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': CONTEXT_PROCESSORS,
        },
    },
]

WSGI_APPLICATION = 'project.wsgi.application'
ASGI_APPLICATION = 'project.asgi.application'

AUTH_USER_MODEL = 'core.User'

AUTHENTICATION_BACKENDS = [
    'project.backends.CustomUserBackend',
    'django.contrib.auth.backends.ModelBackend',
    'allauth.account.auth_backends.AuthenticationBackend',
]

PASSWORD_HASHERS = [
    'django.contrib.auth.hashers.Argon2PasswordHasher',
    'django.contrib.auth.hashers.PBKDF2PasswordHasher',
]

# Database
# https://docs.djangoproject.com/en/6.0/ref/settings/#databases

DATABASES = {
    'default': {
        # 'ENGINE': 'django.db.backends.postgresql',
        # 'ENGINE': 'django.contrib.gis.db.backends.postgis',
        # 'ENGINE': 'django_prometheus.db.backends.postgresql',
        # django_prometheus.db.backends.postgis + автосоздание pg_trgm для тестовых БД
        'ENGINE': 'project.db',
        'HOST': env.str(var='POSTGRES_HOST', default='localhost'),
        'NAME': env.str(var='POSTGRES_DB'),
        'USER': env.str(var='POSTGRES_USER'),
        'PASSWORD': env.str(var='POSTGRES_PASS'),
        'PORT': env.int(var='POSTGRES_PORT', default=5432),
        'OPTIONS': {
            # 'pool': {'min_size': 2, 'max_size': 5, 'timeout': 10, 'max_lifetime': 60 * 10},
            'keepalives': 1,
            'keepalives_idle': 30,
            'keepalives_interval': 10,
            'keepalives_count': 5,
            'connect_timeout': 15,
            'options': '-c statement_timeout=120000 -c idle_in_transaction_session_timeout=120000',
            'application_name': 'dvig-backend',  # имя приложения в pg_stat_activity
        },
        # 'ATOMIC_REQUESTS': True,
    },
}

# В режиме dev не используем пул соединений
if ENVIRONMENT == 'dev':
    DATABASES['default']['OPTIONS'].pop('pool', None)

if USE_SQL_EXPLORER:
    from .sql_explorer import has_sql_explorer_access

    explorer_database = env.db_url_config(SQL_EXPLORER_DATABASE_URL)
    if explorer_database['ENGINE'] != 'django.db.backends.postgresql':
        raise ImproperlyConfigured('SQL_EXPLORER_DATABASE_URL должен указывать на PostgreSQL')
    if not explorer_database['USER'] or explorer_database['USER'] == DATABASES['default']['USER']:
        raise ImproperlyConfigured('SQL Explorer требует отдельную роль PostgreSQL')

    explorer_database.setdefault('OPTIONS', {}).update(
        connect_timeout=5,
        options='-c default_transaction_read_only=on -c statement_timeout=5000',
        application_name='dvig-sql-explorer',
    )
    explorer_database['TEST'] = {'MIRROR': 'default'}
    DATABASES['sql_explorer'] = explorer_database

    EXPLORER_CONNECTIONS = {'DVIG': 'sql_explorer'}
    EXPLORER_DEFAULT_CONNECTION = 'sql_explorer'
    EXPLORER_PERMISSION_VIEW = has_sql_explorer_access
    EXPLORER_PERMISSION_CHANGE = has_sql_explorer_access
    EXPLORER_DB_CONNECTIONS_ENABLED = False
    EXPLORER_ENABLE_ANONYMOUS_STATS = False


# Cache, Channels

REDIS_HOST = env.str(var='REDIS_HOST', default='redis')
REDIS_PORT = env.int(var='REDIS_PORT', default=6379)
REDIS_PASSWORD = env.str(var='REDIS_PASSWORD', default='')
REDIS_URL = f'redis://:{quote(REDIS_PASSWORD, safe="")}@{REDIS_HOST}:{REDIS_PORT}/0'

CACHES = {
    'default': {
        'BACKEND': 'django_prometheus.cache.backends.redis.RedisCache',
        'LOCATION': REDIS_URL,
        'KEY_PREFIX': PREFIX,
        'OPTIONS': {
            'CLIENT_CLASS': 'django_redis.client.DefaultClient',
        },
    }
}
if TESTING:
    CACHES['default']['KEY_PREFIX'] = f'{PREFIX}:test:{uuid4().hex}'

# Sessions

SESSION_ENGINE = 'django.contrib.sessions.backends.cached_db'


# Password validation
# https://docs.djangoproject.com/en/6.0/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
        'OPTIONS': {
            'user_attributes': ('username', 'first_name', 'last_name', 'middle_name', 'email', 'phone'),
        },
    },
    {
        'NAME': 'django_zxcvbn_password_validator.ZxcvbnPasswordValidator',
    },
]

PASSWORD_MINIMAL_STRENGTH = 4


# Internationalization
# https://docs.djangoproject.com/en/6.0/topics/i18n/

TIME_ZONE = env.str(var='TIME_ZONE', default='Europe/Moscow')

LANGUAGE_CODE = env.str(var='LANGUAGE_CODE', default='ru-ru')

USE_I18N, USE_TZ, USE_THOUSAND_SEPARATOR = True, True, False

LOCALE_PATHS = [
    BASE_DIR / 'locale',
]


# EMail

ADMINS = [f'developer@{DOMAIN}']

if not DEBUG:
    ADMINS += ['senior.smitix@yandex.ru']

MANAGERS = ADMINS

if DEBUG or TESTING:
    EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'
else:
    EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'

    EMAIL_HOST = env.str(var='EMAIL_HOST')
    EMAIL_PORT = env.int(var='EMAIL_PORT')
    EMAIL_HOST_USER = env.str(var='EMAIL_HOST_USER')
    EMAIL_HOST_PASSWORD = env.str(var='EMAIL_HOST_PASSWORD')

    EMAIL_USE_TLS = True
    EMAIL_USE_SSL = not EMAIL_USE_TLS

    SERVER_EMAIL = EMAIL_HOST_USER
    DEFAULT_FROM_EMAIL = EMAIL_HOST_USER
    EMAIL_SUBJECT_PREFIX = f'{PREFIX.upper()} | '


# Django storage

# TODO: Привести в порядок тут и в dvig-ops, так как если сервис один, то
#  AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_S3_REGION_NAME, AWS_S3_ENDPOINT_URL,
#  AWS_S3_SIGNATURE_VERSION, AWS_S3_ADDRESSING_STYLE, AWS_S3_CUSTOM_DOMAIN
#  Совпадают с основным

AWS_ACCESS_KEY_ID = env.str(var='AWS_ACCESS_KEY_ID')
AWS_SECRET_ACCESS_KEY = env.str(var='AWS_SECRET_ACCESS_KEY')
AWS_STORAGE_BUCKET_NAME = env.str(
    var='AWS_STORAGE_BUCKET_NAME',
    default=env.str(var='AWS_PUBLIC_STORAGE_BUCKET_NAME', default='dvig'),
)
AWS_S3_REGION_NAME = env.str(var='AWS_S3_REGION_NAME')
AWS_S3_ENDPOINT_URL = env.str(var='AWS_S3_ENDPOINT_URL')
AWS_S3_PUBLIC_ENDPOINT_URL = env.str(var='AWS_S3_PUBLIC_ENDPOINT_URL', default='') or (
    f'https://s3.{DOMAIN}' if urlsplit(AWS_S3_ENDPOINT_URL).hostname == 'minio' else AWS_S3_ENDPOINT_URL
)
AWS_S3_SIGNATURE_VERSION = env.str(var='AWS_S3_SIGNATURE_VERSION', default='s3v4')
AWS_S3_ADDRESSING_STYLE = env.str(var='AWS_S3_ADDRESSING_STYLE', default='path')
AWS_S3_CUSTOM_DOMAIN = env.str(var='AWS_S3_CUSTOM_DOMAIN', default=f'cdn.{DOMAIN}')
USE_CDN = env.bool(var='USE_CDN', default=True)

if USE_CDN:
    S3_PUBLIC_BASE_URL = f'https://{AWS_S3_CUSTOM_DOMAIN.rstrip("/")}'
else:
    public_endpoint = urlsplit(AWS_S3_PUBLIC_ENDPOINT_URL)
    endpoint_path = public_endpoint.path.rstrip('/')
    if AWS_S3_ADDRESSING_STYLE == 'virtual':
        S3_PUBLIC_BASE_URL = (
            f'{public_endpoint.scheme}://{AWS_STORAGE_BUCKET_NAME}.{public_endpoint.netloc}{endpoint_path}'
        )
    else:
        S3_PUBLIC_BASE_URL = f'{AWS_S3_PUBLIC_ENDPOINT_URL.rstrip("/")}/{AWS_STORAGE_BUCKET_NAME}'

AWS_PRIVATE_ACCESS_KEY_ID = env.str(var='AWS_PRIVATE_ACCESS_KEY_ID', default=AWS_ACCESS_KEY_ID)
AWS_PRIVATE_SECRET_ACCESS_KEY = env.str(var='AWS_PRIVATE_SECRET_ACCESS_KEY', default=AWS_SECRET_ACCESS_KEY)
AWS_PRIVATE_STORAGE_BUCKET_NAME = env.str(var='AWS_PRIVATE_STORAGE_BUCKET_NAME', default='dvig-private')
AWS_PRIVATE_S3_REGION_NAME = env.str(var='AWS_PRIVATE_S3_REGION_NAME', default=AWS_S3_REGION_NAME)
AWS_PRIVATE_S3_ENDPOINT_URL = env.str(var='AWS_PRIVATE_S3_ENDPOINT_URL', default=AWS_S3_ENDPOINT_URL)
AWS_PRIVATE_S3_SIGNATURE_VERSION = env.str(var='AWS_PRIVATE_S3_SIGNATURE_VERSION', default=AWS_S3_SIGNATURE_VERSION)
AWS_PRIVATE_S3_ADDRESSING_STYLE = env.str(var='AWS_PRIVATE_S3_ADDRESSING_STYLE', default=AWS_S3_ADDRESSING_STYLE)
AWS_PRIVATE_S3_CUSTOM_DOMAIN = env.str(var='AWS_PRIVATE_S3_CUSTOM_DOMAIN', default=f's3p.{DOMAIN}')

AWS_PRIVATE_S3_PUBLIC_ENDPOINT_URL = env.str(
    var='AWS_PRIVATE_S3_PUBLIC_ENDPOINT_URL', default=AWS_PRIVATE_S3_ENDPOINT_URL
)

AWS_PRIVATE_STORAGE_PREFIX = env.str(var='AWS_PRIVATE_STORAGE_PREFIX', default='private')
AWS_PRIVATE_DBBACKUP_PREFIX = env.str(var='AWS_PRIVATE_DBBACKUP_PREFIX', default=f'backups/dbbackup/{ENVIRONMENT}/')

AWS_S3_OBJECT_PARAMETERS = {'CacheControl': f'public, max-age={60 * 60 * 24 * 30 * 6}, immutable'}  # 6 месяцев


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.0/howto/static-files/

STATIC_URL = f'{S3_PUBLIC_BASE_URL}/static/'
STATIC_ROOT = BASE_DIR / 'static'

STATICFILES_DIRS = [
    BASE_DIR / 'staticfiles',
]

MEDIA_URL = f'{S3_PUBLIC_BASE_URL}/media/'
MEDIA_ROOT = BASE_DIR / 'media'

STORAGES = {
    'default': {'BACKEND': 'project.storages.PublicMediaStorage'},
    'private': {'BACKEND': 'project.storages.PrivateMediaStorage'},
    'staticfiles': {'BACKEND': 'project.storages.StaticManifestS3Storage'},
    'dbbackup': {
        'BACKEND': 'storages.backends.s3boto3.S3Boto3Storage',
        'OPTIONS': {
            # TODO: см выше, это тоже можно поправить оставив только bucket_name и private
            'access_key': AWS_PRIVATE_ACCESS_KEY_ID,
            'secret_key': AWS_PRIVATE_SECRET_ACCESS_KEY,
            'bucket_name': AWS_PRIVATE_STORAGE_BUCKET_NAME,
            'endpoint_url': AWS_PRIVATE_S3_ENDPOINT_URL,
            'region_name': AWS_PRIVATE_S3_REGION_NAME,
            'signature_version': AWS_PRIVATE_S3_SIGNATURE_VERSION,
            'addressing_style': AWS_PRIVATE_S3_ADDRESSING_STYLE,
            'location': AWS_PRIVATE_DBBACKUP_PREFIX,
            'default_acl': 'private',
        },
    },
}


# Django Debug Toolbar


DEBUG_TOOLBAR_IGNORE_URLS = (
    '/orbit/',
    '/media/',
    '/static/',
    '/_allauth/',
    '/admin/vehicle/',
    '/admin/catalog/',
    '/admin/autotrade/',  # TODO: Разобраться что именно тормозит и вернуть
)


def _can_show_debug_toolbar_for_user(request):
    if DEBUG:
        return True

    user = getattr(request, 'user', None)
    return bool(user and user.is_authenticated and user.is_superuser)


def custom_show_toolbar(request):
    """Проверка в каких случаях нужно показывать отладочную панель"""

    # В режиме тестирования не включаем
    if not USE_DDT or TESTING:
        return False

    if request.path.startswith('/api/'):
        return request.headers.get('x-debug-toolbar') == '1' and _can_show_debug_toolbar_for_user(request)

    # Игнорируем некоторые url
    if request.path.startswith(DEBUG_TOOLBAR_IGNORE_URLS):
        return False

    return _can_show_debug_toolbar_for_user(request)


INTERNAL_IPS = ('127.0.0.1',)
DEBUG_TOOLBAR_CONFIG = {
    'SHOW_COLLAPSED': True,
    'SHOW_TOOLBAR_CALLBACK': 'project.settings.custom_show_toolbar',
    'UPDATE_ON_FETCH': True,
    'IS_RUNNING_TESTS': TESTING,
    'RESULTS_CACHE_SIZE': 1_000 if USE_DDT else 0,
}


# IP Ware
# https://github.com/un33k/django-ipware


IPWARE_META_PRECEDENCE_ORDER = (
    'HTTP_X_FORWARDED_FOR',
    'X_FORWARDED_FOR',
    'HTTP_CF_CONNECTING_IP',  # CloudFlare
    'HTTP_X_REAL_IP',  # Nginx
    'REMOTE_ADDR',
)

IPWARE_TRUSTED_PROXY_LIST = (
    '127.0.0.1',
    '10.0.0.0/8',
    '172.16.0.0/12',
    '192.168.0.0/16',
)

METRICS_TRUSTED_PROXIES = env.list(var='METRICS_TRUSTED_PROXIES', default=['127.0.0.1', '::1'])
METRICS_ALLOWED_CIDRS = env.list(var='METRICS_ALLOWED_CIDRS', default=['127.0.0.1/32', '::1/128'])


# Daphne

CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {
            'hosts': [
                {
                    'host': REDIS_HOST,
                    'port': REDIS_PORT,
                    'password': REDIS_PASSWORD,
                    'db': 0,
                    'socket_timeout': None,
                    'socket_keepalive': True,
                    'socket_connect_timeout': 5,
                }
            ]
        },
    }
}


# All auth

LOGIN_REDIRECT_URL = 'account_email'
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_SESSION_REMEMBER = True
ACCOUNT_EMAIL_VERIFICATION = 'optional'
ACCOUNT_LOGIN_METHODS = {'username', 'email', 'phone'}
ACCOUNT_LOGIN_BY_CODE_ENABLED = True
ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE = True  # Сброс старых сессий после смены пароля
# Смена primary email через allauth-код вместо добавления второго адреса
ACCOUNT_CHANGE_EMAIL = True
ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED = False
ACCOUNT_PHONE_VERIFICATION_ENABLED = True
ACCOUNT_PHONE_VERIFICATION_SUPPORTS_RESEND = True
ACCOUNT_PHONE_VERIFICATION_TIMEOUT = 15 * 60
ACCOUNT_PHONE_VERIFICATION_MAX_ATTEMPTS = 3
ACCOUNT_LOGIN_BY_CODE_TIMEOUT = 15 * 60
ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS = 3
ACCOUNT_RATE_LIMITS = {'phone_auth_send': '3/15m/key,20/m/ip'}
ACCOUNT_FORMS = {
    'confirm_login_code': 'project.phone_auth_forms.PhoneAuthLoginForm',
    'verify_phone': 'project.phone_auth_forms.PhoneAuthVerifyForm',
}
ACCOUNT_SIGNUP_FIELDS = ['phone*', 'password1*', 'password2*']
ACCOUNT_SIGNUP_FORM_CLASS = 'core.forms.AccountSignupForm'

SOCIALACCOUNT_LOGIN_ON_GET = True

SOCIALACCOUNT_EMAIL_REQUIRED = True
SOCIALACCOUNT_EMAIL_VERIFICATION = 'none'

ACCOUNT_USER_DISPLAY = lambda user: f'{user.get_full_name()} <{user.email}>' if user.email else user.get_full_name()  # noqa: E731

USERSESSIONS_TRACK_ACTIVITY = True

HEADLESS_ONLY = False  # TODO: Отключить когда потребуется
HEADLESS_FRONTEND_URLS = {
    'account_signup': '/account/signup',
    'account_confirm_email': '/account/verify-email/{key}',
    'account_reset_password': '/account/password/reset',  # nosec
    'account_reset_password_from_key': '/account/password/reset/key/{key}',  # nosec
    'socialaccount_login_error': '/account/provider/callback',
}
HEADLESS_SERVE_SPECIFICATION = True

MFA_SUPPORTED_TYPES = ['totp', 'recovery_codes', 'webauthn']
MFA_PASSKEY_LOGIN_ENABLED = True
MFA_PASSKEY_SIGNUP_ENABLED = False

ACCOUNT_ADAPTER = 'project.adapters.AccountAdapter'
SOCIALACCOUNT_ADAPTER = 'project.adapters.SocialAccountAdapter'

SMS_BACKEND = env.str(
    var='SMS_BACKEND',
    default='project.sms_backends.ConsoleSMSBackend' if DEBUG else 'project.sms_backends.SMSAeroBackend',
)

if TESTING:
    SMS_BACKEND = 'project.sms_backends.ConsoleSMSBackend'

PHONE_AUTH_BACKEND = 'project.phone_auth.SMSCodeBackend'
PHONE_AUTH_TIMEOUT = 15 * 60
PHONE_AUTH_MAX_ATTEMPTS = 3
if TESTING:
    PHONE_AUTH_BACKEND = 'project.phone_auth.SMSCodeBackend'


# Celery

CELERY_TIMEZONE = TIME_ZONE
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TASK_TRACK_STARTED = True  # фиксируем начало выполнения
CELERY_TASK_IGNORE_RESULT = True  # по умолчанию не хранить результат
CELERY_TASK_SEND_SENT_EVENT = True
CELERY_WORKER_SEND_TASK_EVENTS = True
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_WORKER_PREFETCH_MULTIPLIER = env.int(var='CELERY_WORKER_PREFETCH_MULTIPLIER', default=1)
CELERY_WORKER_HIJACK_ROOT_LOGGER = False  # Не заменять корневой логгер
CELERY_BEAT_SCHEDULE = {
    'reconcile-payments': {
        'task': 'payment.tasks.reconcile_payments_task',
        'schedule': 60.0,
    },
    'expire-order-reservations': {
        'task': 'order.tasks.expire_order_reservations_task',
        'schedule': 60.0,
    },
    'recover-interrupted-etls': {
        'task': 'etl.tasks.recover_interrupted_etls',
        'schedule': 60.0,
    },
    'delete-old-etls': {
        'task': 'etl.tasks.delete_old_etls',
        'schedule': crontab(day_of_month='*', hour=0, minute=0),
    },
    'collect-openai-part-type-batches': {
        'task': 'catalog.tasks.collect_openai_part_type_batches_task',
        'schedule': crontab(minute='*/5'),
    },
    'delete-old-reports': {
        'task': 'report.tasks.delete_old_reports',
        'schedule': crontab(day_of_month='*', hour=0, minute=10),
    },
    'geoip-update-databases': {
        'task': 'geo.tasks.update_geoip_databases',
        'schedule': crontab(day_of_week='mon,thu', hour=12, minute=0),
    },
    'cleanup-guest-shopping-state': {
        'task': 'core.tasks.cleanup_guest_shopping_state_task',
        'schedule': crontab(hour=2, minute=0),
    },
    'cleanup-expired-shared-carts': {
        'task': 'core.tasks.cleanup_expired_shared_carts_task',
        'schedule': crontab(hour='*/6', minute=0),
    },
    'cleanup-mail-import-files': {
        'task': 'core.tasks.cleanup_mail_import_files_task',
        'schedule': crontab(hour=1, minute=30),
    },
    'rossko-publish-catalog': {
        'task': 'suppliers.rossko.tasks.publish_catalog_from_schedule_task',
        'schedule': crontab(hour=18, minute=0),
    },
    # 'forum-auto-refresh-catalog-images': {
    #     'task': 'suppliers.forum_auto.tasks.refresh_catalog_images_task',
    #     'schedule': crontab(hour=4, minute=0),
    # },
    'autotrade-update-availability-from-api': {
        'task': 'suppliers.autotrade.tasks.update_availability_from_api',
        'schedule': crontab(minute=0, hour='*/8'),
    },
    'cdek-sync-reference-data': {
        'task': 'transport_companies.cdek.tasks.sync_cdek_reference_data_task',
        'schedule': crontab(hour=3, minute=20),
    },
    'dellin-sync-pickup-points': {
        'task': 'transport_companies.dellin.tasks.sync_dellin_pickup_points_task',
        'schedule': crontab(hour=3, minute=40),
    },
    'dellin-inspect-delivery-statuses': {
        'task': 'transport_companies.dellin.tasks.inspect_dellin_delivery_statuses_task',
        'schedule': crontab(minute='*/5'),
    },
    'cdek-inspect-delivery-statuses': {
        'task': 'transport_companies.cdek.tasks.inspect_cdek_delivery_statuses_task',
        'schedule': crontab(minute='*/5'),
    },
    'publish-yandex-product-feed': {
        'task': 'seo.tasks.publish_yandex_product_feed',
        'schedule': crontab(hour='*/8', minute=15),
        'options': {'expires': 60 * 30},
    },
    'publish-google-product-feed': {
        'task': 'seo.tasks.publish_google_product_feed',
        'schedule': crontab(hour='*/8', minute=45),
        'options': {'expires': 60 * 30},
    },
}

ORDER_RESERVATION_MINUTES = env.int('ORDER_RESERVATION_MINUTES', default=20)

if TESTING:
    CELERY_BROKER_URL = 'memory://'
    CELERY_TASK_ALWAYS_EAGER = True
    CELERY_BEAT_SCHEDULE = {}


# Optional Integrations

PHONENUMBER_DEFAULT_REGION = 'RU'

DJANGO_MAILBOX_ADMIN_ENABLED = False

PLAYWRIGHT_WS_URL = env.str(var='PLAYWRIGHT_WS_URL', default='ws://localhost:1234/dvig')
PLAYWRIGHT_TIMEOUT_MS = env.int(var='PLAYWRIGHT_TIMEOUT_MS', default=30_000)

DADATA_API_TOKEN = env.str(var='DADATA_API_TOKEN')
DADATA_API_SECRET = env.str(var='DADATA_API_SECRET')

TELEGRAM_BOT_TOKEN = env.str(var='TELEGRAM_BOT_TOKEN')
TELEGRAM_BOT_USERNAME = env.str(var='TELEGRAM_BOT_USERNAME')

# Прокси для Telegram API, формат: socks5h://user:password@host:port (пусто - без прокси)
TELEGRAM_PROXY_URL = env.str(var='TELEGRAM_PROXY_URL', default=None)
TELEGRAM_PROXY = {'https': TELEGRAM_PROXY_URL} if TELEGRAM_PROXY_URL else None
# Прокси для OpenAI
OPENAI_PROXY = TELEGRAM_PROXY_URL

# ЮKassa (если shop_id/secret не заданы - онлайн-оплата отключена)
YOOKASSA_SHOP_ID = env.str(var='YOOKASSA_SHOP_ID', default=None)
YOOKASSA_SECRET_KEY = env.str(var='YOOKASSA_SECRET_KEY', default=None)
YOOKASSA_RETURN_URL = env.str(var='YOOKASSA_RETURN_URL', default=f'https://{DOMAIN}/account/orders')
YOOKASSA_WEBHOOK_ALLOWED_CIDRS = env.list(
    var='YOOKASSA_WEBHOOK_ALLOWED_CIDRS',
    default=[
        '185.71.76.0/27',
        '185.71.77.0/27',
        '77.75.153.0/25',
        '77.75.156.11/32',
        '77.75.156.35/32',
        '77.75.154.128/25',
        '2a02:5180::/32',
    ],
)
YOOKASSA_RETURN_URL_ALLOWED_HOSTS = env.list(
    var='YOOKASSA_RETURN_URL_ALLOWED_HOSTS',
    default=['dvig.ru', 'dvig.su'],
)

if ENVIRONMENT != 'prod' and DOMAIN not in YOOKASSA_RETURN_URL_ALLOWED_HOSTS:
    YOOKASSA_RETURN_URL_ALLOWED_HOSTS.append(DOMAIN)
if TESTING:
    YOOKASSA_RETURN_URL_ALLOWED_HOSTS.append('testserver')

GEOIP_CACHE = 0
GEOIP_PATH = BASE_DIR / '.cache' / 'geoip'
GEOIP_CITY = 'GeoLite2-City.mmdb'
GEOIP_COUNTRY = 'GeoLite2-Country.mmdb'

GEOIPUPDATE_ENABLED = True
GEOIPUPDATE_BIN = 'geoipupdate'
GEOIPUPDATE_ACCOUNT_ID = env.int(var='MAXMIND_ACCOUNT_ID')
GEOIPUPDATE_LICENSE_KEY = env.str(var='MAXMIND_LICENSE_KEY')
GEOIPUPDATE_EDITION_IDS = ['GeoLite2-City', 'GeoLite2-Country']
GEOIPUPDATE_TIMEOUT = 60 * 10

GDAL_LIBRARY_PATH = env.str(var='GDAL_LIBRARY_PATH', default=str(find_library('gdal')))

INDEX_NOW_KEY = env.str(var='INDEX_NOW_KEY', default='insecure_index_now_key')  # от 8 до 128 символов

RUSSIA_TIMEZONES = (
    'Europe/Kaliningrad',
    'Europe/Moscow',
    'Europe/Kirov',
    'Europe/Volgograd',
    'Europe/Simferopol',
    'Europe/Astrakhan',
    'Europe/Saratov',
    'Europe/Ulyanovsk',
    'Europe/Samara',
    'Asia/Yekaterinburg',
    'Asia/Omsk',
    'Asia/Novosibirsk',
    'Asia/Barnaul',
    'Asia/Tomsk',
    'Asia/Krasnoyarsk',
    'Asia/Irkutsk',
    'Asia/Chita',
    'Asia/Yakutsk',
    'Asia/Khandyga',
    'Asia/Vladivostok',
    'Asia/Ust-Nera',
    'Asia/Sakhalin',
    'Asia/Magadan',
    'Asia/Srednekolymsk',
    'Asia/Kamchatka',
    'Asia/Anadyr',
)

SETTINGS_PUBLIC_KEYS = (
    'DEBUG',
    'PREFIX',
    'DOMAIN',
    'ENVIRONMENT',
    'TIME_ZONE',
    'LANGUAGE_CODE',
    'USE_TZ',
    'USE_I18N',
    'ACCOUNT_LOGIN_METHODS',
    'ACCOUNT_SIGNUP_FIELDS',
    'HEADLESS_FRONTEND_URLS',
    'MFA_SUPPORTED_TYPES',
    'RUSSIA_TIMEZONES',
)

# Logging settings

LOG_LEVEL = env.str(var='LOG_LEVEL', default='WARNING' if DEBUG else 'INFO').upper()
LOG_SERVICE_NAME = env.str(var='LOG_SERVICE_NAME', default='django')
LOG_FORMAT = env.str(var='LOG_FORMAT', default='text')


class ServiceNameFilter(logging.Filter):
    def filter(self, record):
        record.service_name = LOG_SERVICE_NAME
        return True


class RequestContextFilter(logging.Filter):
    IGNORED_PATH_PREFIXES = ('/api/health/',)

    def filter(self, record):
        request = getattr(record, 'request', None)

        path = getattr(request, 'path', '')
        if path.startswith(self.IGNORED_PATH_PREFIXES):
            return False

        user = getattr(request, 'user', None)

        record.user_id = getattr(user, 'id', None) if getattr(user, 'is_authenticated', False) else '-'
        record.request_id = getattr(request, 'request_id', None) or '-'
        record.client_ip = getattr(request, 'client_ip', None) or '-'
        if path:
            record.path = path
            record.method = getattr(request, 'method', None)

        return True


LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'service_name': {
            '()': ServiceNameFilter,
        },
        'request_context': {
            '()': RequestContextFilter,
        },
        'require_debug_false': {
            '()': 'django.utils.log.RequireDebugFalse',
        },
        'skip_request_errors_without_traceback': {
            '()': 'project.error_reporting.SkipRequestErrorsWithoutTraceback',
        },
    },
    'formatters': {
        'structured': {
            '()': 'project.log_formatters.StructuredLogFormatter',
        },
        'console': {
            'format': '%(asctime)s | %(levelname)s | %(service_name)s | %(name)s | %(message)s',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
        'request': {
            'format': (
                '%(asctime)s | %(levelname)s | %(service_name)s | %(name)s | '
                'request_id=%(request_id)s | client_ip=%(client_ip)s | user_id=%(user_id)s | %(message)s'
            ),
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'structured' if LOG_FORMAT == 'json' else 'console',
            'filters': ['service_name'],
            'stream': 'ext://sys.stdout',
        },
        'request_console': {
            'class': 'logging.StreamHandler',
            'formatter': 'structured' if LOG_FORMAT == 'json' else 'request',
            'filters': ['service_name', 'request_context'],
            'stream': 'ext://sys.stdout',
        },
        'mail_admins': {
            'level': 'ERROR',
            'class': 'django.utils.log.AdminEmailHandler',
            'filters': ['require_debug_false', 'skip_request_errors_without_traceback'],
            'include_html': False,
            'reporter_class': 'project.error_reporting.TracebackExceptionReporter',
        },
        'telegram_errors': {
            'level': 'ERROR',
            'class': 'project.error_reporting.TelegramErrorHandler',
            'filters': ['require_debug_false', 'skip_request_errors_without_traceback'],
        },
    },
    'root': {
        'handlers': ['console', 'mail_admins', 'telegram_errors'],
        'level': LOG_LEVEL,
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'mail_admins', 'telegram_errors'],
            'level': LOG_LEVEL,
            'propagate': False,
        },
        'django.server': {
            'handlers': ['request_console', 'mail_admins', 'telegram_errors'],
            'level': LOG_LEVEL,
            'propagate': False,
        },
        'django.request': {
            'handlers': ['request_console', 'mail_admins', 'telegram_errors'],
            'level': LOG_LEVEL,
            'propagate': False,
        },
        'celery': {
            'handlers': ['console', 'mail_admins', 'telegram_errors'],
            'level': LOG_LEVEL,
            'propagate': False,
        },
        'celery.task': {
            'handlers': ['console', 'mail_admins', 'telegram_errors'],
            'level': LOG_LEVEL,
            'propagate': False,
        },
        'httpx': {
            'handlers': ['console', 'mail_admins', 'telegram_errors'],
            'level': 'WARNING',
            'propagate': False,
        },
        'httpcore': {
            'handlers': ['console', 'mail_admins', 'telegram_errors'],
            'level': LOG_LEVEL,
            'propagate': False,
        },
        'suppliers': {
            'handlers': ['console', 'mail_admins', 'telegram_errors'],
            'level': LOG_LEVEL,
            'propagate': False,
        },
        'pymorphy3.opencorpora_dict.wrapper': {
            'handlers': ['console', 'mail_admins', 'telegram_errors'],
            'level': 'WARNING',
            'propagate': False,
        },
    },
}

# Orbit

ORBIT_CONFIG = {
    'ENABLED': USE_ORBIT,
    'STORAGE_LIMIT': 10_000,
    'AUTH_CHECK': lambda request: request.user.is_superuser,
    'IGNORE_PATHS': ['__debug__', 'prometheus/', '/orbit/', '/static/', '/media/'],
    'MCP_ENABLED': False,
    'WATCHER_FAIL_SILENTLY': True,  # Заглушать ошибки orbit
}


# DJ Panel Settings

DJ_REDIS_PANEL_SETTINGS = {
    'ALLOW_KEY_DELETE': False,
    'ALLOW_KEY_EDIT': False,
    'ALLOW_TTL_UPDATE': False,
    'CURSOR_PAGINATED_SCAN': False,
    'CURSOR_PAGINATED_COLLECTIONS': False,
    'socket_timeout': 5.0,
    'socket_connect_timeout': 5.0,
    'INSTANCES': {
        'local_redis': {
            'description': 'Redis Instance',
            'host': REDIS_HOST,
            'port': REDIS_PORT,
            'password': REDIS_PASSWORD,
            'features': {
                'ALLOW_KEY_EDIT': True,
                'ALLOW_KEY_DELETE': True,
                'ALLOW_TTL_UPDATE': True,
                'CURSOR_PAGINATED_SCAN': True,
                'CURSOR_PAGINATED_COLLECTIONS': True,
            },
        },
    },
}


# Other settings

SRID = 4326  # система GPS координат, с gis данными работаем в ней

YANDEX_MAPS_USE = env.bool(var='YANDEX_MAPS_USE', default=False)
YANDEX_MAPS_API_KEY = env.str(var='YANDEX_MAPS_API_KEY', default='')

GIS2_MAPS_API_KEY = env.str(var='GIS2_MAPS_API_KEY', default='')
GEOAPIFY_MAPS_API_KEY = env.str(var='GEOAPIFY_MAPS_API_KEY', default='')

CDEK_SYNC_COUNTRY_CODES = tuple(env.list(var='CDEK_SYNC_COUNTRY_CODES', default=['RU']))

DATA_UPLOAD_MAX_NUMBER_FIELDS = 10_000

from .unfold import *  # noqa: F403, E402
from .constance import *  # noqa: F403, E402


with contextlib.suppress(ImportError):
    from .settings_local import *  # noqa: F403
