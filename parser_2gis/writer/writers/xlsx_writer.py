from __future__ import annotations

import csv
import os
from copy import copy
from typing import Any, List, Optional, Set, Tuple

from xlsxwriter.workbook import Workbook

from ...logger import logger
from .csv_writer import CSVWriter


class XLSXWriter(CSVWriter):
    """Writer (post-process converter) to XLSX table."""

    def __enter__(self) -> XLSXWriter:
        self._existing_rows: List[List[Tuple[Any, Any]]] = []
        self._existing_urls: Set[str] = set()

        if os.path.exists(self._file_path):
            try:
                import openpyxl
                wb = openpyxl.load_workbook(self._file_path)
                ws = wb.active
                url_col: Optional[int] = None
                for r_idx, row in enumerate(ws.iter_rows()):
                    if r_idx == 0:
                        headers = [cell.value for cell in row]
                        if '2GIS URL' in headers:
                            url_col = headers.index('2GIS URL')
                        continue
                    row_snapshot: List[Tuple[Any, Any]] = [
                        (cell.value,
                         copy(cell.fill) if cell.fill and cell.fill.fill_type == 'solid' else None)
                        for cell in row
                    ]
                    self._existing_rows.append(row_snapshot)
                    if url_col is not None:
                        url_val = row[url_col].value
                        if url_val:
                            self._existing_urls.add(url_val)
            except Exception as e:
                logger.warning('Не удалось прочитать существующий файл %s: %s', self._file_path, e)
                self._existing_rows = []
                self._existing_urls = set()

        return super().__enter__()  # type: ignore[return-value]

    def write(self, catalog_doc: Any) -> bool:
        if self._existing_urls:
            try:
                item_id = catalog_doc['result']['items'][0]['id'].split('_')[0]
                # Check for existing URL regardless of domain (.com, .kz, .ru, etc.)
                is_duplicate = any(url.endswith(f'/firm/{item_id}') for url in self._existing_urls)
                if is_duplicate:
                    return False
            except (KeyError, IndexError, AttributeError, TypeError):
                pass
        return super().write(catalog_doc)

    def __exit__(self, *exc_info) -> None:
        super().__exit__(*exc_info)

        # Convert csv to xlsx table
        tmp_xlx_name = self._temporary_path('.converted.xlsx')
        with Workbook(tmp_xlx_name, {'strings_to_formulas': False}) as workbook:
            bold = workbook.add_format({'bold': True})

            worksheet = workbook.add_worksheet()
            with self._open_file(self._file_path, 'r') as f_csv:
                csv_reader = csv.reader(f_csv)
                for r, row in enumerate(csv_reader):
                    for c, col in enumerate(row):
                        if r == 0:
                            worksheet.write(r, c, col, bold)  # Write header
                        else:
                            worksheet.write(r, c, col)

        # Replace original table with new one
        os.replace(tmp_xlx_name, self._file_path)

        if not self._existing_rows:
            return

        # Merge existing rows (with user colors) + new rows using openpyxl
        import openpyxl
        from openpyxl.styles import Font

        new_wb = openpyxl.load_workbook(self._file_path)
        new_ws = new_wb.active

        out_wb = openpyxl.Workbook()
        out_ws = out_wb.active

        bold_font = Font(bold=True)

        # Write header from new file (row 1)
        for c_idx, cell in enumerate(next(new_ws.iter_rows(min_row=1, max_row=1)), start=1):
            out_cell = out_ws.cell(row=1, column=c_idx, value=cell.value)
            out_cell.font = bold_font

        # Write existing rows preserving cell colors
        for r_idx, row_snapshot in enumerate(self._existing_rows, start=2):
            for c_idx, (value, fill) in enumerate(row_snapshot, start=1):
                out_cell = out_ws.cell(row=r_idx, column=c_idx, value=value)
                if fill is not None:
                    out_cell.fill = fill

        # Append new rows (without colors)
        new_start = len(self._existing_rows) + 2
        for r_idx, row in enumerate(new_ws.iter_rows(min_row=2), start=new_start):
            for c_idx, cell in enumerate(row, start=1):
                out_ws.cell(row=r_idx, column=c_idx, value=cell.value)

        merged_xlsx_name = self._temporary_path('.merged.xlsx')
        out_wb.save(merged_xlsx_name)
        os.replace(merged_xlsx_name, self._file_path)
