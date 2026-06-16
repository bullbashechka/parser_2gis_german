"""Async-обёртка над CLIRunner парсера 2GIS.

Запускает синхронный CLIRunner в отдельном потоке через asyncio.to_thread,
поэтому несколько URL можно гонять параллельно. Каждый запуск:
  * получает свой output-CSV в tempdir,
  * стартует свой Chrome (parser_2gis сам выделяет порт + tempprofile).

При DRY_RUN возвращает синтетический CSV — Chrome не запускается.
"""
from __future__ import annotations

import asyncio
import csv
import logging
import multiprocessing as mp
import queue
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_log = logging.getLogger('bot.parser')

from parser_2gis.chrome import ChromeOptions
from parser_2gis.config import Configuration
from parser_2gis.parser import ParserOptions
from parser_2gis.runner.cli import CLIRunner
from parser_2gis.writer import CSVOptions, WriterOptions

from .config import (
    ALLOW_INSECURE_NO_SANDBOX,
    BOT_HEADLESS,
    DRY_RUN,
)
from .error_collector import error_collector

# Заголовки соответствуют parser_2gis/writer/writers/csv_writer.py (add_rubrics=True)
CSV_HEADERS: list[str] = [
    'Наименование', 'Описание', 'Рубрики', 'Адрес', 'Микрорайон', 'Город',
    'Часы работы', 'Рейтинг', 'Количество отзывов',
    'Телефон 1', 'Телефон 2', 'Телефон 3',
    'E-mail 1',
    'Веб-сайт 1', 'Веб-сайт 2',
    '2GIS URL',
]


@dataclass
class ParserRunError(RuntimeError):
    """Парсер завершился неуспешно или залогировал внутреннюю ошибку."""

    message: str
    out_path: Path
    records: int
    exit_code: int | None
    parser_errors: list[str]

    def __str__(self) -> str:
        return self.message


class _ParserErrorLogHandler(logging.Handler):
    """Передаёт ERROR-логи core parser из child process обратно в bot process."""

    def __init__(self, status_queue: Any) -> None:
        super().__init__(level=logging.ERROR)
        self._status_queue = status_queue

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.ERROR:
            return
        try:
            self._status_queue.put({
                'type': 'parser_log_error',
                'level': record.levelname,
                'message': self.format(record),
            })
        except Exception:
            pass


def _build_config(max_records: int, headless: bool) -> Configuration:
    return Configuration(
        chrome=ChromeOptions(
            headless=headless,
            disable_images=True,
            silent_browser=True,
            allow_insecure_no_sandbox=ALLOW_INSECURE_NO_SANDBOX,
        ),
        parser=ParserOptions(max_records=max_records, delay_between_clicks=300, delay_between_pages=700),
        writer=WriterOptions(
            verbose=True,
            csv=CSVOptions(
                add_rubrics=True,
                # Важно: оставляем все колонки и не дедуплицируем —
                # это сделает наш result_merger по единой схеме.
                remove_empty_columns=False,
                remove_duplicates=False,
            ),
        ),
    )


def _write_stub_csv(out_path: Path, url: str) -> None:
    """Фейковый CSV для DRY_RUN — три захардкоженные строки."""
    rows = [
        {
            'Наименование': f'[STUB] Магазин «У дома» ({url[:40]}...)',
            'Описание': 'продукты, 24/7',
            'Рубрики': 'Супермаркеты; Продукты',
            'Адрес': 'ул. Примерная, 1',
            'Микрорайон': 'Центр',
            'Город': 'Stub-город',
            'Часы работы': 'Круглосуточно',
            'Рейтинг': '4.7',
            'Количество отзывов': '123',
            'Телефон 1': '+77001234567',
            'E-mail 1': 'shop@example.kz',
            'Веб-сайт 1': 'https://example.kz',
            '2GIS URL': 'https://2gis.com/firm/STUB-1',
        },
        {
            'Наименование': '[STUB] Кофейня «Зерно»',
            'Описание': 'кофе, выпечка',
            'Рубрики': 'Кофейни',
            'Адрес': 'пр. Примерный, 25',
            'Микрорайон': 'Север',
            'Город': 'Stub-город',
            'Часы работы': 'Пн-Вс 08:00-22:00',
            'Рейтинг': '4.9',
            'Количество отзывов': '345',
            'Телефон 1': '+77007654321',
            'E-mail 1': 'hi@zerno.kz',
            'Веб-сайт 1': 'https://zerno.kz',
            '2GIS URL': 'https://2gis.com/firm/STUB-2',
        },
        {
            'Наименование': '[STUB] Магазин «У дома»',  # дубль для проверки dedup
            'Описание': '',
            'Рубрики': 'Супермаркеты',
            'Адрес': 'ул. Другая, 5',
            'Микрорайон': '',
            'Город': 'Stub-город-2',
            'Часы работы': '09:00-21:00',
            'Рейтинг': '4.2',
            'Количество отзывов': '12',
            'Телефон 1': '+77009999999',
            'E-mail 1': '',
            'Веб-сайт 1': '',
            '2GIS URL': 'https://2gis.com/firm/STUB-3',
        },
    ]
    with open(out_path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writeheader()
        for row in rows:
            writer.writerow({h: row.get(h, '') for h in CSV_HEADERS})


def _run_parser_process(url: str, max_records: int, headless: bool, out_path: str, status_queue: Any) -> None:
    parser_logger = logging.getLogger('parser-2gis')
    error_handler = _ParserErrorLogHandler(status_queue)
    error_handler.setFormatter(logging.Formatter('%(message)s'))
    parser_logger.addHandler(error_handler)
    config = _build_config(max_records=max_records, headless=headless)
    try:
        CLIRunner(urls=[url], output_path=out_path, format='csv', config=config).start()
    finally:
        parser_logger.removeHandler(error_handler)


def _drain_status_queue(status_queue: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        try:
            events.append(status_queue.get_nowait())
        except queue.Empty:
            break
    return events


async def run_parser_for_url(
    url: str,
    max_records: int,
    headless: bool = BOT_HEADLESS,
    out_path: Path | None = None,
    job_id: str = '',
    url_idx: int = 0,
    url_total: int = 0,
) -> Path:
    """Запустить парсер на одном URL. Возвращает путь к готовому CSV в tempdir.

    Args:
        url: 2GIS-URL поиска.
        max_records: предел записей на URL.
        headless: запускать Chrome в headless-режиме.
        out_path: путь к выходному CSV; если не задан — создаётся в tempdir.

    Возвращаемый CSV всегда существует, но может быть пустым, если парсер
    ничего не нашёл. Если core parser залогировал ERROR, поднимается
    ParserRunError; частичный CSV при этом остаётся по out_path.
    """
    if out_path is None:
        out_path = Path(tempfile.mkdtemp(prefix='p2gis_bot_')) / 'out.csv'

    out_path.parent.mkdir(parents=True, exist_ok=True)

    if DRY_RUN:
        _log.info('[%s] url [%d/%d] parser start (dry_run)', job_id, url_idx, url_total)
        _write_stub_csv(out_path, url)
        _log.info('[%s] url [%d/%d] parser done | records=%d', job_id, url_idx, url_total, count_csv_rows(out_path))
        return out_path

    ctx = mp.get_context('spawn')
    status_queue = ctx.Queue()
    proc = ctx.Process(
        target=_run_parser_process,
        args=(url, max_records, headless, str(out_path), status_queue),
        daemon=True,
    )
    _log.info('[%s] url [%d/%d] parser start', job_id, url_idx, url_total)
    proc.start()
    events: list[dict[str, Any]] = []

    try:
        while proc.is_alive():
            events.extend(_drain_status_queue(status_queue))
            await asyncio.sleep(0.5)
        proc.join(timeout=1)
        events.extend(_drain_status_queue(status_queue))
        exit_code = proc.exitcode
    except BaseException:
        events.extend(_drain_status_queue(status_queue))
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=1)
        _log.warning('[%s] url [%d/%d] parser interrupted', job_id, url_idx, url_total)
        raise

    # Если runner упал до создания файла, создадим пустой CSV для merger.
    if not out_path.exists():
        with open(out_path, 'w', encoding='utf-8-sig', newline='') as f:
            csv.DictWriter(f, fieldnames=CSV_HEADERS).writeheader()

    records = count_csv_rows(out_path)
    parser_errors = [str(event.get('message', '')).strip() for event in events if event.get('type') == 'parser_log_error']

    if exit_code not in (0, None):
        _log.warning('[%s] url [%d/%d] parser failed | exit=%s', job_id, url_idx, url_total, exit_code)
        error_collector.capture(
            'parser',
            RuntimeError(f'parser process exited with code {exit_code}'),
            {'status_code': exit_code, 'job_id': job_id},
        )
        raise ParserRunError(
            message=f'parser process exited with code {exit_code}',
            out_path=out_path,
            records=records,
            exit_code=exit_code,
            parser_errors=parser_errors,
        )
    elif parser_errors:
        _log.warning(
            '[%s] url [%d/%d] parser reported error | records=%d exit=%s',
            job_id, url_idx, url_total, records, exit_code,
        )
        error_collector.capture(
            'parser',
            RuntimeError(parser_errors[-1]),
            {'job_id': job_id, 'records': records, 'url_idx': url_idx, 'url_total': url_total},
        )
        raise ParserRunError(
            message='parser reported an internal error',
            out_path=out_path,
            records=records,
            exit_code=exit_code,
            parser_errors=parser_errors,
        )
    else:
        _log.info('[%s] url [%d/%d] parser done | records=%d exit=%s', job_id, url_idx, url_total, records, exit_code)

    return out_path


def count_csv_rows(path: Path) -> int:
    """Сколько data-строк в CSV (без заголовка). Для прогресса."""
    if not path.exists():
        return 0
    try:
        with open(path, 'r', encoding='utf-8-sig', newline='') as f:
            return max(0, sum(1 for _ in f) - 1)
    except OSError as e:
        error_collector.capture('parser_runner', e, {'path': str(path)})
        return 0
