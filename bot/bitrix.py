"""Клиент Bitrix24 с дедупликацией по предзагрузке.

Если webhook_url пуст или включён DRY_RUN — клиент работает в режиме
заглушки: данные пишутся в bot/stub_output.json (JSONL) и логируются в stderr.

Дедупликация по `2GIS URL`: каждый лид сохраняется с custom-полем
UF_CRM_1779434448 (создаётся вручную в Bitrix-портале, тип «Строка»).
Перед отправкой бот загружает все значения этого поля из CRM, и для
каждого нового лида проверяет, не было ли уже его 2GIS-карточки. Это
позволяет:
  • разделять филиалы сети с общим колл-центром (у каждого свой URL);
  • не плодить дубли при повторных парсингах того же города.

Если у клиента другой Bitrix-портал, символьный код custom-поля будет
другим — поменяй константу `_PARSER_URL_FIELD` (или вынеси в per-user
конфиг через CLIENT_FIELDS_JSON, если клиентов станет больше одного).
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse as _urlparse

import requests

from .config import DRY_RUN
from .error_collector import error_collector
from parser_2gis.paths import user_path as _user_path

# Безопасный интервал между запросами: 0.6с = ~1.6 req/s (лимит 2 req/s)
_REQUEST_INTERVAL = 1.0
# Максимум повторов при 503/429
_MAX_RETRIES = 3

_STUB_FILE = _user_path() / 'stub_output.json'
_STUB_MAX_BYTES = 10 * 1024 * 1024  # 10 MB — ротация stub-файла

_ALLOWED_BITRIX_SUFFIXES = (
    '.bitrix24.ru', '.bitrix24.com', '.bitrix24.kz',
    '.bitrix24.ua', '.bitrix24.by', '.bitrix24.kg',
)

# Символьный код custom-поля «2GIS URL» в Bitrix24-портале.
# Создаётся вручную (CRM → Настройки → Настройки форм и отчётов →
# Пользовательские поля → Лид). Bitrix присваивает код вида
# UF_CRM_<timestamp> автоматически — у каждого портала свой.
_PARSER_URL_FIELD = 'UF_CRM_1779434448'


class BitrixClient:
    def __init__(self, webhook_url: str) -> None:
        self.webhook_url = webhook_url.rstrip('/')
        self.use_stub = DRY_RUN or not bool(self.webhook_url)
        if self.webhook_url:
            _parsed = _urlparse(self.webhook_url)
            if _parsed.scheme != 'https':
                raise ValueError(f'Webhook URL должен использовать HTTPS, получено: {_parsed.scheme!r}')
            _host = _parsed.hostname or ''
            if not any(_host == s.lstrip('.') or _host.endswith(s) for s in _ALLOWED_BITRIX_SUFFIXES):
                raise ValueError(f'Небезопасный Bitrix webhook URL: {_host!r}')
        if self.use_stub:
            logging.getLogger('bitrix').warning(
                '⚠️ BITRIX работает в режиме ЗАГЛУШКИ. '
                'Данные пишутся в %s, в Bitrix НЕ отправляются. '
                'Задайте per-user bitrix_webhook в CLIENT_FIELDS_JSON для боевого режима.',
                _STUB_FILE.name,
            )

    # ---------- low-level ----------

    def _stub_request(self, method: str, payload: dict) -> dict:
        stub_record = {
            'timestamp': datetime.now().isoformat(),
            'method': method,
            'would_send_to': f'<bitrix_webhook>/{method}.json',
            'payload_summary': {'fields_count': len(payload.get('fields', {}))},
            'stub_response': {'result': 'STUB_OK', 'stub': True},
        }
        try:
            if _STUB_FILE.exists() and _STUB_FILE.stat().st_size > _STUB_MAX_BYTES:
                _STUB_FILE.replace(_STUB_FILE.with_suffix('.json.bak'))
            with open(_STUB_FILE, 'a', encoding='utf-8') as f:
                f.write(json.dumps(stub_record, ensure_ascii=False) + '\n')
        except Exception as e:
            error_collector.capture('bitrix_stub', e)

        logging.getLogger('bitrix').info(
            '[BITRIX STUB] %s | Данные записаны в %s | fields=%d',
            method, _STUB_FILE.name, len(payload.get('fields', {})),
        )
        return stub_record['stub_response']

    def _real_request(self, method: str, payload: dict) -> dict:
        url = f'{self.webhook_url}/{method}.json'
        for attempt in range(1, _MAX_RETRIES + 1):
            time.sleep(_REQUEST_INTERVAL)
            try:
                response = requests.post(url, json=payload, timeout=10, allow_redirects=False)
            except requests.RequestException as e:
                raise RuntimeError(f'Bitrix request failed for {method}') from e
            if response.status_code in (429, 503):
                wait = _REQUEST_INTERVAL * 2 ** attempt
                logging.getLogger('bitrix').warning(
                    f'[BITRIX] Лимит запросов ({response.status_code}), ждём {wait:.1f}с (попытка {attempt}/{_MAX_RETRIES})'
                )
                time.sleep(wait)
                continue
            if response.is_redirect:
                raise RuntimeError(f'Bitrix redirect rejected for {method}')
            if response.status_code >= 400:
                raise RuntimeError(f'Bitrix HTTP {response.status_code} for {method}')
            try:
                return response.json()
            except ValueError as e:
                raise RuntimeError(f'Bitrix invalid JSON for {method}') from e
        raise RuntimeError(f'Bitrix retry budget exceeded for {method}')

    def _request(self, method: str, payload: dict) -> dict:
        if self.use_stub:
            return self._stub_request(method, payload)
        return self._real_request(method, payload)

    # ---------- admin / rollback ----------

    _PARSER_SOURCE_DESCRIPTION = 'Парсер 2ГИС'

    def list_parser_leads(self, hours: int) -> list[dict]:
        """Лиды, созданные парсером за последние N часов.

        Фильтр: SOURCE_DESCRIPTION == 'Парсер 2ГИС' AND DATE_CREATE >= now-hours.
        Возвращает список dict'ов с ключами ID, TITLE, DATE_CREATE.
        """
        if self.use_stub:
            return []
        since = (datetime.now() - timedelta(hours=hours)).strftime('%Y-%m-%dT%H:%M:%S')
        leads: list[dict] = []
        start = 0
        while True:
            result = self._real_request('crm.lead.list', {
                'filter': {
                    'SOURCE_DESCRIPTION': self._PARSER_SOURCE_DESCRIPTION,
                    '>=DATE_CREATE': since,
                },
                'select': ['ID', 'TITLE', 'DATE_CREATE'],
                'start': start,
            })
            leads.extend(result.get('result', []) or [])
            next_page = result.get('next')
            if next_page is None or next_page <= start:
                break
            start = next_page
        logging.getLogger('bitrix').info(
            '[BITRIX] Найдено лидов парсера за %dч: %d', hours, len(leads),
        )
        return leads

    def batch_delete_leads(
        self,
        ids: list[int],
        progress_callback: Callable[[int, int, int, int], None] | None = None,
    ) -> dict[str, int]:
        """Удалить лиды batch-запросами (по 50 в одном HTTP). Только реальный режим.

        Args:
            ids: список Lead.ID для удаления.
            progress_callback: вызывается после каждого батча.
                Сигнатура: (processed, total, deleted, errors).

        Returns:
            dict: {'deleted': int, 'errors': int}.
        """
        if self.use_stub:
            return {'deleted': 0, 'errors': 0}
        deleted = 0
        errors = 0
        CHUNK = 50
        total = len(ids)
        for i in range(0, total, CHUNK):
            chunk = ids[i:i + CHUNK]
            cmd = {f'd{idx}': f'crm.lead.delete?id={lead_id}' for idx, lead_id in enumerate(chunk)}
            try:
                result = self._real_request('batch', {'halt': 0, 'cmd': cmd})
                inner = (result.get('result') or {}).get('result') or {}
                inner_err = (result.get('result') or {}).get('result_error') or {}
                deleted += sum(1 for v in inner.values() if v is True)
                errors += len(inner_err)
            except Exception as e:
                error_collector.capture('bitrix.batch_delete_leads', e, {'chunk_size': len(chunk)})
                errors += len(chunk)
            if progress_callback:
                try:
                    progress_callback(min(i + CHUNK, total), total, deleted, errors)
                except Exception:
                    pass
        logging.getLogger('bitrix').info(
            '[BITRIX] Удалено лидов: %d, ошибок: %d', deleted, errors,
        )
        return {'deleted': deleted, 'errors': errors}

    # ---------- high-level ----------

    def _load_all_lead_urls(self) -> set[str]:
        """Загрузить значения 2GIS URL всех лидов из Bitrix с пагинацией.

        Использует custom-поле `_PARSER_URL_FIELD` (UF_CRM_*). Если поле
        в портале не создано или у лида оно пустое — лид в set не попадает.

        Raises:
            Exception: пробрасывает исключение от API без подавления — вызывающий
                код должен решить, что делать при недоступности CRM.
        """
        urls: set[str] = set()
        start = 0
        page = 0
        while True:
            result = self._real_request('crm.lead.list', {
                'select': ['ID', _PARSER_URL_FIELD],
                'start': start,
            })
            for item in result.get('result', []):
                value = (item.get(_PARSER_URL_FIELD) or '').strip()
                if value:
                    urls.add(value)
            next_page = result.get('next')
            if next_page is None or next_page <= start:
                break
            start = next_page
            page += 1
        logging.getLogger('bitrix').info(
            f'[BITRIX] Загружено существующих 2GIS URL: {len(urls)} (страниц: {page + 1})',
        )
        return urls

    def push_leads(
        self,
        leads: list[dict],
        progress_callback: Callable[[int, int, int, int, int], None] | None = None,
    ) -> dict[str, int]:
        """Отправить лидов в Bitrix24.

        Дедупликация: пропускаем лид, если в CRM уже есть запись
        с таким же значением custom-поля `_PARSER_URL_FIELD` (2GIS URL).
        Это ловит и повторные парсинги, и не склеивает разные физические
        точки одной сети (у каждой свой URL).

        Лиды без `2GIS URL` отправляются без проверки — дедупать их нечем.

        Args:
            leads: список лидов.
            progress_callback: вызывается каждые 50 обработанных лидов.
                Сигнатура: (processed, total, pushed, skipped, errors).
        """
        pushed = 0
        skipped_duplicates = 0
        errors = 0
        total = len(leads)
        _PROGRESS_EVERY = 50

        if not self.use_stub:
            try:
                existing_urls = self._load_all_lead_urls()
            except Exception as e:
                error_collector.capture('bitrix.push_leads._load_all_lead_urls', e)
                logging.getLogger('bitrix').error(
                    '[BITRIX] Не удалось загрузить существующие лиды из CRM — отправка отменена: %s', e,
                )
                raise
        else:
            existing_urls: set[str] = set()

        for idx, lead in enumerate(leads, 1):
            name = lead.get('Наименование') or 'Без названия'
            url_key = (lead.get('2GIS URL') or '').strip()

            if url_key and not self.use_stub and url_key in existing_urls:
                logging.getLogger('bitrix').info('[BITRIX] Дубль по 2GIS URL пропущен: %s', name)
                skipped_duplicates += 1
            else:
                phones = [{'VALUE': lead['Телефон 1'], 'VALUE_TYPE': 'WORK'}] if lead.get('Телефон 1') else []
                for extra_key in ('Телефон 2', 'Телефон 3'):
                    if lead.get(extra_key):
                        phones.append({'VALUE': lead[extra_key], 'VALUE_TYPE': 'WORK'})

                websites = []
                for web_key in ('Веб-сайт 1', 'Веб-сайт 2'):
                    if lead.get(web_key):
                        websites.append({'VALUE': lead[web_key], 'VALUE_TYPE': 'WORK'})

                comments_parts = []
                if lead.get('Описание'):
                    comments_parts.append(f"Описание: {lead['Описание']}")
                if lead.get('Рубрики'):
                    comments_parts.append(f"Рубрика: {lead['Рубрики']}")
                if lead.get('Микрорайон'):
                    comments_parts.append(f"Микрорайон: {lead['Микрорайон']}")
                if lead.get('Город'):
                    comments_parts.append(f"Город: {lead['Город']}")
                if lead.get('Часы работы'):
                    comments_parts.append(f"Часы: {lead['Часы работы']}")
                rating = lead.get('Рейтинг', '')
                reviews = lead.get('Количество отзывов', '')
                if rating or reviews:
                    comments_parts.append(f"Рейтинг: {rating} ({reviews} отзывов)")
                if url_key:
                    comments_parts.append(f"2GIS: {url_key}")

                fields: dict[str, Any] = {
                    'TITLE': name,
                    'ADDRESS': lead.get('Адрес', ''),
                    'COMMENTS': '\n'.join(comments_parts),
                    'SOURCE_ID': 'OTHER',
                    'SOURCE_DESCRIPTION': 'Парсер 2ГИС',
                }
                if url_key:
                    fields[_PARSER_URL_FIELD] = url_key
                if phones:
                    fields['PHONE'] = phones
                if lead.get('E-mail 1'):
                    fields['EMAIL'] = [{'VALUE': lead['E-mail 1'], 'VALUE_TYPE': 'WORK'}]
                if websites:
                    fields['WEB'] = websites

                payload: dict[str, Any] = {'fields': fields}
                try:
                    self._request('crm.lead.add', payload)
                    pushed += 1
                    if url_key:
                        existing_urls.add(url_key)
                except Exception as e:
                    error_collector.capture('bitrix', e, {'count': idx})
                    errors += 1

            if progress_callback and idx % _PROGRESS_EVERY == 0:
                progress_callback(idx, total, pushed, skipped_duplicates, errors)

        return {
            'pushed': pushed,
            'skipped_duplicates': skipped_duplicates,
            'errors': errors,
        }
