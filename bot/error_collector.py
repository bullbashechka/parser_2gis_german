"""Глобальный сборщик ошибок.

Импортируется во ВСЕ модули бота. Любой try/except вызывает
`error_collector.capture(source, exc, context)` — это
1) добавляет запись в in-memory список (последние 200),
2) пишет structured-сообщение в errors.log и stderr.
"""
from __future__ import annotations

import logging
import re
from collections import deque
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Any

from parser_2gis.paths import user_path as _user_path

try:
    _LOG_DIR = _user_path()
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    _LOG_DIR = _user_path(is_config=False)
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
_LOG_PATH = _LOG_DIR / 'bot_errors.log'
_MAX_LOG_BYTES = 5 * 1024 * 1024
_SAFE_CONTEXT_KEYS = {'retry_after', 'status_code', 'count', 'job_id'}


def redact_text(text: str) -> str:
    if not text:
        return text

    redacted = text
    redacted = re.sub(r'\b\d{6,}:[A-Za-z0-9_-]{20,}\b', '<telegram-token>', redacted)
    redacted = re.sub(r'bot\d{6,}:[A-Za-z0-9_-]{20,}', 'bot<redacted>', redacted)
    redacted = re.sub(r'https://api\.telegram\.org/bot[^/\s]+', 'https://api.telegram.org/bot<redacted>', redacted)
    redacted = re.sub(
        r'https://[A-Za-z0-9.-]+/rest/\d+/[^/\s]+/?',
        'https://<bitrix>/rest/<redacted>/',
        redacted,
    )
    redacted = re.sub(r'(BOT_TOKEN\s*=\s*)[^\s]+', r'\1<redacted>', redacted)
    redacted = re.sub(r'(CLIENT_FIELDS_JSON\s*=\s*)[^\n\r]+', r'\1<redacted>', redacted)
    redacted = re.sub(r'(/Users/[^:\s]+|[A-Za-z]:\\[^:\s]+)', '<path>', redacted)
    redacted = re.sub(r'\b(\+?[78]\d{10}|\+\d{11,15})\b', '<phone>', redacted)
    redacted = re.sub(r'\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b', '<email>', redacted)
    return redacted


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_text(str(record.msg))
        if record.args:
            record.args = tuple(
                redact_text(arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


class ErrorCollector:
    def __init__(self) -> None:
        self.errors: deque[dict[str, Any]] = deque(maxlen=200)

        # Корневой логгер настраиваем один раз
        root = logging.getLogger()
        if not any(
            isinstance(h, logging.Handler) and getattr(h, 'baseFilename', '') == str(_LOG_PATH)
            for h in root.handlers
        ):
            root.setLevel(logging.INFO)
            fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(name)s: %(message)s')

            for noisy_logger in ('httpx', 'httpcore', 'telegram', 'telegram.ext', 'asyncio'):
                logging.getLogger(noisy_logger).setLevel(logging.WARNING)

            try:
                fh = RotatingFileHandler(
                    _LOG_PATH,
                    maxBytes=_MAX_LOG_BYTES,
                    backupCount=2,
                    encoding='utf-8',
                )
                fh.setFormatter(fmt)
                fh.addFilter(RedactingFilter())
                root.addHandler(fh)
            except OSError:
                pass

            sh = logging.StreamHandler()
            sh.setFormatter(fmt)
            sh.addFilter(RedactingFilter())
            root.addHandler(sh)

        self.logger = logging.getLogger('ErrorCollector')
        self.logger.setLevel(logging.INFO)

    def _error_code(self, source: str, error: BaseException) -> str:
        source_code = re.sub(r'[^A-Za-z0-9]+', '_', source).upper().strip('_')
        error_code = type(error).__name__.upper()
        return f'{source_code}_{error_code}'

    def _sanitize_context(self, context: dict[str, Any] | None) -> dict[str, Any]:
        if not context:
            return {}
        sanitized: dict[str, Any] = {}
        for key, value in context.items():
            if key in _SAFE_CONTEXT_KEYS:
                sanitized[key] = value
        return sanitized

    def capture(self, source: str, error: BaseException, context: dict | None = None) -> None:
        error_code = self._error_code(source, error)
        safe_context = self._sanitize_context(context)
        entry = {
            'timestamp': datetime.now().isoformat(),
            'source': source,
            'error_code': error_code,
            'error_type': type(error).__name__,
            'message': redact_text(str(error)),
            'context': safe_context,
            'chat_id': context.get('chat_id') if context else None,
        }
        self.errors.append(entry)
        self.logger.error(
            '[%s] %s: %s | контекст: %s',
            error_code, type(error).__name__, redact_text(str(error)), safe_context,
        )

    def get_summary(self, chat_id: int | None = None) -> str:
        all_errors = list(self.errors)
        errors = (
            [e for e in all_errors if e.get('chat_id') == chat_id]
            if chat_id is not None
            else all_errors
        )
        if not errors:
            return '✅ Ошибок нет'
        lines = [f'⚠️ Ошибок за сессию: {len(errors)}']
        for e in errors[-5:]:
            ctx_str = ''
            if e['context']:
                ctx_str = ' ' + ' '.join(f'{k}={v}' for k, v in e['context'].items())
            lines.append(f"  [{e['error_code']}] {e['source']} at {e['timestamp'][:19]}{ctx_str}")
        return '\n'.join(lines)

    def clear(self) -> None:
        self.errors.clear()


error_collector = ErrorCollector()
