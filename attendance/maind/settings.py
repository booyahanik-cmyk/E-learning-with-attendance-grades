"""
Django settings for Cobra Coaching project.
"""

from pathlib import Path
import os
import sys

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Ensure both BASE_DIR (attendance) and parent (workspace root) are in sys.path
for p in (str(BASE_DIR.parent), str(BASE_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


# Simple helper to load key=value from .env without external dependencies
def _load_env_file(env_path):
    if env_path.is_file():
        with open(env_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k not in os.environ:
                    os.environ[k] = v


# attendance/.env is authoritative; root .env provides fallback values only for keys not set there.
_load_env_file(BASE_DIR / '.env')
_load_env_file(BASE_DIR.parent / '.env')

def _env_bool(name, default=False):
    val = os.environ.get(name)
    if val is None or val.strip() == '':
        return default
    return val.strip().lower() in ('true', '1', 'yes')


def _env_list(name):
    raw = os.environ.get(name, '')
    return [item.strip() for item in raw.split(',') if item.strip()]


# Quick-start development settings - unsuitable for production
DEBUG = _env_bool('DJANGO_DEBUG', default=True)

DEV_SECRET_KEY = 'django-insecure-dev-only-change-me-cobra-coaching-academic-platform'
SECRET_KEY = os.environ.get('SECRET_KEY', '').strip()

if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = DEV_SECRET_KEY
    else:
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured("SECRET_KEY environment variable must be set in production mode.")
elif not DEBUG and (
    SECRET_KEY == DEV_SECRET_KEY
    or SECRET_KEY.startswith('django-insecure-')
    or len(SECRET_KEY) < 50
    or len(set(SECRET_KEY)) < 5
):
    from django.core.exceptions import ImproperlyConfigured
    raise ImproperlyConfigured(
        "SECRET_KEY must be a strong, unique random value (>= 50 chars, >= 5 unique chars, "
        "not 'django-insecure-*') when DJANGO_DEBUG=False."
    )

# ALLOWED_HOSTS configuration
ALLOWED_HOSTS = _env_list('ALLOWED_HOSTS')
if not ALLOWED_HOSTS:
    if DEBUG:
        ALLOWED_HOSTS = ['127.0.0.1', 'localhost', 'testserver']
    else:
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured("ALLOWED_HOSTS environment variable must be explicitly configured in production.")

# HTTPS, Proxy SSL, Cookie, CSRF & HSTS Security (environment-driven; safe defaults for local dev vs production)
CSRF_TRUSTED_ORIGINS = _env_list('CSRF_TRUSTED_ORIGINS')
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SECURE = _env_bool('SESSION_COOKIE_SECURE', default=(not DEBUG))
CSRF_COOKIE_SECURE = _env_bool('CSRF_COOKIE_SECURE', default=(not DEBUG))
SECURE_SSL_REDIRECT = _env_bool('SECURE_SSL_REDIRECT', default=(not DEBUG))

if _env_bool('USE_X_FORWARDED_PROTO', default=(not DEBUG)):
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

_default_hsts_seconds = 0 if DEBUG else 3600
try:
    SECURE_HSTS_SECONDS = int(os.environ.get('SECURE_HSTS_SECONDS', '').strip() or _default_hsts_seconds)
except ValueError:
    SECURE_HSTS_SECONDS = _default_hsts_seconds

if DEBUG and os.environ.get('SECURE_HSTS_SECONDS', '').strip() == '':
    SECURE_HSTS_SECONDS = 0

SECURE_HSTS_INCLUDE_SUBDOMAINS = (
    _env_bool('SECURE_HSTS_INCLUDE_SUBDOMAINS', default=False) if SECURE_HSTS_SECONDS > 0 else False
)
SECURE_HSTS_PRELOAD = (
    _env_bool('SECURE_HSTS_PRELOAD', default=False) if SECURE_HSTS_SECONDS > 0 else False
)
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = 'same-origin'
X_FRAME_OPTIONS = 'DENY'


# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'attendance',
    'grades',
    'learnsphere',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'maind.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'attendance.context_processors.pending_corrections',
            ],
        },
    },
]

WSGI_APPLICATION = 'maind.wsgi.application'


# Database
# https://docs.djangoproject.com/en/6.0/ref/settings/#databases

DATABASE_URL = os.environ.get('DATABASE_URL', '').strip()

if DATABASE_URL:
    import dj_database_url
    DATABASES = {
        'default': dj_database_url.parse(
            DATABASE_URL,
            conn_max_age=600,
            conn_health_checks=True,
            ssl_require=not DEBUG,
        )
    }
else:
    # Keep MySQL as the local-development default. Production can use DATABASE_URL
    # (for example, a Neon PostgreSQL connection string) without changing local .env files.
    DB_ENGINE = os.environ.get('DB_ENGINE', 'django.db.backends.mysql')
    DB_NAME = os.environ.get('DB_NAME', 'attendance_db')
    DB_USER = os.environ.get('DB_USER', 'root')
    DB_PASSWORD = os.environ.get('DB_PASSWORD', '')
    DB_HOST = os.environ.get('DB_HOST', '127.0.0.1')
    DB_PORT = os.environ.get('DB_PORT', '3306')

    if not DEBUG and DB_ENGINE == 'django.db.backends.mysql' and not DB_PASSWORD:
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured("DB_PASSWORD must be configured for MySQL in production mode.")

    DATABASES = {
        'default': {
            'ENGINE': DB_ENGINE,
            'NAME': DB_NAME,
            'USER': DB_USER,
            'PASSWORD': DB_PASSWORD,
            'HOST': DB_HOST,
            'PORT': DB_PORT,
            'OPTIONS': {'charset': 'utf8mb4'} if 'mysql' in DB_ENGINE else {},
        }
    }

# Custom User model
AUTH_USER_MODEL = 'attendance.User'

AUTHENTICATION_BACKENDS = [
    'attendance.backends.EmailOrUsernameModelBackend',
    'django.contrib.auth.backends.ModelBackend',
]

# The login page is the site root. Role-based routing is handled in RoleLoginView.
LOGIN_URL = '/'
LOGOUT_REDIRECT_URL = '/'


# Password validation
# https://docs.djangoproject.com/en/6.0/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/6.0/topics/i18n/

LANGUAGE_CODE = 'en-us'

# Institutional timezone for displayed dates and deadlines
TIME_ZONE = 'Asia/Kolkata'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.0/howto/static-files/

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [
    BASE_DIR / 'static',
]

STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

# Email configuration (SMTP Gmail via environment variables)
EMAIL_BACKEND = os.environ.get(
    'EMAIL_BACKEND',
    'django.core.mail.backends.smtp.EmailBackend'
).strip()
EMAIL_HOST = os.environ.get('EMAIL_HOST', 'smtp.gmail.com').strip()
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', 587))
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', 'coachingcobra@gmail.com').strip()
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '').strip()
EMAIL_USE_TLS = os.environ.get('EMAIL_USE_TLS', 'True').strip().lower() in ('true', '1', 'yes')
EMAIL_USE_SSL = os.environ.get('EMAIL_USE_SSL', 'False').strip().lower() in ('true', '1', 'yes')
DEFAULT_FROM_EMAIL = os.environ.get(
    'DEFAULT_FROM_EMAIL',
    'Cobra Coaching <coachingcobra@gmail.com>'
).strip()
EMAIL_TIMEOUT = int(os.environ.get('EMAIL_TIMEOUT', 20))
APP_BASE_URL = os.environ.get('APP_BASE_URL', '').strip().rstrip('/')

# Attendance Correction system settings
ATTENDANCE_CORRECTION_WINDOW_DAYS = int(os.environ.get('ATTENDANCE_CORRECTION_WINDOW_DAYS', 7))
ATTENDANCE_BATCH_MINUTES = int(os.environ.get('ATTENDANCE_BATCH_MINUTES', 30))
ATTENDANCE_LINK_EXPIRY_HOURS = int(os.environ.get('ATTENDANCE_LINK_EXPIRY_HOURS', 48))
REQUIRE_AUTHENTICATED_REVIEW = os.environ.get('REQUIRE_AUTHENTICATED_REVIEW', 'False').lower() in ('true', '1')
