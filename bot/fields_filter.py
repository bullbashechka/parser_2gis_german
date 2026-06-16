"""Фильтрация колонок CSV по chat_id.

Каждый клиент видит свой набор полей. Если chat_id отсутствует
в CLIENT_FIELDS либо в его записи указано "fields": "all" — отдаём
все исходные поля без изменений.
"""
from __future__ import annotations

from typing import Mapping

from .config import ALLOWED_USERS, CLIENT_FIELDS, CLIENT_FIELDS_ERROR


def get_bitrix_webhook(chat_id: int) -> str:
    """Вернуть персональный вебхук Bitrix24 для chat_id.

    Возвращает пустую строку если вебхук не задан — глобального fallback нет.
    """
    cfg = CLIENT_FIELDS.get(chat_id)
    if cfg:
        return cfg.get('bitrix_webhook', '').strip()
    return ''


def is_admin(chat_id: int) -> bool:
    """True если у chat_id выставлен `"role": "admin"` в CLIENT_FIELDS_JSON."""
    cfg = CLIENT_FIELDS.get(chat_id) or {}
    return str(cfg.get('role', '')).strip().lower() == 'admin'


def get_allowed_fields(chat_id: int) -> list[str] | None:
    """Возвращает упорядоченный список разрешённых колонок,
    либо None если фильтр не настроен (= отдать все)."""
    if CLIENT_FIELDS_ERROR:
        return []
    if chat_id in ALLOWED_USERS and chat_id not in CLIENT_FIELDS:
        return []
    cfg = CLIENT_FIELDS.get(chat_id)
    if not cfg:
        return None
    fields = cfg.get('fields')
    if fields == 'all':
        return None
    if not isinstance(fields, list) or not fields:
        return []
    return [str(field) for field in fields]


def filter_fields(row: Mapping[str, str], chat_id: int) -> dict[str, str]:
    """Оставить в строке только разрешённые колонки.

    Порядок ключей в выдаче — порядок из CLIENT_FIELDS (важен для CSV).
    """
    allowed = get_allowed_fields(chat_id)
    if allowed is None:
        return dict(row)
    return {k: row.get(k, '') for k in allowed}
