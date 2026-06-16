"""Юнит-тесты админ-фичи бота.

Не используем env-vars + importlib.reload — локальный .env подменяет
CLIENT_FIELDS_JSON. Вместо этого патчим атрибуты модулей напрямую.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------- is_admin ----------

def test_is_admin_with_role(monkeypatch):
    import bot.fields_filter as ff
    monkeypatch.setattr(ff, 'CLIENT_FIELDS', {100: {'role': 'admin', 'fields': 'all', 'bitrix_webhook': ''}})
    assert ff.is_admin(100) is True


def test_is_admin_without_role(monkeypatch):
    import bot.fields_filter as ff
    monkeypatch.setattr(ff, 'CLIENT_FIELDS', {100: {'fields': 'all', 'bitrix_webhook': ''}})
    assert ff.is_admin(100) is False


def test_is_admin_unknown_chat(monkeypatch):
    import bot.fields_filter as ff
    monkeypatch.setattr(ff, 'CLIENT_FIELDS', {100: {'role': 'admin'}})
    assert ff.is_admin(999) is False


def test_is_admin_role_case_insensitive(monkeypatch):
    import bot.fields_filter as ff
    monkeypatch.setattr(ff, 'CLIENT_FIELDS', {100: {'role': '  ADMIN  '}})
    assert ff.is_admin(100) is True


# ---------- admin_required (критичный security-фикс) ----------

def _make_update_message(user_id: int, chat_id: int):
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.id = chat_id
    update.message.reply_text = AsyncMock()
    update.callback_query = None
    return update


def test_admin_required_blocks_non_allowed_user(monkeypatch):
    """Критичный фикс: role=admin сам по себе НЕ пускает, нужен и ALLOWED_USERS."""
    import bot.admin as admin
    monkeypatch.setattr(admin, 'ALLOWED_USERS', {999})  # 100 не в allow-листе
    monkeypatch.setattr(admin, 'is_admin', lambda chat_id: chat_id == 100)

    inner = AsyncMock()
    decorated = admin.admin_required(inner)
    update = _make_update_message(user_id=100, chat_id=100)
    ctx = MagicMock()
    asyncio.run(decorated(update, ctx))

    inner.assert_not_called()
    update.message.reply_text.assert_called_once()
    assert 'Нет доступа' in update.message.reply_text.call_args.args[0]


def test_admin_required_blocks_non_admin(monkeypatch):
    """chat_id в ALLOWED_USERS, но без role=admin → блок с другим сообщением."""
    import bot.admin as admin
    monkeypatch.setattr(admin, 'ALLOWED_USERS', {100})
    monkeypatch.setattr(admin, 'is_admin', lambda chat_id: False)

    inner = AsyncMock()
    decorated = admin.admin_required(inner)
    update = _make_update_message(user_id=100, chat_id=100)
    ctx = MagicMock()
    asyncio.run(decorated(update, ctx))

    inner.assert_not_called()
    update.message.reply_text.assert_called_once()
    assert 'администраторам' in update.message.reply_text.call_args.args[0]


def test_admin_required_allows_admin_in_allowlist(monkeypatch):
    """chat_id и в ALLOWED_USERS, и с role=admin → пропускает."""
    import bot.admin as admin
    monkeypatch.setattr(admin, 'ALLOWED_USERS', {100})
    monkeypatch.setattr(admin, 'is_admin', lambda chat_id: chat_id == 100)

    inner = AsyncMock(return_value='called')
    decorated = admin.admin_required(inner)
    update = _make_update_message(user_id=100, chat_id=100)
    ctx = MagicMock()
    result = asyncio.run(decorated(update, ctx))

    inner.assert_called_once_with(update, ctx)
    assert result == 'called'
    update.message.reply_text.assert_not_called()


def test_admin_required_empty_allowlist_blocks_all(monkeypatch):
    """Пустой ALLOWED_USERS → fail-closed, даже админ не пускается."""
    import bot.admin as admin
    monkeypatch.setattr(admin, 'ALLOWED_USERS', set())
    monkeypatch.setattr(admin, 'is_admin', lambda chat_id: True)

    inner = AsyncMock()
    decorated = admin.admin_required(inner)
    update = _make_update_message(user_id=100, chat_id=100)
    ctx = MagicMock()
    asyncio.run(decorated(update, ctx))

    inner.assert_not_called()
    update.message.reply_text.assert_called_once()


# ---------- BitrixClient.list_parser_leads ----------

def _make_real_bitrix_client():
    """Создать BitrixClient в реальном режиме (без DRY_RUN)."""
    from bot.bitrix import BitrixClient
    with patch('bot.bitrix.DRY_RUN', False):
        return BitrixClient('https://mycompany.bitrix24.ru/rest/1/abc123')


def test_list_parser_leads_filter_format():
    """Проверяем что в crm.lead.list передаётся правильный фильтр и select."""
    client = _make_real_bitrix_client()
    captured = []

    def fake_request(method, payload):
        captured.append((method, payload))
        return {'result': [{'ID': '1', 'TITLE': 'A', 'DATE_CREATE': '2026-05-21T10:00:00'}], 'next': None}

    with patch.object(client, '_real_request', side_effect=fake_request):
        leads = client.list_parser_leads(hours=6)

    assert leads == [{'ID': '1', 'TITLE': 'A', 'DATE_CREATE': '2026-05-21T10:00:00'}]
    method, payload = captured[0]
    assert method == 'crm.lead.list'
    assert payload['filter']['SOURCE_DESCRIPTION'] == 'Парсер 2ГИС'
    assert '>=DATE_CREATE' in payload['filter']
    assert payload['select'] == ['ID', 'TITLE', 'DATE_CREATE']
    assert payload['start'] == 0


def test_list_parser_leads_pagination():
    client = _make_real_bitrix_client()
    calls = []

    def fake_request(method, payload):
        calls.append(payload.get('start', 0))
        if payload.get('start', 0) == 0:
            return {'result': [{'ID': '1', 'TITLE': 'A'}], 'next': 50}
        return {'result': [{'ID': '2', 'TITLE': 'B'}], 'next': None}

    with patch.object(client, '_real_request', side_effect=fake_request):
        leads = client.list_parser_leads(hours=1)

    assert len(leads) == 2
    assert calls == [0, 50]


# ---------- BitrixClient.batch_delete_leads ----------

def test_batch_delete_payload_format():
    """Проверяем формат batch-payload."""
    client = _make_real_bitrix_client()
    captured = []

    def fake_request(method, payload):
        captured.append((method, payload))
        return {'result': {'result': {'d0': True, 'd1': True, 'd2': True}, 'result_error': {}}}

    with patch.object(client, '_real_request', side_effect=fake_request):
        client.batch_delete_leads([101, 102, 103])

    assert len(captured) == 1
    method, payload = captured[0]
    assert method == 'batch'
    assert payload['halt'] == 0
    assert payload['cmd'] == {
        'd0': 'crm.lead.delete?id=101',
        'd1': 'crm.lead.delete?id=102',
        'd2': 'crm.lead.delete?id=103',
    }


def test_batch_delete_chunking():
    """75 ID → 2 батча (50 + 25)."""
    client = _make_real_bitrix_client()
    chunk_sizes = []

    def fake_request(method, payload):
        chunk_sizes.append(len(payload['cmd']))
        results = {f'd{i}': True for i in range(len(payload['cmd']))}
        return {'result': {'result': results, 'result_error': {}}}

    with patch.object(client, '_real_request', side_effect=fake_request):
        result = client.batch_delete_leads(list(range(75)))

    assert chunk_sizes == [50, 25]
    assert result == {'deleted': 75, 'errors': 0}


def test_batch_delete_counts_success_and_errors():
    client = _make_real_bitrix_client()

    def fake_request(method, payload):
        return {'result': {
            'result': {'d0': True, 'd1': True},
            'result_error': {'d2': 'lead not found'},
        }}

    with patch.object(client, '_real_request', side_effect=fake_request):
        result = client.batch_delete_leads([1, 2, 3])

    assert result == {'deleted': 2, 'errors': 1}


def test_batch_delete_progress_callback():
    """progress_callback вызывается после каждого батча."""
    client = _make_real_bitrix_client()

    def fake_request(method, payload):
        results = {f'd{i}': True for i in range(len(payload['cmd']))}
        return {'result': {'result': results, 'result_error': {}}}

    calls = []
    with patch.object(client, '_real_request', side_effect=fake_request):
        client.batch_delete_leads(
            list(range(120)),
            progress_callback=lambda p, t, d, e: calls.append((p, t, d, e)),
        )

    assert len(calls) == 3  # 120 / 50 = 3 батча
    assert calls[-1] == (120, 120, 120, 0)


def test_batch_delete_stub_returns_zero():
    """В stub-режиме batch_delete ничего не отправляет, возвращает нули."""
    from bot.bitrix import BitrixClient
    client = BitrixClient('')  # пустой webhook → stub
    assert client.use_stub
    result = client.batch_delete_leads([1, 2, 3])
    assert result == {'deleted': 0, 'errors': 0}
