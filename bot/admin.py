"""Админ-функции бота.

Доступ только для chat_id с `"role": "admin"` в CLIENT_FIELDS_JSON.
Каждый админ работает строго со своим webhook'ом — чужие CRM недоступны.

Tier 1:
  /admin_rollback — откат лидов из Bitrix24, созданных парсером за N часов.
  Окно выбора периода → dry-run preview → подтверждение → batch-удаление.

Операции пишутся в admin_audit.log в user data dir
(см. parser_2gis.paths.user_path).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from functools import wraps
from typing import Any, Awaitable, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, filters

from parser_2gis.paths import user_path as _user_path

from .bitrix import BitrixClient
from .config import ALLOWED_USERS
from .error_collector import error_collector
from .fields_filter import get_bitrix_webhook, is_admin

logger = logging.getLogger(__name__)

_AUDIT_LOG = _user_path() / 'admin_audit.log'

_PERIODS_HOURS = {
    '1h': 1,
    '6h': 6,
    '24h': 24,
    '7d': 24 * 7,
}
_PERIOD_LABELS = {'1h': '1 час', '6h': '6 часов', '24h': '24 часа', '7d': '7 дней'}


def _md_escape(text: str) -> str:
    """Минимальный escape для Telegram parse_mode='Markdown' (legacy)."""
    if not text:
        return ''
    for ch in ('_', '*', '`', '['):
        text = text.replace(ch, '\\' + ch)
    return text


def _audit(chat_id: int, action: str, **details: Any) -> None:
    """Дописать строку в admin_audit.log."""
    try:
        line = {
            'ts': datetime.now().isoformat(timespec='seconds'),
            'chat_id': chat_id,
            'action': action,
            **details,
        }
        with open(_AUDIT_LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps(line, ensure_ascii=False) + '\n')
    except Exception as e:
        error_collector.capture('admin_audit', e)


def admin_required(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Декоратор: пускать только админов, которые также есть в ALLOWED_USERS.

    Проверка в два шага:
      1) user_id должен быть в ALLOWED_USERS (общий allowlist бота);
      2) chat_id должен иметь `"role": "admin"` в CLIENT_FIELDS_JSON.
    role=admin сам по себе НЕ даёт доступа — это защита от случайной
    конфигурации, когда роль выставлена, а в ALLOWED_USERS забыли добавить.
    """
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        chat_id = (update.effective_chat.id if update.effective_chat else 0) or 0
        user_id = (update.effective_user.id if update.effective_user else 0) or 0

        if not ALLOWED_USERS or user_id not in ALLOWED_USERS:
            logger.warning(
                'admin_rejected (not in ALLOWED_USERS) user_id=%d func=%s',
                user_id, func.__name__,
            )
            if update.message:
                await update.message.reply_text('❌ Нет доступа')
            elif update.callback_query:
                await update.callback_query.answer('❌ Нет доступа', show_alert=True)
            return

        if not is_admin(chat_id):
            logger.warning(
                'admin_rejected (no role=admin) chat_id=%d func=%s',
                chat_id, func.__name__,
            )
            if update.message:
                await update.message.reply_text('❌ Команда доступна только администраторам.')
            elif update.callback_query:
                await update.callback_query.answer('❌ Только для админов', show_alert=True)
            return
        return await func(update, context, *args, **kwargs)
    return wrapper


def _period_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton('1 час', callback_data='adm_rb_pick:1h'),
            InlineKeyboardButton('6 часов', callback_data='adm_rb_pick:6h'),
        ],
        [
            InlineKeyboardButton('24 часа', callback_data='adm_rb_pick:24h'),
            InlineKeyboardButton('7 дней', callback_data='adm_rb_pick:7d'),
        ],
        [InlineKeyboardButton('Отмена', callback_data='adm_rb_cancel:')],
    ])


def _confirm_keyboard(count: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f'🗑 Удалить {count} лидов',
                callback_data='adm_rb_go:',
            ),
        ],
        [InlineKeyboardButton('Отмена', callback_data='adm_rb_cancel:')],
    ])


@admin_required
async def cmd_admin_rollback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Стартовая команда — выбор периода."""
    chat_id = update.effective_chat.id
    webhook = get_bitrix_webhook(chat_id)
    if not webhook:
        await update.message.reply_text(
            '⚠️ У вас не настроен `bitrix_webhook` в CLIENT_FIELDS_JSON — откатывать нечего.',
        )
        return

    await update.message.reply_text(
        '🛠 *Откат лидов в Bitrix24*\n\n'
        'Удалим лиды, созданные через парсер (`SOURCE_DESCRIPTION = «Парсер 2ГИС»`) '
        'за выбранный период. Перед удалением покажу предварительный список.\n\n'
        'За какой период откатить?',
        parse_mode='Markdown',
        reply_markup=_period_keyboard(),
    )
    _audit(chat_id, 'rollback_opened')


@admin_required
async def on_rollback_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Юзер выбрал период — делаем dry-run."""
    query = update.callback_query
    await query.answer()
    chat_id = update.effective_chat.id
    period_key = query.data.split(':', 1)[1]
    hours = _PERIODS_HOURS.get(period_key)
    if hours is None:
        await query.edit_message_text('❌ Неизвестный период.')
        return

    webhook = get_bitrix_webhook(chat_id)
    try:
        client = BitrixClient(webhook)
        # Bitrix-вызов синхронный (time.sleep + requests.post) — выносим в тред,
        # чтобы не блокировать event-loop бота.
        leads = await asyncio.to_thread(client.list_parser_leads, hours)
    except Exception as e:
        error_collector.capture('admin.rollback_dryrun', e, {'chat_id': chat_id, 'hours': hours})
        await query.edit_message_text(f'❌ Ошибка обращения к Bitrix24: {e}')
        return

    _audit(chat_id, 'rollback_preview', hours=hours, count=len(leads))

    if not leads:
        context.user_data.pop('_rollback_ids', None)
        context.user_data.pop('_rollback_period', None)
        await query.edit_message_text(
            f'✅ За последние {_PERIOD_LABELS[period_key]} лидов парсера не найдено — удалять нечего.'
        )
        return

    ids = [int(lead['ID']) for lead in leads if lead.get('ID')]
    context.user_data['_rollback_ids'] = ids
    context.user_data['_rollback_period'] = period_key

    sample = leads[:5]
    sample_text = '\n'.join(
        f'  • #{lead.get("ID")} — {_md_escape((lead.get("TITLE") or "Без названия")[:60])}'
        for lead in sample
    )
    extra = f'\n  • … и ещё {len(leads) - len(sample)}' if len(leads) > len(sample) else ''
    await query.edit_message_text(
        f'📋 *Найдено лидов:* {len(ids)} за период {_PERIOD_LABELS[period_key]}\n\n'
        f'Примеры:\n{sample_text}{extra}\n\n'
        f'Удалить все? Действие необратимо (но Bitrix24 хранит удалённые лиды в корзине ~30 дней).',
        parse_mode='Markdown',
        reply_markup=_confirm_keyboard(len(ids)),
    )


@admin_required
async def on_rollback_go(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Юзер подтвердил — реально удаляем. Берём ID'шники из user_data,
    без повторного запроса к Bitrix (чтобы не уехать по сдвинувшемуся окну)."""
    query = update.callback_query
    await query.answer()
    chat_id = update.effective_chat.id

    ids: list[int] = context.user_data.get('_rollback_ids') or []
    period_key: str = context.user_data.get('_rollback_period') or ''
    if not ids:
        await query.edit_message_text(
            '⌛ Сессия истекла или список пуст. Запустите `/admin_rollback` заново.',
            parse_mode='Markdown',
        )
        return

    period_label = _PERIOD_LABELS.get(period_key, period_key or 'выбранный период')
    webhook = get_bitrix_webhook(chat_id)
    await query.edit_message_text(
        f'⏳ Удаляю лиды за {period_label}… (0 / {len(ids)})',
    )

    last_update = [0.0]
    loop = asyncio.get_running_loop()

    async def _update_msg(text: str) -> None:
        try:
            await query.edit_message_text(text)
        except Exception:
            pass

    def progress(processed: int, total: int, deleted: int, errors: int) -> None:
        # Вызывается из worker-треда (asyncio.to_thread). Отправляем
        # обновление в основной loop через run_coroutine_threadsafe.
        now = time.monotonic()
        if now - last_update[0] < 2.0 and processed < total:
            return
        last_update[0] = now
        try:
            asyncio.run_coroutine_threadsafe(
                _update_msg(f'⏳ Удалено {deleted} / {total} (ошибок: {errors})'),
                loop,
            )
        except Exception:
            pass

    try:
        client = BitrixClient(webhook)
        result = await asyncio.to_thread(client.batch_delete_leads, ids, progress)
    except Exception as e:
        error_collector.capture('admin.rollback_execute', e, {'chat_id': chat_id, 'ids_count': len(ids)})
        await query.edit_message_text(f'❌ Ошибка при удалении: {e}')
        return
    finally:
        context.user_data.pop('_rollback_ids', None)
        context.user_data.pop('_rollback_period', None)

    _audit(
        chat_id, 'rollback_executed',
        period=period_key, found=len(ids),
        deleted=result['deleted'], errors=result['errors'],
    )

    await query.edit_message_text(
        f'✅ *Откат завершён*\n\n'
        f'• Период: {period_label}\n'
        f'• Найдено: {len(ids)}\n'
        f'• Удалено: {result["deleted"]}\n'
        f'• Ошибок: {result["errors"]}\n\n'
        f'Удалённые лиды лежат в корзине Bitrix24 ~30 дней, оттуда их можно восстановить.',
        parse_mode='Markdown',
    )


@admin_required
async def on_rollback_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer('Отменено')
    await query.edit_message_text('Отменено.')
    context.user_data.pop('_rollback_ids', None)
    context.user_data.pop('_rollback_period', None)
    _audit(update.effective_chat.id, 'rollback_cancelled')


@admin_required
async def cmd_admin_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Главное админ-меню — короткий обзор доступных команд."""
    await update.message.reply_text(
        '🛠 *Админ-меню*\n\n'
        'Доступные команды:\n'
        '• /admin\\_rollback — откатить лиды парсера из Bitrix24 за период\n\n'
        'Каждая команда работает только с твоим собственным `bitrix_webhook`.',
        parse_mode='Markdown',
    )


def register_admin_handlers(app) -> None:
    """Зарегистрировать админ-хендлеры в Application."""
    app.add_handler(CommandHandler(
        'admin', cmd_admin_menu, filters=filters.ChatType.PRIVATE,
    ))
    app.add_handler(CommandHandler(
        'admin_rollback', cmd_admin_rollback, filters=filters.ChatType.PRIVATE,
    ))
    app.add_handler(CallbackQueryHandler(on_rollback_pick, pattern=r'^adm_rb_pick:'))
    app.add_handler(CallbackQueryHandler(on_rollback_go, pattern=r'^adm_rb_go:'))
    app.add_handler(CallbackQueryHandler(on_rollback_cancel, pattern=r'^adm_rb_cancel:'))
