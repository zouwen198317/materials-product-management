"""Local defaults and environment-based deployment settings."""
import os
from pathlib import Path

from django.core.management.utils import get_random_secret_key

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get('APP_DATA_DIR', BASE_DIR / '.local')).expanduser().resolve()
PRODUCTION = os.environ.get('APP_ENV') == 'production'
DEBUG = not PRODUCTION


def env_list(name, default=''):
    return [part.strip() for part in os.environ.get(name, default).split(',') if part.strip()]


if PRODUCTION:
    SECRET_KEY = os.environ['DJANGO_SECRET_KEY']
    ALLOWED_HOSTS = env_list('ALLOWED_HOSTS')
    CSRF_TRUSTED_ORIGINS = env_list('CSRF_TRUSTED_ORIGINS')
else:
    DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    secret_file = DATA_DIR / 'development.key'
    try:
        descriptor = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(descriptor, 'w') as file:
            file.write(get_random_secret_key())
    SECRET_KEY = secret_file.read_text()
    ALLOWED_HOSTS = env_list('ALLOWED_HOSTS', 'localhost,127.0.0.1,[::1]')
    CSRF_TRUSTED_ORIGINS = []

INSTALLED_APPS = [
    'config.factory_admin_apps.FactoryAdminConfig',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'accounts', 'inventory', 'projects', 'finance',
]
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'inventory.audit_middleware.AuditRequestMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]
ROOT_URLCONF = 'config.urls'
WSGI_APPLICATION = 'config.wsgi.application'
TEMPLATES = [{
    'BACKEND': 'django.template.backends.django.DjangoTemplates',
    'DIRS': [BASE_DIR / 'templates'],
    'APP_DIRS': True,
    'OPTIONS': {'context_processors': [
        'django.template.context_processors.debug',
        'django.template.context_processors.request',
        'django.contrib.auth.context_processors.auth',
        'django.contrib.messages.context_processors.messages',
        'config.context_processors.site_info',
        'config.factory_context_processors.department_navigation_context',
    ]},
}]

DEPLOY_SITE_ID = 'factory'
SITE_NAME = os.environ.get('SITE_NAME', '物料和产品管理系统')
SITE_SUBTITLE = '工厂业务管理'
COMPANY_NAME = os.environ.get('COMPANY_NAME', '')
COMPANY_ADDRESS = os.environ.get('COMPANY_ADDRESS', '')
COMPANY_PHONE = os.environ.get('COMPANY_PHONE', '')
LABEL_FONT_PATH = os.environ.get('LABEL_FONT_PATH', '/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc')
LABEL_FONT_INDEX = int(os.environ.get('LABEL_FONT_INDEX', '2'))

if PRODUCTION:
    DATABASES = {'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.environ['DB_NAME'],
        'USER': os.environ['DB_USER'],
        'PASSWORD': os.environ['DB_PASSWORD'],
        'HOST': os.environ.get('DB_HOST', '127.0.0.1'),
        'PORT': os.environ.get('DB_PORT', '5432'),
        'CONN_MAX_AGE': 60,
    }}
else:
    DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': DATA_DIR / 'app.sqlite3'}}

AUTH_USER_MODEL = 'accounts.User'
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 10}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]
LANGUAGE_CODE = 'zh-hans'
TIME_ZONE = os.environ.get('APP_TIME_ZONE', 'Asia/Shanghai')
USE_I18N = True
USE_TZ = False
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
STATIC_URL = '/static/'
STATIC_ROOT = Path(os.environ.get('APP_STATIC_ROOT', DATA_DIR / 'staticfiles'))
MEDIA_URL = '/media/'
MEDIA_ROOT = DATA_DIR / 'media'
FINANCE_FILE_ROOT = DATA_DIR / 'finance-private'
PRODUCT_PLAN_FILE_ROOT = FINANCE_FILE_ROOT / 'product-plans'
SUGGESTION_ATTACHMENT_ROOT = DATA_DIR / 'suggestion-private'
MESSAGE_ATTACHMENT_ROOT = DATA_DIR / 'message-private'
FACTORY_FX_CACHE_DIR = DATA_DIR / 'fx-cache'

LOGIN_URL = '/accounts/login/'
LOGIN_REDIRECT_URL = '/workspace/'
LOGOUT_REDIRECT_URL = LOGIN_URL
LOGIN_IGNORE_NEXT = True
ALLOW_SELF_REGISTER = os.environ.get('ALLOW_SELF_REGISTER', '0') == '1'
SESSION_COOKIE_NAME = 'factory_sessionid'
CSRF_COOKIE_NAME = 'factory_csrftoken'
SESSION_COOKIE_AGE = 12 * 3600
SESSION_SAVE_EVERY_REQUEST = True
SESSION_COOKIE_SECURE = PRODUCTION
CSRF_COOKIE_SECURE = PRODUCTION
SECURE_SSL_REDIRECT = PRODUCTION
SECURE_HSTS_SECONDS = 31536000 if PRODUCTION else 0
if PRODUCTION and os.environ.get('TRUST_HTTPS_PROXY') == '1':
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
X_FRAME_OPTIONS = 'DENY'
DATA_UPLOAD_MAX_MEMORY_SIZE = 120 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
