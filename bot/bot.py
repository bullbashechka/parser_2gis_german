"""Telegram-бот вокруг Parser2GIS.

Диалог: ASK_URLS → ASK_LIMIT → CONFIRM → (sequential run per URL) → результат.

Запуск:
    python -m bot.bot

BOT_TOKEN можно положить в .env в корне репо (BOT_TOKEN=...).
"""
from __future__ import annotations

import asyncio
import logging
import multiprocessing as mp
import shutil
import tempfile
import time
import uuid
from functools import wraps
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse, urlunparse

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from .config import (
    ALLOWED_USERS,
    BITRIX_PUSH_TIMEOUT_SECONDS,
    BOT_TOKEN,
    DRY_RUN,
    MAX_PARALLEL_CITIES,
    MAX_RECORDS_PER_URL,
    MAX_TOTAL_RECORDS,
    MAX_URLS_PER_JOB,
    PARSE_JOB_TIMEOUT_SECONDS,
    PENDING_RESULT_TTL_SECONDS,
    validate_runtime_config,
)
from .dedup import Dedup
from .error_collector import error_collector
from .fields_filter import get_bitrix_webhook
from .parser_runner import ParserRunError, count_csv_rows, run_parser_for_url
from .rate_limiter import rate_limit_check
from .result_merger import merge_results, read_merged_csv, csv_to_xlsx
from parser_2gis.security import is_supported_2gis_search_url

logger = logging.getLogger('bot')

ASK_URLS, ASK_LIMIT, CONFIRM = range(3)


# ---------- helpers ----------

_CONV_HANDLERS = {'cmd_parse', 'on_urls', 'on_limit', 'on_confirm'}
_PRIVATE_ONLY_TEXT = '❌ Бот доступен только в личном чате.'


def _is_private_chat(update: Update) -> bool:
    return bool(update.effective_chat and update.effective_chat.type == 'private')


def _user_id(update: Update) -> int:
    return update.effective_user.id if update.effective_user else 0


def _chat_id(update: Update) -> int:
    return update.effective_chat.id if update.effective_chat else 0


def _sanitize_filename_part(value: str) -> str:
    sanitized = ''.join(c if c.isalnum() or c in '-_' else '_' for c in value)
    return sanitized.strip('_') or 'result'


def _pending_results_store(bot_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return bot_data.setdefault('pending_results', {})


def _active_jobs_store(bot_data: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return bot_data.setdefault('active_jobs', {})


def _bitrix_procs_store(bot_data: dict[str, Any]) -> dict[int, 'mp.Process']:
    return bot_data.setdefault('bitrix_procs', {})


def _bitrix_active_store(bot_data: dict[str, Any]) -> set[int]:
    return bot_data.setdefault('bitrix_active', set())


def _parse_semaphore(bot_data: dict[str, Any]) -> asyncio.Semaphore:
    sem = bot_data.get('parse_semaphore')
    if sem is None:
        sem = asyncio.Semaphore(MAX_PARALLEL_CITIES)
        bot_data['parse_semaphore'] = sem
    return sem


def _cleanup_tree(path: Path | None) -> None:
    if not path:
        return
    shutil.rmtree(path, ignore_errors=True)


def _get_active_job(bot_data: dict[str, Any], user_id: int) -> dict[str, Any] | None:
    return _active_jobs_store(bot_data).get(user_id)


def _job_is_current(bot_data: dict[str, Any], user_id: int, job_id: str) -> bool:
    job = _get_active_job(bot_data, user_id)
    return bool(job and job.get('job_id') == job_id)


def _job_cancelled(bot_data: dict[str, Any], user_id: int, job_id: str) -> bool:
    job = _get_active_job(bot_data, user_id)
    return bool(job and job.get('job_id') == job_id and job.get('cancelled'))


def _clear_active_job(bot_data: dict[str, Any], user_id: int, job_id: str) -> None:
    active_jobs = _active_jobs_store(bot_data)
    if _job_is_current(bot_data, user_id, job_id):
        active_jobs.pop(user_id, None)


async def _cancel_active_job(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    job = _get_active_job(context.application.bot_data, user_id)
    if not job:
        return False

    job['cancelled'] = True
    tasks: list[asyncio.Task] = list(job.get('tasks', []))
    for task in tasks:
        if not task.done():
            task.cancel()

    driver_task = job.get('driver_task')
    current_task = asyncio.current_task()
    if isinstance(driver_task, asyncio.Task) and driver_task is not current_task and not driver_task.done():
        driver_task.cancel()
        await asyncio.gather(driver_task, return_exceptions=True)
    elif tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

    _cleanup_tree(job.get('job_root'))
    _clear_active_job(context.application.bot_data, user_id, str(job.get('job_id', '')))
    return True


def _cleanup_pending_for_user(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    store = _pending_results_store(context.application.bot_data)
    stale_tokens = [token for token, meta in store.items() if meta.get('user_id') == user_id]
    for token in stale_tokens:
        meta = store.pop(token, None)
        if meta:
            _cleanup_tree(Path(meta['temp_root']))


def _cleanup_expired_pending(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = time.time()
    store = _pending_results_store(context.application.bot_data)
    expired = [
        token for token, meta in store.items()
        if now - float(meta.get('created_at', 0)) > PENDING_RESULT_TTL_SECONDS
    ]
    for token in expired:
        meta = store.pop(token, None)
        if meta:
            _cleanup_tree(Path(meta['temp_root']))


def _push_leads_worker(
    webhook_url: str,
    csv_path: str,
    progress_queue: Any,
    result_queue: Any,
) -> None:
    from .bitrix import BitrixClient
    from .result_merger import read_merged_csv

    def on_progress(processed: int, ttl: int, pushed: int, skipped: int, errs: int) -> None:
        progress_queue.put((processed, ttl, pushed, skipped, errs))

    try:
        leads = read_merged_csv(Path(csv_path))
        result = BitrixClient(webhook_url).push_leads(leads, on_progress)
        result_queue.put({'result': result})
    except Exception as e:
        result_queue.put({'error': str(e)})
    finally:
        progress_queue.put(None)


def auth_only(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Декоратор: только private chat и user_id из ALLOWED_USERS."""
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        _cleanup_expired_pending(context)

        if not _is_private_chat(update):
            if update.message:
                await update.message.reply_text(_PRIVATE_ONLY_TEXT)
            elif update.callback_query:
                await update.callback_query.answer(_PRIVATE_ONLY_TEXT, show_alert=True)
            return ConversationHandler.END if func.__name__ in _CONV_HANDLERS else None

        user_id = _user_id(update)
        if not ALLOWED_USERS or user_id not in ALLOWED_USERS:
            logger.warning('user=%d auth_rejected', user_id)
            if update.message:
                await update.message.reply_text('❌ Нет доступа')
            elif update.callback_query:
                await update.callback_query.answer('❌ Нет доступа', show_alert=True)
            return ConversationHandler.END if func.__name__ in _CONV_HANDLERS else None
        return await func(update, context, *args, **kwargs)
    return wrapper


def _confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton('✅ Да, запустить', callback_data='go:yes'),
            InlineKeyboardButton('❌ Отмена', callback_data='go:no'),
        ],
    ])


def _is_valid_2gis_url(u: str) -> bool:
    return is_supported_2gis_search_url(u)


def _clean_url(url: str) -> str:
    """Нормализует 2GIS-URL.

    Для /search/-URL приводит к виду https://<домен>/<город>/search/<запрос>:
    декодирует %XX-кодировку в запросе, отбрасывает query целиком (включая
    ?m=lon,lat/zoom — активный viewport почти гарантированно ловит гонку
    DOM.resolveNode в перерисованном списке), /rubricId/N, /page/N,
    /filters/... — всё, что идёт после поискового запроса.

    Для /firm/ и /inside/ — поведение прежнее: только убрать /page/N.
    """
    import re as _re
    from urllib.parse import unquote
    parsed = urlparse(url)
    path = parsed.path

    m = _re.match(r'^(/[^/]+/search/)([^/?]+)', path, _re.I)
    if m:
        clean_path = m.group(1) + unquote(m.group(2))
        return urlunparse(parsed._replace(path=clean_path, params='', query='', fragment=''))

    clean_path = _re.sub(r'/page/\d+', '', path, flags=_re.I)
    return urlunparse(parsed._replace(path=clean_path))


def _extract_city_niche(url: str) -> tuple[str, str]:
    """Извлечь город и нишу из 2GIS URL. Возвращает (город, ниша) или ('', '')."""
    try:
        from urllib.parse import unquote
        parsed = urlparse(url)
        # Формат: /город/search/ниша или /город/search/ниша/filters/...
        path = unquote(parsed.path.strip('/'))
        parts = path.split('/search/')
        if len(parts) == 2:
            city = parts[0].split('/')[-1]
            niche = parts[1].split('/')[0].split('?')[0]
            return city, niche
    except Exception:
        pass
    return '', ''


# ---------- handlers ----------

@auth_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    mode = ' (тестовый режим)' if DRY_RUN else ''
    await update.message.reply_text(
        f'Привет! Я собираю компании из 2ГИС{mode}.\n\n'
        'Что умею:\n'
        '/parse — запустить сбор по ссылке\n'
        '/status — что выполняется прямо сейчас\n'
        '/cancel — остановить активную задачу'
    )


@auth_only
@rate_limit_check
async def cmd_parse(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _cleanup_pending_for_user(context, _user_id(update))
    context.user_data.clear()
    await update.message.reply_text(
        'Пришлите ссылку из 2ГИС — или несколько, каждую с новой строки.\n\n'
        'Например:\n'
        'https://2gis.kz/almaty/search/Рестораны\n'
        'https://2gis.kz/astana/search/Аптеки'
    )
    return ASK_URLS


@auth_only
@rate_limit_check
async def on_urls(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text or ''
    raw = [p.strip() for chunk in text.splitlines() for p in chunk.split(',')]
    urls: list[str] = []
    for raw_url in raw:
        if not _is_valid_2gis_url(raw_url):
            continue
        clean = _clean_url(raw_url)
        if clean not in urls:
            urls.append(clean)
    if not urls:
        await update.message.reply_text(
            'Не вижу ни одной ссылки на 2ГИС. Жду что-то вида '
            'https://2gis.…/<город>/search/<запрос>'
        )
        return ASK_URLS
    if len(urls) > MAX_URLS_PER_JOB:
        await update.message.reply_text(
            f'Слишком много ссылок за раз — максимум {MAX_URLS_PER_JOB}.'
        )
        return ASK_URLS
    context.user_data['urls'] = urls
    if len(urls) == 1:
        body = f'Принял ссылку, привёл её к виду:\n\n   {urls[0]}'
    else:
        urls_block = '\n'.join(f'   {i}. {u}' for i, u in enumerate(urls, 1))
        body = f'Принял {len(urls)} ссылок, привёл их к каноническому виду:\n\n{urls_block}'
    await update.message.reply_text(
        f'{body}\n\n'
        'Сколько компаний собрать с каждой?'
    )
    return ASK_LIMIT


@auth_only
@rate_limit_check
async def on_limit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        limit = int((update.message.text or '').strip())
        if limit <= 0 or limit > MAX_RECORDS_PER_URL:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            f'Нужно положительное число, не больше {MAX_RECORDS_PER_URL}.'
        )
        return ASK_LIMIT
    urls = context.user_data.get('urls', [])
    if len(urls) * limit > MAX_TOTAL_RECORDS:
        await update.message.reply_text(
            f'Слишком объёмная задача — суммарно нельзя больше {MAX_TOTAL_RECORDS} компаний.'
        )
        return ASK_LIMIT
    context.user_data['limit'] = limit
    urls = context.user_data.get('urls', [])
    if len(urls) == 1:
        scope = f'Соберу до {limit} компаний по ссылке:\n\n   {urls[0]}'
    else:
        urls_block = '\n'.join(f'   {i}. {u}' for i, u in enumerate(urls, 1))
        scope = (
            f'Соберу до {limit} компаний с каждой из {len(urls)} ссылок:\n\n'
            f'{urls_block}'
        )
    await update.message.reply_text(
        f'{scope}\n\nЗапустить?',
        reply_markup=_confirm_keyboard(),
    )
    return CONFIRM


async def _run_parse_job(
    app: Application,  # type: ignore[type-arg]
    chat_id: int,
    user_id: int,
    job_id: str,
    final_urls: list[str],
    limit: int,
    job_root: Path,
    per_url_csvs: list[Path],
    progress_msg: Any,
) -> None:
    """Фоновый воркер: парсинг → слияние → отправка файла."""
    bot_data = app.bot_data
    sem = _parse_semaphore(bot_data)

    try:
        await _run_parse_job_inner(
            app, bot_data, sem,
            chat_id, user_id, job_id, final_urls, limit, job_root, per_url_csvs, progress_msg,
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error('[%s] user=%d job FAILED: %s', job_id, user_id, type(e).__name__)
        error_collector.capture('bot._run_parse_job', e, {'chat_id': chat_id, 'job_id': job_id})
        _cleanup_tree(job_root)
        try:
            if not _job_cancelled(bot_data, user_id, job_id):
                await app.bot.send_message(chat_id=chat_id, text='Внутренняя ошибка парсера. Попробуйте позже — детали в /errors.')
        except Exception:
            pass
    finally:
        logger.info('[%s] user=%d job END', job_id, user_id)
        _clear_active_job(bot_data, user_id, job_id)


async def _run_parse_job_inner(
    app: Application,  # type: ignore[type-arg]
    bot_data: dict[str, Any],
    sem: asyncio.Semaphore,
    chat_id: int,
    user_id: int,
    job_id: str,
    final_urls: list[str],
    limit: int,
    job_root: Path,
    per_url_csvs: list[Path],
    progress_msg: Any,
) -> None:
    url_total = len(final_urls)

    # Индекс URL'а, который парсится сейчас. -1 = ничего ещё не стартовало,
    # url_total = все URL'ы завершены. Progress-loop читает это значение,
    # чтобы показать одну из трёх стадий: ✅ готово / ⏳ парсится / ⌛ ожидает.
    state: dict[str, int] = {'current': -1, 'completed': 0}
    parser_failures: list[ParserRunError] = []

    async def parse_sequentially() -> None:
        for idx, url in enumerate(final_urls):
            if not _job_is_current(bot_data, user_id, job_id) or _job_cancelled(bot_data, user_id, job_id):
                logger.info('[%s] user=%d url [%d/%d] skipped (job cancelled)', job_id, user_id, idx + 1, url_total)
                break
            state['current'] = idx
            logger.info('[%s] user=%d url [%d/%d] sequential start', job_id, user_id, idx + 1, url_total)
            async with sem:  # cross-user throttle, в рамках джобы — без эффекта
                try:
                    await run_parser_for_url(
                        url, max_records=limit, out_path=per_url_csvs[idx],
                        job_id=job_id, url_idx=idx + 1, url_total=url_total,
                    )
                except ParserRunError as e:
                    parser_failures.append(e)
                    error_collector.capture(
                        'bot.run_parser_partial',
                        e,
                        {
                            'chat_id': chat_id,
                            'job_id': job_id,
                            'url_idx': idx + 1,
                            'url_total': url_total,
                            'records': e.records,
                            'exit_code': e.exit_code,
                        },
                    )
                except Exception as e:
                    error_collector.capture('bot.run', e, {'chat_id': chat_id, 'job_id': job_id})
            state['completed'] = idx + 1

    driver = asyncio.create_task(parse_sequentially())
    active_job = _get_active_job(bot_data, user_id)
    if active_job and active_job.get('job_id') == job_id:
        active_job['tasks'] = [driver]

    def _render_progress() -> str:
        current = state['current']
        completed = state['completed']
        lines = ['Прогресс:']
        for i, url in enumerate(final_urls, 1):
            short = url[:60] + ('…' if len(url) > 60 else '')
            n = count_csv_rows(per_url_csvs[i - 1])
            idx = i - 1
            if idx < completed:
                lines.append(f'  ✅ {i}. {short} — {n} компаний')
            elif idx == current:
                lines.append(f'  ⏳ {i}. {short} — {n} из {limit}')
            else:
                lines.append(f'  ⌛ {i}. {short} — в очереди')
        return '\n'.join(lines)

    last_progress_text: dict[str, str] = {'text': ''}

    async def _push_progress() -> None:
        new_text = _render_progress()
        if new_text == last_progress_text['text']:
            return
        try:
            await progress_msg.edit_text(new_text)
            last_progress_text['text'] = new_text
        except Exception:
            pass

    async def progress_loop() -> None:
        while _job_is_current(bot_data, user_id, job_id) and not driver.done():
            await asyncio.sleep(3)
            await _push_progress()

    logger.info('[%s] user=%d job start | urls=%d limit=%d', job_id, user_id, url_total, limit)
    progress_task = asyncio.create_task(progress_loop())
    try:
        await asyncio.wait_for(driver, timeout=PARSE_JOB_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning('[%s] user=%d job TIMEOUT after %ds', job_id, user_id, PARSE_JOB_TIMEOUT_SECONDS)
        if not driver.done():
            driver.cancel()
        await asyncio.gather(driver, return_exceptions=True)
        if _job_is_current(bot_data, user_id, job_id):
            await app.bot.send_message(chat_id=chat_id, text='Парсинг прерван по таймауту.')
        _cleanup_tree(job_root)
        return
    except asyncio.CancelledError:
        logger.info('[%s] user=%d job CANCELLED', job_id, user_id)
        if not driver.done():
            driver.cancel()
        await asyncio.gather(driver, return_exceptions=True)
        _cleanup_tree(job_root)
        raise
    finally:
        progress_task.cancel()
        await asyncio.gather(progress_task, return_exceptions=True)

    if not _job_is_current(bot_data, user_id, job_id) or _job_cancelled(bot_data, user_id, job_id):
        _cleanup_tree(job_root)
        return

    # Финальный тик: на маленьких задачах CSV сбрасывается на диск только
    # при закрытии файла, а к этому моменту progress_loop уже вышел —
    # показать реальные числа вместо застрявшего «0 из N».
    await _push_progress()

    # Генерируем имя файла: город_ниша или просто result
    cities: set[str] = set()
    niches: set[str] = set()
    for url in final_urls:
        city, niche = _extract_city_niche(url)
        if city:
            cities.add(city)
        if niche:
            niches.add(niche)

    if cities and niches:
        city_niche = _sanitize_filename_part(f"{'_'.join(sorted(cities))}_{niches.pop()}")
        csv_filename = f'{city_niche}.csv'
    else:
        csv_filename = 'result.csv'

    logger.info('[%s] user=%d parsing done | starting merge', job_id, user_id)
    final_path = job_root / csv_filename
    dedup = Dedup()
    stats = merge_results(per_url_csvs, final_path, chat_id=chat_id, dedup=dedup)
    logger.info('[%s] user=%d merge done | total_records=%d written=%d', job_id, user_id, stats['total_read'], stats['written'])

    for part_path in per_url_csvs:
        part_path.unlink(missing_ok=True)

    zero_hint = (
        '\n\nКомпаний не нашлось. Скорее всего, 2ГИС временно ограничил запрос — '
        'подождите минуту и попробуйте снова. Подробности в /errors.'
    ) if stats['total_read'] == 0 else ''
    partial_hint = ''
    if parser_failures:
        failed_records = sum(e.records for e in parser_failures)
        partial_hint = (
            f'\n\nЧасть ссылок не отработала до конца — {len(parser_failures)} из {url_total}. '
            f'Уже собранное сохранено ({failed_records} компаний). '
            'Запустите проблемные ссылки повторно — подробности в /errors.'
        )

    summary = (
        f'Готово.\n\n'
        f'В итоговом файле — {stats["written"]} компаний.\n'
        f'Дубли: {stats["duplicates_skipped"]}, ошибки слияния: {stats["errors"]}.'
        f'{partial_hint}'
        f'{zero_hint}'
    )
    await app.bot.send_message(chat_id=chat_id, text=summary)

    if stats['written'] == 0:
        _cleanup_tree(job_root)
        return

    stem = Path(csv_filename).stem
    xlsx_path = job_root / f'{stem}.xlsx'
    try:
        csv_to_xlsx(final_path, xlsx_path)
        send_path: Path = xlsx_path
        send_name = f'{stem}.xlsx'
    except Exception as e:
        error_collector.capture('bot.xlsx_convert', e, {'chat_id': chat_id})
        send_path = final_path
        send_name = csv_filename

    with open(send_path, 'rb') as f:
        try:
            await app.bot.send_document(chat_id=chat_id, document=f, filename=send_name)
        except Exception as e:
            error_collector.capture('bot.send_document', e)

    webhook_url = get_bitrix_webhook(chat_id)
    if webhook_url or DRY_RUN:
        token = str(uuid.uuid4())
        _pending_results_store(bot_data)[token] = {
            'user_id': user_id,
            'chat_id': chat_id,
            'csv_path': str(final_path),
            'temp_root': str(job_root),
            'created_at': time.time(),
            'leads_count': stats['written'],
        }
        await app.bot.send_message(
            chat_id=chat_id,
            text='Результат готов. Добавить компании в Bitrix24?',
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton('📤 Добавить в Bitrix24', callback_data=f'bx_confirm:{token}'),
            ]]),
        )
    else:
        _cleanup_tree(job_root)


@auth_only
@rate_limit_check
async def on_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if (query.data or '') != 'go:yes':
        await query.edit_message_text('❌ Отменено.')
        return ConversationHandler.END

    chat_id = _chat_id(update)
    user_id = _user_id(update)
    urls: list[str] = context.user_data.get('urls', [])
    limit: int = context.user_data.get('limit', 100)

    _cleanup_pending_for_user(context, user_id)
    context.user_data.pop('pending_bitrix_token', None)

    final_urls = list(urls)
    if len(final_urls) * limit > MAX_TOTAL_RECORDS:
        await query.edit_message_text('❌ Задача превышает лимиты безопасности.')
        return ConversationHandler.END

    # Отменяем предыдущий запуск если он ещё идёт
    await _cancel_active_job(context, user_id)

    word = 'ссылку' if len(final_urls) == 1 else 'ссылок'
    await query.edit_message_text(f'Запускаю {len(final_urls)} {word} — это займёт несколько минут.')
    progress_msg = await context.bot.send_message(chat_id=chat_id, text='Готовлю Chrome…')

    job_id = str(uuid.uuid4())
    job_root = Path(tempfile.mkdtemp(prefix='p2gis_job_'))
    per_url_csvs: list[Path] = [
        job_root / f'part_{idx + 1}.csv' for idx, _ in enumerate(final_urls)
    ]

    active_job_entry: dict[str, Any] = {
        'job_id': job_id,
        'job_root': job_root,
        'tasks': [],
        'driver_task': None,
        'cancelled': False,
    }
    _active_jobs_store(context.application.bot_data)[user_id] = active_job_entry

    # Запускаем парсинг в фоне — on_confirm сразу возвращает END,
    # чтобы ConversationHandler не блокировал /status и другие команды.
    # Прямая ссылка на active_job_entry гарантирует, что driver_task будет
    # записан до первого await в event loop (create_task не уступает управление).
    active_job_entry['driver_task'] = context.application.create_task(
        _run_parse_job(
            context.application, chat_id, user_id,
            job_id, final_urls, limit, job_root, per_url_csvs, progress_msg,
        ),
        update=update,
    )
    return ConversationHandler.END


@auth_only
@rate_limit_check
async def on_bitrix_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        _, token = (query.data or '').split(':', 1)
    except ValueError:
        await query.answer()
        return
    pending = _pending_results_store(context.application.bot_data).get(token)
    if not pending:
        await query.answer('Данные не найдены или уже были отправлены.', show_alert=True)
        return
    if pending.get('user_id') != _user_id(update) or pending.get('chat_id') != _chat_id(update):
        await query.answer('❌ Это действие доступно только владельцу результата.', show_alert=True)
        return

    await query.answer()
    count = pending.get('leads_count')
    count_line = f' ({count} шт.)' if isinstance(count, int) else ''
    await query.edit_message_text(
        f'Вы уверены, что хотите отправить компании в Bitrix24{count_line}?',
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton('✅ Да, отправить', callback_data=f'bx_push:{token}'),
            InlineKeyboardButton('❌ Отмена', callback_data=f'bx_cancel:{token}'),
        ]]),
    )


@auth_only
@rate_limit_check
async def on_bitrix_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        _, token = (query.data or '').split(':', 1)
    except ValueError:
        await query.answer()
        return
    _pending_results_store(context.application.bot_data).pop(token, None)

    await query.answer()
    await query.edit_message_text('❌ Отправка отменена.')


@auth_only
@rate_limit_check
async def on_bitrix_push(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        _, token = (query.data or '').split(':', 1)
    except ValueError:
        await query.answer()
        return
    pending = _pending_results_store(context.application.bot_data).get(token)
    if not pending:
        await query.answer('Данные не найдены или уже были отправлены.', show_alert=True)
        return
    if pending.get('user_id') != _user_id(update) or pending.get('chat_id') != _chat_id(update):
        await query.answer('❌ Это действие доступно только владельцу результата.', show_alert=True)
        return

    await query.answer()
    await query.edit_message_reply_markup(reply_markup=None)
    _pending_results_store(context.application.bot_data).pop(token, None)
    csv_path = Path(pending['csv_path'])
    temp_root = Path(pending['temp_root'])
    webhook_url = get_bitrix_webhook(_chat_id(update))
    if not webhook_url and not DRY_RUN:
        _cleanup_tree(temp_root)
        await query.answer('Bitrix webhook не настроен.', show_alert=True)
        return
    leads = read_merged_csv(csv_path)
    if not leads:
        _cleanup_tree(temp_root)
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=None)
        await context.bot.send_message(chat_id=_chat_id(update), text='Нечего отправлять.')
        return

    bot_data = context.application.bot_data
    active_bitrix = _bitrix_active_store(bot_data)
    push_user_id = _user_id(update)
    if push_user_id in active_bitrix:
        await query.answer('Отправка уже идёт. Дождись завершения.', show_alert=True)
        return
    active_bitrix.add(push_user_id)

    await query.answer()

    try:
        await query.edit_message_text('⏳ Подготовка к отправке…')
    except Exception:
        pass

    total = len(leads)
    # ~1с на лид (1с sleep × 1 запрос crm.lead.add; дедуп делается локально по предзагруженным TITLE)
    est_min = max(1, round(total * 1.0 / 60))
    chat_id = _chat_id(update)
    logger.info('user=%d bitrix push start | leads=%d', push_user_id, total)
    progress_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f'⏳ Отправляю {total} лидов в Bitrix24…\nОжидаемое время: ~{est_min} мин.',
    )

    ctx = mp.get_context('spawn')
    progress_q = ctx.Queue()
    result_q = ctx.Queue()
    proc = ctx.Process(
        target=_push_leads_worker,
        args=(webhook_url, str(csv_path), progress_q, result_q),
        daemon=True,
    )
    proc.start()
    _bitrix_procs_store(bot_data)[push_user_id] = proc

    async def _update_progress() -> None:
        last_text = ''
        while True:
            try:
                item = progress_q.get_nowait()
            except Exception:
                await asyncio.sleep(1)
                continue
            if item is None:
                break
            processed, ttl, pushed, skipped, errs = item
            pct = int(processed / ttl * 100) if ttl else 0
            new_text = (
                f'⏳ Bitrix: {processed}/{ttl} ({pct}%)\n'
                f'✅ Добавлено: {pushed} | 🔄 Дублей: {skipped} | ❌ Ошибок: {errs}'
            )
            if new_text != last_text:
                try:
                    await progress_msg.edit_text(new_text)
                    last_text = new_text
                except Exception:
                    pass

    progress_task = asyncio.create_task(_update_progress())
    try:
        start_ts = time.time()
        result: dict[str, int] | None = None
        while time.time() - start_ts < BITRIX_PUSH_TIMEOUT_SECONDS:
            if not proc.is_alive() and result_q.empty():
                raise RuntimeError('Bitrix worker exited unexpectedly')
            if not proc.is_alive() and not result_q.empty():
                response = result_q.get_nowait()
                if 'error' in response:
                    raise RuntimeError(str(response['error']))
                result = response['result']
                break
            await asyncio.sleep(1)
        else:
            raise asyncio.TimeoutError
    except asyncio.TimeoutError:
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=1)
        error_collector.capture('bot.bitrix_push', TimeoutError('push_leads timeout'))
        await progress_msg.edit_text('❌ Отправка в Bitrix прервана по таймауту.')
        return
    except Exception as e:
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5)
        error_collector.capture('bot.bitrix_push', e)
        await progress_msg.edit_text(
            '❌ Не удалось получить список существующих лидов из Bitrix. '
            'Отправка отменена — повтори позже.'
        )
        return
    finally:
        _kill_bitrix_proc(bot_data, push_user_id)
        _bitrix_active_store(bot_data).discard(push_user_id)
        try:
            progress_q.put_nowait(None)
        except Exception:
            pass
        await progress_task
        _cleanup_tree(temp_root)

    logger.info(
        'user=%d bitrix push done | pushed=%d skipped=%d errors=%d',
        push_user_id, result['pushed'], result['skipped_duplicates'], result['errors'],
    )
    await progress_msg.edit_text(
        f'✅ Готово! Отправлено в Bitrix: {result["pushed"]}\n'
        f'🔄 Дублей пропущено: {result["skipped_duplicates"]}\n'
        f'❌ Ошибок: {result["errors"]}'
    )


@auth_only
@rate_limit_check
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = _user_id(update)
    active_job = _get_active_job(context.application.bot_data, user_id)
    tasks: list[asyncio.Task] = list(active_job.get('tasks', [])) if active_job else []
    if active_job and not tasks:
        await update.message.reply_text('Есть активная задача: подготовка запуска.')
        return
    if not tasks:
        await update.message.reply_text('Активных задач нет.')
        return
    pending = sum(1 for t in tasks if not t.done())
    done = sum(1 for t in tasks if t.done())
    await update.message.reply_text(
        f'Активных задач: {pending} в работе, {done} завершено.'
    )


@auth_only
@rate_limit_check
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = _user_id(update)
    was_cancelled = await _cancel_active_job(context, user_id)
    _cleanup_pending_for_user(context, user_id)
    if not was_cancelled:
        await update.message.reply_text('Активных задач нет.')
        return
    await update.message.reply_text('Отменяю активную задачу.')


def _kill_bitrix_proc(bot_data: dict[str, Any], user_id: int) -> bool:
    proc: mp.Process | None = _bitrix_procs_store(bot_data).pop(user_id, None)
    if proc is None:
        return False
    if proc.is_alive():
        proc.terminate()
        proc.join(timeout=5)
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=1)
    return True


@auth_only
@rate_limit_check
async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Остановить всё: парсер и отправку в Bitrix24."""
    user_id = _user_id(update)
    bot_data = context.application.bot_data
    stopped_parser = await _cancel_active_job(context, user_id)
    stopped_bitrix = _kill_bitrix_proc(bot_data, user_id)
    _bitrix_active_store(bot_data).discard(user_id)
    _cleanup_pending_for_user(context, user_id)
    if stopped_bitrix:
        logger.info('user=%d bitrix push stopped by /stop', user_id)
    if not stopped_parser and not stopped_bitrix:
        await update.message.reply_text('Нечего останавливать.')
        return
    parts = []
    if stopped_parser:
        parts.append('парсер')
    if stopped_bitrix:
        parts.append('отправка в Bitrix24')
    await update.message.reply_text(f'⛔ Остановлено: {", ".join(parts)}.')


@auth_only
@rate_limit_check
async def cmd_dialog_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _cancel_active_job(context, _user_id(update))
    _cleanup_pending_for_user(context, _user_id(update))
    context.user_data.clear()
    if update.message:
        await update.message.reply_text('Диалог сброшен. Активная задача отменена, если была.')
    return ConversationHandler.END


# ---------- main ----------

async def _set_commands(app: Application) -> None:  # type: ignore[type-arg]
    await app.bot.set_my_commands([
        BotCommand('start',  'Приветствие и краткая справка'),
        BotCommand('parse',  'Запустить парсинг 2GIS'),
        BotCommand('status', 'Сколько задач сейчас в работе'),
        BotCommand('cancel', 'Отменить парсер'),
    ])


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            'BOT_TOKEN не задан. Положи его в .env (BOT_TOKEN=...) '
            'либо пропиши в bot/config.py.'
        )
    validate_runtime_config()

    app = Application.builder().token(BOT_TOKEN).post_init(_set_commands).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler('parse', cmd_parse, filters=filters.ChatType.PRIVATE)],
        states={
            ASK_URLS: [MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, on_urls)],
            ASK_LIMIT: [MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, on_limit)],
            CONFIRM: [CallbackQueryHandler(on_confirm, pattern=r'^go:')],
        },
        fallbacks=[
            CommandHandler('cancel', cmd_dialog_cancel, filters=filters.ChatType.PRIVATE),
            CommandHandler('status', cmd_status,        filters=filters.ChatType.PRIVATE),
        ],
        allow_reentry=True,
        per_message=False,
    )

    app.add_handler(CommandHandler('start', cmd_start, filters=filters.ChatType.PRIVATE))
    app.add_handler(conv)
    app.add_handler(CommandHandler('status', cmd_status, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler('cancel', cmd_cancel, filters=filters.ChatType.PRIVATE))
    app.add_handler(CallbackQueryHandler(on_bitrix_confirm, pattern=r'^bx_confirm:'))
    app.add_handler(CallbackQueryHandler(on_bitrix_push, pattern=r'^bx_push:'))
    app.add_handler(CallbackQueryHandler(on_bitrix_cancel, pattern=r'^bx_cancel:'))

    from .admin import register_admin_handlers
    register_admin_handlers(app)

    logger.info('Бот запущен. DRY_RUN=%s', DRY_RUN)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
