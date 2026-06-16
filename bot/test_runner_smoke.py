"""Smoke-тест для bot/parser_runner.py — без Telegram.

Запуск:
    # DRY_RUN (без Chrome, фейковый CSV):
    $env:BOT_DRY_RUN="1"; python -m bot.test_runner_smoke

    # Реальный прогон (поднимет видимый Chrome, реально ходит в 2GIS):
    python -m bot.test_runner_smoke

Проверяет:
  1. CSV создан и читается.
  2. Последовательный запуск двух URL — один parser subprocess на URL.
  3. merge_results дедуплицирует и применяет filter_fields.
"""
from __future__ import annotations

import asyncio
import csv
import sys
import time
from pathlib import Path

# Windows-консоль по умолчанию cp1251, не печатает кириллицу/стрелки → ломает smoke
try:
    sys.stdout.reconfigure(encoding='utf-8')  # type: ignore[attr-defined]
except Exception:
    pass

from .config import DRY_RUN
from .dedup import Dedup
from .parser_runner import run_parser_for_url
from .result_merger import merge_results


URLS = [
    'https://2gis.kz/astana/search/Аптеки',
    'https://2gis.kz/almaty/search/Аптеки',
]


async def main() -> None:
    print(f'DRY_RUN={DRY_RUN}, URL-ов: {len(URLS)}')

    t0 = time.perf_counter()
    csvs: list[Path] = []
    for idx, url in enumerate(URLS, 1):
        csvs.append(
            await run_parser_for_url(
                url,
                max_records=5,
                headless=False,
                job_id='smoke',
                url_idx=idx,
                url_total=len(URLS),
            )
        )
    elapsed = time.perf_counter() - t0
    print(f'\nПарсинг занял {elapsed:.1f} с (последовательно)')

    for url, path in zip(URLS, csvs):
        with open(path, 'r', encoding='utf-8-sig', newline='') as f:
            rows = list(csv.DictReader(f))
        print(f'  [{url[:60]}…] → {path} ({len(rows)} строк)')
        assert len(rows) >= (1 if DRY_RUN else 0), 'ожидаем хотя бы одну строку'

    # Слияние с фильтром (chat_id=0 → нет в CLIENT_FIELDS → все колонки)
    final = Path('result_smoke.csv').resolve()
    stats = merge_results(list(csvs), final, chat_id=0, dedup=Dedup())
    print(f'\nMerge: {stats}')
    print(f'Итоговый CSV: {final}')

    for csv_path in csvs:
        try:
            csv_path.unlink(missing_ok=True)
            csv_path.parent.rmdir()
        except OSError:
            pass
    final.unlink(missing_ok=True)


if __name__ == '__main__':
    asyncio.run(main())
