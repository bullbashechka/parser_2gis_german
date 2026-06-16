from __future__ import annotations

from tempfile import TemporaryDirectory

import pytest

from parser_2gis.parser.exceptions import UnsupportedParserUrl
from parser_2gis.parser.factory import get_parser
from parser_2gis.parser.options import ParserOptions
from parser_2gis.security import (
    is_safe_browser_url,
    is_supported_2gis_search_url,
    is_supported_2gis_url,
)
from parser_2gis.chrome.options import ChromeOptions
from parser_2gis.writer import CSVWriter, WriterOptions


def test_supported_2gis_search_url_rejects_subdomain_and_non_search():
    assert is_supported_2gis_search_url('https://2gis.kz/almaty/search/Аптеки')
    assert not is_supported_2gis_search_url('https://foo.2gis.kz/almaty/search/Аптеки')
    assert not is_supported_2gis_search_url('https://2gis.kz/almaty/firm/1')


def test_supported_2gis_url_allows_known_routes_only():
    assert is_supported_2gis_url('https://2gis.kz/almaty/search/Аптеки')
    assert is_supported_2gis_url('https://2gis.kz/almaty/inside/70000001000000000')
    assert is_supported_2gis_url('https://2gis.kz/firm/70000001000000000')
    assert not is_supported_2gis_url('https://2gis.kz/almaty/route/1')


def test_safe_browser_url_blocks_ssrf_vectors_only():
    assert is_safe_browser_url('https://catalog.api.2gis.kz/3.0/items/byid?id=1')
    assert is_safe_browser_url('about:blank')
    assert is_safe_browser_url('https://fonts.googleapis.com/css2')
    assert is_safe_browser_url('https://cdn.example.com/script.js')
    assert not is_safe_browser_url('http://127.0.0.1:9222/json')
    assert not is_safe_browser_url('http://169.254.169.254/latest/meta-data')
    assert not is_safe_browser_url('http://192.168.1.1/admin')
    assert not is_safe_browser_url('http://localhost/secret')


def test_get_parser_rejects_unsupported_url():
    with pytest.raises(UnsupportedParserUrl):
        get_parser('https://evil.example/path', ChromeOptions(), ParserOptions())


def test_writer_rejects_symlink_output_path():
    with TemporaryDirectory() as tmpdir:
        from pathlib import Path

        tmp_path = Path(tmpdir)
        target = tmp_path / 'target.csv'
        target.write_text('', encoding='utf-8')
        link = tmp_path / 'link.csv'
        try:
            link.symlink_to(target)
        except OSError:
            pytest.skip('symlink creation is not available in this environment')

        with pytest.raises(ValueError, match='Небезопасный путь вывода'):
            CSVWriter(str(link), WriterOptions())
