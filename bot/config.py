"""Конфигурация Telegram-бота.

Чувствительные значения (BOT_TOKEN) можно положить в .env в корне репо —
они подхватятся через python-dotenv. Вебхуки Bitrix24 задаются per-user
через CLIENT_FIELDS_JSON, а не глобально.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"

try:
    from dotenv import load_dotenv

    load_dotenv(_ENV_PATH, override=True)
except ImportError:
    pass


BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")

# Белый список chat_id. Пользователи вне списка получают «Нет доступа».
# Задаётся через .env: ALLOWED_USERS=123456789,987654321
# Пустой список = доступ заблокирован у всех (безопасный дефолт).
ALLOWED_USERS: list[int] = [
    int(x.strip()) for x in os.getenv("ALLOWED_USERS", "").split(",") if x.strip()
]

# Глобальный dry-run: парсер не запускает Chrome, а возвращает фейковый CSV.
# Bitrix всегда работает через stub. Удобно для отладки диалога без скрейпинга.
DRY_RUN: bool = os.getenv("BOT_DRY_RUN", "").lower() in ("1", "true", "yes")
ALLOW_INSECURE_NO_SANDBOX: bool = os.getenv("ALLOW_INSECURE_NO_SANDBOX", "").lower() in ("1", "true", "yes")

# Headless-режим Chrome. На локальной машине лучше False (окно видно, 2GIS видит реальный viewport).
# На сервере без графического дисплея — обязательно True.
BOT_HEADLESS: bool = os.getenv("BOT_HEADLESS", "").lower() in ("1", "true", "yes")

# Rate limit (на авторизованных юзеров)
RATE_LIMIT_REQUESTS: int = 5
RATE_LIMIT_WINDOW: int = 60

# Глобальный budget для активных браузеров на весь процесс.
MAX_PARALLEL_CITIES: int = 3

# Безопасные лимиты боевого режима.
MAX_URLS_PER_JOB: int = 10
MAX_RECORDS_PER_URL: int = 10000
MAX_TOTAL_RECORDS: int = 50000
PARSE_JOB_TIMEOUT_SECONDS: int = 4 * 60 * 60   # 4 часа
BITRIX_PUSH_TIMEOUT_SECONDS: int = 2 * 60 * 60  # 2 часа
PENDING_RESULT_TTL_SECONDS: int = 60 * 60        # 1 час

# Фильтрация колонок итогового CSV по chat_id.
# Если chat_id отсутствует — отдаём все колонки.
# Порядок ключей в "fields" определяет порядок колонок в выходном CSV.
# Задаётся через .env: CLIENT_FIELDS_JSON={"123456789": {"fields": "all"}}
_client_fields_raw = os.getenv("CLIENT_FIELDS_JSON", "")


def _load_client_fields(raw: str) -> tuple[dict[int, dict], str | None]:
    if not raw:
        return {}, None

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        return {}, f'CLIENT_FIELDS_JSON содержит некорректный JSON: {e}'

    if not isinstance(parsed, dict):
        return {}, 'CLIENT_FIELDS_JSON должен быть JSON-объектом вида {"chat_id": {...}}'

    fields: dict[int, dict] = {}
    invalid_entries: list[str] = []
    for key, value in parsed.items():
        try:
            chat_id = int(key)
        except (TypeError, ValueError):
            invalid_entries.append(f'ключ {key!r} не является chat_id')
            continue
        if not isinstance(value, dict):
            invalid_entries.append(f'значение для chat_id={chat_id} должно быть объектом')
            continue
        fields[chat_id] = value

    if invalid_entries:
        return {}, '; '.join(invalid_entries)

    return fields, None


CLIENT_FIELDS, CLIENT_FIELDS_ERROR = _load_client_fields(_client_fields_raw)
MISSING_CLIENT_FIELDS_USERS: list[int] = [
    chat_id for chat_id in ALLOWED_USERS if chat_id not in CLIENT_FIELDS
]

def _env_permissions_error() -> str | None:
    if os.name == 'nt' or not _ENV_PATH.is_file():
        return None

    mode = _ENV_PATH.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        return (
            f'Файл {_ENV_PATH} доступен группе/другим пользователям. '
            'Установи права 600 перед запуском в проде.'
        )
    return None


def validate_runtime_config() -> None:
    errors: list[str] = []
    if CLIENT_FIELDS_ERROR:
        errors.append(CLIENT_FIELDS_ERROR)
    if MISSING_CLIENT_FIELDS_USERS:
        missing = ', '.join(str(x) for x in MISSING_CLIENT_FIELDS_USERS)
        errors.append(
            'Для каждого ALLOWED_USERS нужен явный CLIENT_FIELDS_JSON mapping. '
            f'Отсутствуют chat_id: {missing}'
        )
    permission_error = _env_permissions_error()
    if permission_error:
        errors.append(permission_error)
    if errors:
        raise RuntimeError('Ошибка security-конфигурации бота: ' + ' | '.join(errors))
