"""Объединение per-URL CSV в итоговый CSV/XLSX.

Алгоритм:
  1. Читаем все per-URL CSV (csv.DictReader, utf-8-sig).
  2. Глобальная dedup по «Наименованию».
  3. filter_fields по chat_id.
  4. Пишем общий CSV — порядок колонок берём из filter_fields
     (или из CSV_HEADERS, если у клиента "fields"=="all" / не задан).
"""
from __future__ import annotations

import csv
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from .dedup import Dedup
from .error_collector import error_collector
from .fields_filter import filter_fields, get_allowed_fields
from .parser_runner import CSV_HEADERS


def escape_spreadsheet_value(value: str) -> str:
    if not isinstance(value, str):
        return value
    if value and value[0] in ('=', '+', '-', '@', '\t', '\r', '\n'):
        return "'" + value
    return value


def merge_results(
    per_url_csvs: list[Path],
    output_path: Path,
    chat_id: int,
    dedup: Dedup,
) -> dict:
    """Слить per-URL CSV в `output_path`.

    Returns:
        dict со счётчиками: total_read, written, duplicates_skipped, errors.
    """
    allowed = get_allowed_fields(chat_id)
    output_headers = allowed if allowed is not None else CSV_HEADERS

    total = 0
    written = 0
    duplicates = 0
    errors = 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, 'w', encoding='utf-8-sig', newline='') as f_out:
        writer = csv.DictWriter(f_out, fieldnames=output_headers)
        writer.writeheader()

        for src in per_url_csvs:
            if not src.exists():
                continue
            try:
                with open(src, 'r', encoding='utf-8-sig', newline='') as f_in:
                    reader = csv.DictReader(f_in)
                    for row in reader:
                        total += 1
                        url_val = (row.get('2GIS URL') or '').strip()
                        if dedup.seen(url=url_val):
                            duplicates += 1
                            continue
                        filtered = filter_fields(row, chat_id)
                        writer.writerow({k: escape_spreadsheet_value(filtered.get(k, '')) for k in output_headers})
                        written += 1
            except Exception as e:
                errors += 1
                error_collector.capture('result_merger', e, {'src': str(src)})

    return {
        'total_read': total,
        'written': written,
        'duplicates_skipped': duplicates,
        'errors': errors,
    }


def read_merged_csv(path: Path) -> list[dict]:
    """Прочитать итоговый CSV целиком (для отправки в Bitrix)."""
    if not path.exists():
        return []
    with open(path, 'r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def csv_to_xlsx(csv_path: Path, xlsx_path: Path) -> None:
    """Конвертировать итоговый CSV в XLSX с форматированием заголовка."""
    wb = Workbook()
    ws = wb.active

    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill(fill_type='solid', fgColor='2E75B6')

    with open(csv_path, 'r', encoding='utf-8-sig', newline='') as f:
        reader = csv.reader(f)
        for row_idx, row in enumerate(reader, start=1):
            for col_idx, value in enumerate(row, start=1):
                cell = ws.cell(row=row_idx, column=col_idx, value=value)
                if row_idx == 1:
                    cell.font = header_font
                    cell.fill = header_fill

    # Авто-ширина колонок по содержимому
    for col in ws.columns:
        max_len = max((len(str(cell.value or '')) for cell in col), default=0)
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 50)

    wb.save(xlsx_path)
