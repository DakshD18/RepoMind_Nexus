"""
Django settings for RepoMind project.
"""

from pathlib import Path
from datetime import timedelta
import os
import re
import sys
import warnings
from urllib.parse import quote, unquote
import dj_database_url
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent


# Security
SECRET_KEY = os.getenv('SECRET_KEY', 'django-insecure-change-this-in-production')
DEBUG = os.getenv('DEBUG', 'True') == 'True'

ALLOWED_HOSTS = [h.strip() for h in os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1,0.0.0.0,testserver').split(',') if h.strip()]
if DEBUG:
    for dev_host in ['localhost', '127.0.0.1', '0.0.0.0', 'testserver', '*']:
        if dev_host not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(dev_host)
RENDER_EXTERNAL_HOSTNAME = os.getenv('RENDER_EXTERNAL_HOSTNAME')
if RENDER_EXTERNAL_HOSTNAME and RENDER_EXTERNAL_HOSTNAME not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)
if '.onrender.com' not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append('.onrender.com')


# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Third-party
    'rest_framework',
    'rest_framework_simplejwt',
    'corsheaders',

    # Local apps
    'authentication',
    'repositories',
    'parser',
    'dashboard',
    'embeddings',
    'rag',
    'memory',
    'impact',
    'health',
    'productivity',
    'architecture',
    'agent',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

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
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'


def _sanitize_database_url(url: str) -> str:
    """
    Sanitize and URL-encode credentials in a database URL so special characters
    or inadvertent literal brackets [password] do not raise ParseError.
    """
    if not url:
        return ''
    cleaned = url.strip().strip('"').strip("'")
    match = re.match(r'^(postgres(?:ql)?://)([^:]+):(.*)@([^/@:]+(?::\d+)?(?:/.*)?)$', cleaned)
    if match:
        prefix, user, raw_password, rest = match.groups()
        if raw_password.startswith('[') and raw_password.endswith(']'):
            raw_password = raw_password[1:-1]
        encoded_password = quote(unquote(raw_password), safe='')
        return f'{prefix}{user}:{encoded_password}@{rest}'
    return cleaned


# Database
# Priority 1: DATABASE_URL (Standard for Supabase, Neon, Render, Railway)
DATABASE_URL = os.getenv('DATABASE_URL')
_DB_NAME = os.getenv('DB_NAME', '')

if DATABASE_URL:
    try:
        sanitized_db_url = _sanitize_database_url(DATABASE_URL)
        _is_local_db = bool(
            re.search(r'@(localhost|127\.0\.0\.1|db)(:|/|$)', sanitized_db_url)
        ) or 'sslmode=disable' in sanitized_db_url.lower()
        _ssl_require = os.getenv('DB_SSL_REQUIRE', 'False' if _is_local_db else 'True').lower() == 'true'
        DATABASES = {
            'default': dj_database_url.config(
                default=sanitized_db_url,
                conn_max_age=600,
                conn_health_checks=True,
                ssl_require=_ssl_require,
            )
        }
    except Exception as e:
        warnings.warn(f"Failed to parse DATABASE_URL ({e}). Falling back to SQLite.")
        DATABASES = {
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': BASE_DIR / 'db.sqlite3',
                'OPTIONS': {
                    'timeout': 30,
                },
            }
        }
elif _DB_NAME:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': _DB_NAME,
            'USER': os.getenv('DB_USER', 'repomind'),
            'PASSWORD': os.getenv('DB_PASSWORD', 'repomind_secret'),
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '5432'),
        }
    }
else:
    # Local SQLite fallback (no pgvector; Python-side cosine search used instead)
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
            'OPTIONS': {
                'timeout': 30,
            },
        }
    }

REDIS_CACHE_URL = os.getenv('REDIS_CACHE_URL', '').strip()
_RUNNING_TESTS = 'test' in sys.argv

if REDIS_CACHE_URL and not _RUNNING_TESTS:
    CACHES = {
        'default': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': REDIS_CACHE_URL,
            'TIMEOUT': 3600,
            'OPTIONS': {
                'CLIENT_CLASS': 'django_redis.client.DefaultClient',
                'IGNORE_EXCEPTIONS': True,
            },
        }
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'repomind-cache',
            'TIMEOUT': 3600,
        }
    }

# Celery / Redis Async Task Queue (Phase 7A)
CELERY_BROKER_URL = os.getenv('REDIS_BROKER_URL', 'redis://localhost:6379/0')
CELERY_RESULT_BACKEND = os.getenv('REDIS_RESULT_URL', 'redis://localhost:6379/1')
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_TASK_SOFT_TIME_LIMIT = 300
CELERY_TASK_TIME_LIMIT = 360
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_ALWAYS_EAGER = os.getenv('CELERY_TASK_ALWAYS_EAGER', 'False').lower() == 'true'
USE_ASYNC_INDEXING = os.getenv('USE_ASYNC_INDEXING', 'False').lower() == 'true'


# Django REST Framework
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
}


# JWT Settings
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=int(os.getenv('JWT_ACCESS_TOKEN_LIFETIME_MINUTES', 60))),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=int(os.getenv('JWT_REFRESH_TOKEN_LIFETIME_DAYS', 7))),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': False,
    'AUTH_HEADER_TYPES': ('Bearer',),
}


# CORS
CORS_ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv(
        'CORS_ALLOWED_ORIGINS',
        'http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174,http://localhost:3000,http://127.0.0.1:3000,http://localhost:8000,http://127.0.0.1:8000'
    ).split(',')
    if o.strip()
]
CORS_ALLOWED_ORIGIN_REGEXES = [
    r'^http://(localhost|127\.0\.0\.1)(:\d+)?$',
    r'^https://.*\.vercel\.app$',
]
CORS_ALLOW_CREDENTIALS = True


# Google OAuth
GOOGLE_CLIENT_ID = os.getenv('GOOGLE_CLIENT_ID', '')

# GitHub OAuth
GITHUB_CLIENT_ID = os.getenv('GITHUB_CLIENT_ID', '')
GITHUB_CLIENT_SECRET = os.getenv('GITHUB_CLIENT_SECRET', '')


# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]


# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True


# Static & Media files
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'


# Cloned repositories path (ensured on startup)
CLONED_REPOS_DIR = BASE_DIR / 'cloned_repositories'
CLONED_REPOS_DIR.mkdir(parents=True, exist_ok=True)


# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
