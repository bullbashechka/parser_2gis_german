"""Юнит-тесты для security-фиксов бота."""
from __future__ import annotations

import importlib
import pytest
from unittest.mock import MagicMock, patch


# ---------- тесты _is_valid_2gis_url ----------

def test_valid_2gis_urls():
    from bot.bot import _is_valid_2gis_url
    assert _is_valid_2gis_url('https://2gis.ru/moscow/search/кафе')
    assert _is_valid_2gis_url('https://2gis.com/dubai/search/cafe')
    assert _is_valid_2gis_url('https://2gis.kz/astana/search/аптеки')


def test_http_rejected():
    from bot.bot import _is_valid_2gis_url
    assert not _is_valid_2gis_url('http://2gis.ru/moscow/search/кафе')


def test_evil_domain_rejected():
    from bot.bot import _is_valid_2gis_url
    assert not _is_valid_2gis_url('https://evil.com/search/cafe')
    assert not _is_valid_2gis_url('https://not2gis.ru/search/cafe')
    assert not _is_valid_2gis_url('https://foo.2gis.ru/moscow/search/cafe')


def test_empty_url_rejected():
    from bot.bot import _is_valid_2gis_url
    assert not _is_valid_2gis_url('')
    assert not _is_valid_2gis_url('not-a-url')


# ---------- тесты BitrixClient SSRF-защиты ----------

def test_bitrix_invalid_url_raises():
    from bot.bitrix import BitrixClient
    with pytest.raises(ValueError, match='Небезопасный'):
        BitrixClient('https://evil.com/webhook')


def test_bitrix_internal_ip_raises():
    from bot.bitrix import BitrixClient
    with pytest.raises(ValueError):
        BitrixClient('http://192.168.1.1/rest/1/token')


def test_bitrix_valid_url_ok(monkeypatch):
    from bot.bitrix import BitrixClient
    monkeypatch.setenv('BOT_DRY_RUN', '0')
    with patch('bot.bitrix.DRY_RUN', False):
        client = BitrixClient('https://mycompany.bitrix24.ru/rest/1/abc123')
    assert not client.use_stub


def test_bitrix_stub_when_empty():
    from bot.bitrix import BitrixClient
    client = BitrixClient('')
    assert client.use_stub


def test_redact_text_hides_telegram_token_and_bitrix_webhook():
    from bot.error_collector import redact_text

    source = (
        'BOT_TOKEN=123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 '
        'https://api.telegram.org/bot123456:ABCDEF/sendMessage '
        'https://company.bitrix24.ru/rest/1/supersecret/'
    )
    redacted = redact_text(source)
    assert 'ABCDEFGHIJKLMNOPQRSTUVWXYZ123456' not in redacted
    assert 'ABCDEF' not in redacted
    assert 'supersecret' not in redacted
    assert '<redacted>' in redacted


def test_invalid_client_fields_json_fails_closed(monkeypatch):
    monkeypatch.setenv('ALLOWED_USERS', '123456789')
    monkeypatch.setenv('CLIENT_FIELDS_JSON', '{invalid')
    import bot.config as config

    reloaded = importlib.reload(config)
    assert reloaded.CLIENT_FIELDS == {}
    assert reloaded.CLIENT_FIELDS_ERROR
    with pytest.raises(RuntimeError, match='CLIENT_FIELDS_JSON'):
        reloaded.validate_runtime_config()


def test_missing_client_fields_mapping_fails_closed(monkeypatch):
    monkeypatch.setenv('ALLOWED_USERS', '123456789')
    monkeypatch.setenv('CLIENT_FIELDS_JSON', '')
    import bot.config as config
    import bot.fields_filter as fields_filter

    reloaded_config = importlib.reload(config)
    reloaded_fields = importlib.reload(fields_filter)
    assert reloaded_fields.get_allowed_fields(123456789) == []
    with pytest.raises(RuntimeError, match='CLIENT_FIELDS_JSON mapping'):
        reloaded_config.validate_runtime_config()


# ---------- тесты Dedup ----------

def test_dedup_first_name_not_duplicate():
    from bot.dedup import Dedup
    d = Dedup()
    assert not d.is_duplicate('Кофейня Арома')


def test_dedup_second_same_name_is_duplicate():
    from bot.dedup import Dedup
    d = Dedup()
    d.is_duplicate('Кофейня Арома')
    assert d.is_duplicate('Кофейня Арома')


def test_dedup_case_insensitive():
    from bot.dedup import Dedup
    d = Dedup()
    d.is_duplicate('кофейня арома')
    assert d.is_duplicate('КОФЕЙНЯ АРОМА')


def test_dedup_extra_spaces_normalized():
    from bot.dedup import Dedup
    d = Dedup()
    d.is_duplicate('Кофейня  Арома')
    assert d.is_duplicate('Кофейня Арома')


def test_dedup_empty_name_not_duplicate():
    from bot.dedup import Dedup
    d = Dedup()
    assert not d.is_duplicate('')
    assert not d.is_duplicate('')  # повтор тоже не считается дублем


def test_dedup_different_names():
    from bot.dedup import Dedup
    d = Dedup()
    d.is_duplicate('Кофейня Арома')
    assert not d.is_duplicate('Пиццерия Белла')
