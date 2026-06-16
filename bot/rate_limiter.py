"""Sliding-window rate limit по chat_id."""
from __future__ import annotations

import time
from collections import defaultdict
from functools import wraps
from typing import Any, Awaitable, Callable

from telegram import Update
from telegram.ext import ContextTypes

from .config import RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW
from .error_collector import error_collector


class RateLimitExceeded(Exception):
    """Пользователь превысил лимит команд за временное окно."""


_request_timestamps: dict[int, list[float]] = defaultdict(list)


def is_rate_limited(chat_id: int, max_requests: int, window: int) -> bool:
    """True если лимит превышен; иначе фиксирует текущий запрос и возвращает False."""
    now = time.time()
    timestamps = _request_timestamps[chat_id]

    # Чистим протухшие метки; удаляем ключ если список пуст — избегаем утечки памяти
    fresh = [t for t in timestamps if now - t < window]
    if fresh:
        _request_timestamps[chat_id] = fresh
    else:
        _request_timestamps.pop(chat_id, None)

    if len(fresh) >= max_requests:
        return True

    fresh.append(now)
    return False


def get_retry_after(chat_id: int, window: int) -> int:
    """Сколько секунд ждать до следующего разрешённого запроса."""
    now = time.time()
    timestamps = _request_timestamps.get(chat_id, [])
    active = [t for t in timestamps if now - t < window]
    if not active:
        return 0
    return max(0, int(window - (now - min(active))))


def rate_limit_check(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Декоратор для PTB-хендлеров. Применять ПОСЛЕ проверки ALLOWED_USERS.

    Применять ко всем дорогостоящим хендлерам, включая callback query.
    """
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        chat_id = update.effective_chat.id if update.effective_chat else 0
        try:
            if is_rate_limited(chat_id, RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW):
                retry = get_retry_after(chat_id, RATE_LIMIT_WINDOW)
                error_collector.capture(
                    'rate_limiter', RateLimitExceeded(f'chat_id={chat_id}'),
                    {'chat_id': chat_id, 'retry_after': retry},
                )
                if update.message:
                    await update.message.reply_text(
                        '⏳ Слишком много запросов.\n'
                        f'Подождите {retry} сек. и попробуйте снова.'
                    )
                elif update.callback_query:
                    await update.callback_query.answer(
                        f'⏳ Слишком много запросов. Подождите {retry} сек.',
                        show_alert=True,
                    )
                return None
        except RateLimitExceeded:
            raise
        except Exception as e:
            error_collector.capture('rate_limiter', e, {'chat_id': chat_id})

        return await func(update, context, *args, **kwargs)

    return wrapper
