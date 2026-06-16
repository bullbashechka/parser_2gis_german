from __future__ import annotations

import os
import pathlib
import tempfile
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, IO

from ...logger import logger

if TYPE_CHECKING:
    from ..options import WriterOptions


class FileWriter(ABC):
    """Base writer."""
    def __init__(self, file_path: str, writer_options: WriterOptions) -> None:
        self._path = self._prepare_output_path(pathlib.Path(file_path).expanduser())
        self._file_path = str(self._path)
        self._output_dir = self._path.parent
        self._options = writer_options

    @abstractmethod
    def write(self, catalog_doc: Any) -> bool:
        """Write Catalog Item API JSON document retrieved by parser.

        Returns:
            `True` if the record was actually written, `False` if skipped.
        """
        pass

    @staticmethod
    def _prepare_output_path(path: pathlib.Path) -> pathlib.Path:
        if path.is_symlink():
            raise ValueError(f'Небезопасный путь вывода: {path}')

        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not path.is_file():
            raise ValueError(f'Путь вывода должен указывать на обычный файл: {path}')
        return path

    @staticmethod
    def _secure_opener(path: str, flags: int) -> int:
        return os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0), 0o600)

    def _open_file(self, file_path: str, mode: str = 'r') -> IO[Any]:
        opener = self._secure_opener if any(flag in mode for flag in ('w', 'a', 'x')) else None
        return open(file_path, mode, encoding=self._options.encoding,
                    newline='', errors='replace', opener=opener)

    def _temporary_path(self, suffix: str) -> str:
        tmp_file = tempfile.NamedTemporaryFile(
            dir=str(self._output_dir),
            prefix=f'{self._path.stem}_',
            suffix=suffix,
            delete=False,
        )
        tmp_file.close()
        return tmp_file.name

    def _check_catalog_doc(self, catalog_doc: Any, verbose: bool = True) -> bool:
        """Check Catalog Item API JSON document for errors.

        Args:
            catalog_doc: Catalog Item API JSON document.
            verbose: Whether to report about found errors.

        Returns:
            `True` if document passed all checks.
            `False` if errors found in document.
        """
        try:
            assert isinstance(catalog_doc, dict)

            if 'error' in catalog_doc['meta']:  # An error is found
                if verbose:
                    error_msg = catalog_doc['meta']['error'].get('message', None)
                    if error_msg:
                        logger.error('Сервер ответил ошибкой: %s', error_msg)
                    else:
                        logger.error('Сервер ответил неизвестной ошибкой.')

                return False

            assert catalog_doc['meta']['code'] == 200
            assert 'result' in catalog_doc
            assert 'items' in catalog_doc['result']
            assert isinstance(catalog_doc['result']['items'], list)
            assert len(catalog_doc['result']['items']) > 0
            assert isinstance(catalog_doc['result']['items'][0], dict)

            if len(catalog_doc['result']['items']) > 1 and verbose:
                logger.warning('Сервер вернул больше одного ответа.')

            return True
        except (KeyError, AssertionError):
            if verbose:
                logger.error('Сервер ответил неизвестным документом.')
            return False

    def __enter__(self) -> FileWriter:
        self._file = self._open_file(self._file_path, 'w')
        return self

    def __exit__(self, *exc_info) -> None:
        self._file.close()
