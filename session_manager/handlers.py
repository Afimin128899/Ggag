import asyncio
import inspect
import json
import logging
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, replace
from enum import Enum, auto
from datetime import UTC, datetime
from collections.abc import Awaitable, Callable
from html import escape
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from types import SimpleNamespace

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Chat, ErrorEvent, FSInputFile, Message
from .services import new_profile, change_connection, verify_connection

from telethon import errors as tl_errors

from .accounts import Accounts, Item, OperationError, PAGE_SIZE, error_message, is_skipped, load_session_meta
from .bulk import MAX_ACCOUNTS, import_archive
from .config import Account, Settings, SettingsStore, positive_id
from .devices import DEVICE_PRESETS, PRESETS_BY_KEY, preset_display_name, resolve_device_preset
from .emoji import Appearance
from .database import Database
from .keyboards import tg_emoji
from .middlewares import owner_message
from .preferences import PREFERENCE_SPECS, Preferences, SPECS_BY_KEY
from .states import Phase
from .jobs import Outcome, Reports, summary
from .local_dialog import InputCancelled
from .login import Progress, authorize

log = logging.getLogger(__name__)
CONFIRMATION_SECONDS = 300


class Actions(Enum):
    RELOGIN = auto()
    RESET_DEVICE = auto()
    DELETE_SAVED = auto()
    FORGET_PROFILE = auto()
    RESET_PREFS = auto()
    REMOVE_ADMIN = auto()
    RECREATE_ALL = auto()
    FORGET_ALL = auto()


@dataclass(frozen=True)
class Pending:
    expires: float
    owner: int
    message: int
    action: Actions
    alias: str
    key: int
    label: str | None


class Confirmations:
    def __init__(self):
        self.pending: dict[str, Pending] = {}

    def issue(self, owner: int, message: int, action: Actions, alias: str, key: int, label: str | None = None) -> str:
        now = monotonic()
        self.pending = {token: entry for token, entry in self.pending.items() if now < entry.expires}
        if len(self.pending) >= 512:
            del self.pending[next(iter(self.pending))]
        token = token_urlsafe(12)
        self.pending[token] = Pending(now + CONFIRMATION_SECONDS, owner, message, action, alias, key, label)
        return token

    def _take(self, token: str, owner: int, message: int, *, selection: bool) -> Pending | None:
        entry = self.pending.get(token)
        if entry is None or (entry.owner, entry.message) != (owner, message):
            return None
        if monotonic() >= entry.expires:
            del self.pending[token]
            return None
        if (entry.label is not None) != selection:
            return None
        del self.pending[token]
        return entry

    def select(self, token: str, owner: int, message: int) -> Pending | None:
        return self._take(token, owner, message, selection=True)

    def take(self, token: str, owner: int, message: int) -> tuple[Actions, str, int] | None:
        entry = self._take(token, owner, message, selection=False)
        if entry is None:
            return None
        return entry.action, entry.alias, entry.key

    def clear_message(self, owner: int, message: int) -> None:
        self.pending = {
            token: entry
            for token, entry in self.pending.items()
            if (entry.owner, entry.message) != (owner, message)
        }


@dataclass
class Run:
    token: str
    action: str
    destination: str
    monitor: Message | None
    batch: bool
    counts: Counter
    step: str = 'Запускаю операцию…'
    task: asyncio.Task | None = None
    cancelled: bool = False
    running: bool = False
    done: bool = False
    repaint: asyncio.Task | None = None
    next_edit: float = 0
    total: int = 1
    stoppable: bool = True


def _create_admin_session(
    settings: Settings,
    accounts: Accounts,
    store: SettingsStore,
    *,
    is_primary: bool,
    root_settings: Settings,
    root_store: SettingsStore,
    on_remove_admin: Callable[[int], Awaitable[None]],
) -> SimpleNamespace:
    pending = Confirmations()
    appearance = Appearance()
    button = appearance.button
    directory = getattr(settings, 'sessions_dir', None)
    bot_token = getattr(settings, 'bot_token', '')
    bot_id = bot_token.split(':')[0] if ':' in bot_token else 'bot'
    path = directory / f'.ui-{settings.owner_id}-{bot_id}.sqlite' if directory else None
    database = Database(path)
    reports = Reports(database)
    prefs = Preferences(database)
    interrupted = database.get('operation')
    if interrupted:
        reports.record(interrupted, Outcome.ERROR, 'Бот перезапустился. Проверьте результат операции.', finish=True)
    phase = Phase.READY
    appearance.message_id = int(database.get('message', '0'))
    profiles_page = int(database.get('profiles_page', '0'))
    device_preset = database.get('device_preset', 'random') or 'random'
    device_origin = 'profiles:0'
    origin = ''
    retry_task: asyncio.Task | None = None
    read_task: asyncio.Task | None = None
    blocked_until = 0.0
    last_press = ('', 0.0)
    pending_input: tuple[str, asyncio.Future[str]] | None = None
    temp_uploads: list[Path] = []
    pending_json: list[Path] = []

    def is_admin(user_id: int | None) -> bool:
        return user_id is not None and (
            user_id == root_settings.owner_id or user_id in getattr(root_settings, 'admin_ids', ())
        )

    def actor_id(message: Message) -> int:
        chat = getattr(message, 'chat', None)
        return getattr(chat, 'id', settings.owner_id) or settings.owner_id

    def _sync_message_refs(previous: int, result: Message) -> None:
        if database.get('message') != str(appearance.message_id):
            database.set('message', str(appearance.message_id))
        if previous != appearance.message_id:
            for token, entry in list(pending.pending.items()):
                if entry.message == previous:
                    pending.pending[token] = replace(entry, message=appearance.message_id)
            if current and current.monitor and current.monitor.message_id == previous:
                current.monitor = result

    async def show(message: Message, text: str, rows: list, **options) -> None:
        nonlocal retry_task, blocked_until
        if retry_task and retry_task is not asyncio.current_task():
            retry_task.cancel()
        async def later(delay: float) -> None:
            await asyncio.sleep(delay)
            async with menu_lock:
                await show(message, text, rows, **options)
        delay = blocked_until - monotonic()
        if delay > 0:
            retry_task = asyncio.create_task(later(delay))
            return
        previous = message.message_id
        options.setdefault('raw_html', True)
        options.setdefault('protect_content', prefs.get('protect_content'))
        try:
            async with asyncio.timeout(12):
                result = await appearance.show(message, text, rows, **options)
        except TelegramRetryAfter as error:
            blocked_until = monotonic() + error.retry_after
            retry_task = asyncio.create_task(later(error.retry_after))
            return
        except (TimeoutError, TelegramNetworkError):
            retry_task = asyncio.create_task(later(3))
            return
        _sync_message_refs(previous, result)

    async def update_markup(message: Message, rows: list) -> None:
        nonlocal retry_task, blocked_until
        if retry_task and retry_task is not asyncio.current_task():
            retry_task.cancel()
        delay = blocked_until - monotonic()
        if delay > 0:
            return
        previous = message.message_id
        try:
            async with asyncio.timeout(12):
                result = await appearance.update_markup(message, rows)
        except TelegramRetryAfter as error:
            blocked_until = monotonic() + error.retry_after
            return
        except (TimeoutError, TelegramNetworkError):
            return
        _sync_message_refs(previous, result)

    menu_lock = asyncio.Lock()
    current: Run | None = None
    page_parents: dict[tuple[str, str, int], int] = {}
    home = [button('Главное меню', 'home')]

    def profiles_back() -> list:
        return navigation(f'profiles:{profiles_page}')

    def main_rows() -> list:
        return [
            [button('Аккаунты', 'profiles:0')],
            [button('Проверить все', 'check_all'), button('Ход операции', 'run')],
            [button('Подключение', 'settings'), button('Настройки бота', 'prefs')],
        ]

    def main_text() -> str:
        active = (
            f'{tg_emoji("run")} Выполняется: <b>{escape(current.action)}</b>'
            if current and not current.done
            else f'{tg_emoji("clock")} Статус: <code>ожидание команды</code>'
        )
        return (
            '<b>Главное меню</b>\n'
            f'{tg_emoji("profiles")} Профилей: <code>{len(settings.accounts)}</code> · '
            f'{tg_emoji("devices")} Устройство: <code>{escape(preset_display_name(device_preset))}</code>\n'
            f'{active}\n\n'
            f'{tg_emoji("profiles")} <b>Аккаунты</b> — управление профилями, вход и импорт <code>.session</code>\n'
            f'{tg_emoji("check_all")} <b>Проверить все</b> — массовая проверка авторизации сессий\n'
            f'{tg_emoji("connection")} <b>Подключение</b> — API ID / API HASH и проверка связи с Telegram\n'
            f'{tg_emoji("prefs")} <b>Настройки бота</b> — подтверждения, защита, прогресс и устройство'
        )

    def prefs_rows() -> list:
        rows = [[button(prefs.button_text(spec.key), f'toggle:{spec.key}')] for spec in PREFERENCE_SPECS]
        rows.append([button(f'Устройство входа: {preset_display_name(device_preset)}', 'device_menu', 'devices')])
        if is_primary:
            rows.append([button('Администраторы', 'admins', 'profiles')])
        rows.append([button('Сбросить по умолчанию', 'prefs_reset')])
        rows.append(home)
        return rows

    def admins_rows() -> list:
        extra = getattr(root_settings, 'admin_ids', ())
        labels = json.loads(database.get('admin_labels', '{}') or '{}')
        rows = [
            [button(f'Удалить {labels.get(str(uid), f"ID {uid}")}', f'del_admin:{uid}', 'forget')]
            for uid in extra
        ]
        rows.append([button('Добавить администратора', 'add_admin', 'add')])
        rows.append(navigation('prefs'))
        return rows

    def admins_text() -> str:
        extra = getattr(root_settings, 'admin_ids', ())
        labels = json.loads(database.get('admin_labels', '{}') or '{}')
        lines = [
            '<b>Администраторы бота</b>',
            f'{tg_emoji("admins")} Главный администратор: <code>{root_settings.owner_id}</code>',
        ]
        if extra:
            lines.append(f'\n{tg_emoji("profiles")} <b>Дополнительные администраторы:</b>')
            for uid in extra:
                label = labels.get(str(uid), '')
                suffix = f' ({escape(label)})' if label else ''
                lines.append(f'• <code>{uid}</code>{suffix}')
        else:
            lines.append(f'\n{tg_emoji("info")} <i>Дополнительные администраторы пока не добавлены.</i>')
        lines.append(f'\n{tg_emoji("idea")} <i>Каждый дополнительный администратор получает свою базу данных и каталог сессий. Отправьте @username или числовой ID.</i>')
        return '\n'.join(lines)

    async def resolve_admin_input(raw: str, bot: Bot) -> tuple[int, str]:
        text = raw.strip()
        if text.isdigit():
            return positive_id(text, 'Telegram ID администратора'), ''
        cleaned = re.sub(r'^https?://t\.me/', '', text, flags=re.IGNORECASE).lstrip('@').strip()
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', cleaned):
            raise OperationError('Укажите корректный @username (от 4 символов) или числовой Telegram ID.')
        try:
            chat = await bot.get_chat(f'@{cleaned}')
            if getattr(chat, 'type', None) == 'private' and getattr(chat, 'id', 0) > 0:
                return int(chat.id), f'@{cleaned}'
        except TelegramAPIError:
            pass
        for alias in settings.accounts:
            try:
                async with asyncio.timeout(15), accounts.authorized(alias) as client:
                    entity = await client.get_entity(cleaned)
                    uid = getattr(entity, 'id', 0)
                    if uid and not getattr(entity, 'bot', False) and not getattr(entity, 'broadcast', False):
                        return int(uid), f'@{cleaned}'
            except Exception:
                continue
        raise OperationError(
            f'Не удалось найти @{cleaned}. Попросите пользователя нажать /start в боте или укажите его числовой Telegram ID.'
        )

    def device_rows() -> list:
        rows = [[button('Случайное устройство', 'set_device:random', 'confirm' if device_preset == 'random' else 'random')]]
        pair: list = []
        for preset in DEVICE_PRESETS:
            icon_key = 'confirm' if device_preset == preset.key else 'devices'
            pair.append(button(preset.label, f'set_device:{preset.key}', icon_key))
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)
        rows.append(navigation(device_origin or f'profiles:{profiles_page}'))
        return rows

    def device_menu_text() -> str:
        if device_preset in PRESETS_BY_KEY:
            selected = PRESETS_BY_KEY[device_preset]
            spec_block = (
                f'{tg_emoji("devices")} Модель (<code>device</code>): <code>{escape(selected.device)}</code>\n'
                f'{tg_emoji("settings")} Система (<code>sdk</code>): <code>{escape(selected.sdk)}</code>\n'
                f'{tg_emoji("info")} Клиент (<code>app_version</code>): <code>{escape(selected.app_version)}</code>\n'
                f'{tg_emoji("connection")} Платформа (<code>lang_pack</code>): <code>{escape(selected.lang_pack)}</code>\n'
                f'{tg_emoji("random")} Язык (<code>lang_code</code>): <code>случайный при входе</code>'
            )
        else:
            spec_block = (
                f'{tg_emoji("random")} Режим: <code>случайная модель + случайный язык при каждом входе</code>\n'
                f'{tg_emoji("connection")} Платформы: <code>macos / tdesktop / ios / android</code>'
            )
        return (
            '<b>Устройство для входа</b>\n'
            f'{tg_emoji("confirm")} Выбрано: <b>{escape(preset_display_name(device_preset))}</b>\n'
            f'{spec_block}\n\n'
            f'{tg_emoji("devices")} <b>Ноутбуки и ПК:</b> MacBook Pro M3, Lenovo ThinkPad X1, ASUS ROG Zephyrus, Dell XPS 15, Ubuntu Desktop\n'
            f'{tg_emoji("phone")} <b>Apple iOS:</b> iPhone 16 Pro Max, iPhone 15 Pro, iPhone 14, iPad Pro M4\n'
            f'{tg_emoji("home")} <b>Android:</b> Samsung Galaxy S24 Ultra, Google Pixel 9 Pro, Xiaomi 14 Pro, OnePlus 12'
        )

    def account_rows(alias: str) -> list:
        return [
            [button('Проверить вход', f'status:{alias}'), button('Получить код', f'code:{alias}', 'login')],
            [button('Устройства', f'devices:{alias}:0'), button('Очистить «Избранное»', f'saved:{alias}:0')],
            [button('Получить .session', f'export:{alias}', 'import'), button('Повторный вход', f'login:{alias}')],
            [button('Убрать профиль', f'forget:{alias}')],
            profiles_back(),
        ]

    def profile_rows(page: int) -> list:
        aliases = list(settings.accounts)
        page = min(page, max(0, (len(aliases) - 1) // PAGE_SIZE))
        start = page * PAGE_SIZE
        rows = [
            [button(settings.accounts[alias].button_label(), f'account:{alias}', 'profiles')]
            for alias in aliases[start:start + PAGE_SIZE]
        ]
        if page or start + PAGE_SIZE < len(aliases):
            rows.append([
                button(text, f'profiles:{index}', icon)
                for text, index, icon in [('Назад', page - 1, 'back'), ('Далее', page + 1, None)]
                if 0 <= index <= (len(aliases) - 1) // PAGE_SIZE
            ])
        return [
            *rows,
            [button('Обновить', f'profiles:{page}', 'run')],
            [button('Добавить аккаунт', 'add')],
            [button('Импортировать .session', 'import')],
            [button(f'Загрузить архив (до {MAX_ACCOUNTS})', 'archive', 'import')],
            *([
                [button('Скачать все (.zip)', 'export_all', 'export')],
                [button('Пересоздать все сессии', 'recreate_all', 'run')],
                [button('Убрать все профили из бота', 'forget_all', 'forget')],
            ] if aliases else []),
            [button(f'Устройство входа: {preset_display_name(device_preset)}', 'device_menu', 'devices')],
            home,
        ]

    def connect_rows() -> list:
        return [[button('Изменить API ID и API HASH', 'api', 'settings')],
                [button('Проверить соединение', 'connection')], home]

    def account_back(alias: str) -> list:
        return [button('Назад', f'account:{alias}', 'back'), *home]

    def navigation(destination: str) -> list:
        return [button('Назад', destination, 'back'), *home]

    def report_error(label: str, error: Exception, stage: str | None = None, *, finish: bool = False) -> tuple[Outcome, str]:
        outcome = Outcome.SKIPPED if is_skipped(error) else Outcome.ERROR
        detail = error_message(error)
        context = f'{stage}\n' if stage else ''
        log.info('Ошибка операции (%s)', type(error).__name__)
        suffix = f'\nТип: {type(error).__name__}.' if prefs.get('detailed_errors') else ''
        reports.record(label, outcome, f'{context}{detail}{suffix}', finish=finish)
        return outcome, detail

    async def paint_run(run: Run, *, force: bool = False) -> None:
        if run.monitor is None:
            return
        if not force and monotonic() < run.next_edit:
            if run.repaint is None or run.repaint.done():
                async def repaint() -> None:
                    await asyncio.sleep(max(0, run.next_edit - monotonic()))
                    async with menu_lock:
                        if not run.done:
                            await paint_run(run, force=True)
                run.repaint = asyncio.create_task(repaint())
            return
        rows = [[button('Отмена', f'stop:{run.token}')]] if not run.done and run.stoppable else [[button('Отчёты', 'reports:0')]]
        rows.append(navigation(run.destination) if run.destination != 'home' else home)
        percent = min(100, sum(run.counts.values()) * 100 // run.total)
        bar = '▰' * (percent // 10) + '▱' * (10 - percent // 10)
        text = (
            f'<b>{escape(run.action)}</b>\n'
            f'{bar} <code>{percent}%</code>\n\n'
            f'<i>Текущий шаг:</i> {escape(run.step)}\n\n'
            f'{summary(run.counts)}'
        )
        try:
            await show(run.monitor, text, rows, icon='login' if not run.batch else 'run')
        except TelegramAPIError:
            run.monitor = None
        else:
            run.next_edit = monotonic() + 1.2

    async def begin(message: Message, label: str, destination: str, operation: Callable[[Run, Progress], Awaitable[str]], *, batch: bool = False, stoppable: bool = True) -> None:
        nonlocal current
        if current is not None and not current.done:
            if pending_input is not None and current.stoppable:
                current.cancelled = True
                current.monitor = None
                if not pending_input[1].done():
                    pending_input[1].cancel()
                if current.task:
                    await asyncio.gather(current.task, return_exceptions=True)
            else:
                current.monitor = message
                await paint_run(current, force=True)
                return
        run = current = Run(token_urlsafe(9), label, destination, message, batch, Counter())
        run.total = max(1, len(settings.accounts)) if batch else 1
        run.stoppable = stoppable
        database.set('operation', label)

        async def progress(step: str) -> None:
            run.step = step
            if not prefs.get('live_progress'):
                return
            async with menu_lock:
                await paint_run(run)

        async def execute() -> None:
            run.running = True
            log.info('Операция начата')
            try:
                if run.cancelled:
                    raise InputCancelled()
                result = await operation(run, progress)
                run.step = result
                if not batch:
                    run.counts[Outcome.SUCCESS] += 1
                    reports.record(label, Outcome.SUCCESS, result, finish=True)
                log.info('Обработка завершена')
            except (InputCancelled, asyncio.CancelledError):
                run.step = 'Операция отменена.'
                run.counts[Outcome.SKIPPED] += 1
                reports.record(label, Outcome.SKIPPED, run.step, finish=True)
                log.info('Операция отменена')
            except Exception as error:
                outcome, detail = report_error(label, error, run.step, finish=True)
                run.step = detail
                run.counts[outcome] += 1
            finally:
                run.done = True
                if run.repaint:
                    run.repaint.cancel()
                for uploaded in temp_uploads:
                    uploaded.unlink(missing_ok=True)
                temp_uploads.clear()
                pending_json.clear()
                database.set('operation', '')
                if run.monitor is not None:
                    async with menu_lock:
                        await paint_run(run, force=True)

        run.task = asyncio.create_task(execute())
        await paint_run(run, force=True)

    async def bot_prompt(title: str, description: str, fields: list[tuple[str, str, str]]) -> dict[str, str]:
        nonlocal pending_input
        values: dict[str, str] = {}
        for key, label, kind in fields:
            if current is None or current.cancelled:
                raise InputCancelled()
            if kind == 'file':
                hint = 'Отправьте файл .session (и при желании .json) или путь к нему.'
            elif kind == 'archive':
                hint = 'Отправьте ZIP-архив документом в этот чат.'
            else:
                hint = 'Отправьте значение ответным сообщением в этот чат.'
            current.step = f'{title}\n{description}\n\nВведите: {label}\n{hint}'
            async with menu_lock:
                await paint_run(current, force=True)
            fut = asyncio.get_running_loop().create_future()
            pending_input = (kind, fut)
            try:
                values[key] = await asyncio.wait_for(fut, timeout=CONFIRMATION_SECONDS)
            except TimeoutError:
                raise OperationError('Время ожидания ввода истекло (5 минут). Начните операцию заново.') from None
            finally:
                pending_input = None
        if pending_json:
            values['json'] = str(pending_json[-1])
            pending_json.clear()
        return values

    async def shutdown() -> None:
        if pending_input and not pending_input[1].done():
            pending_input[1].cancel()
        for task in (read_task, retry_task):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if current and current.repaint:
            current.repaint.cancel()
            await asyncio.gather(current.repaint, return_exceptions=True)
        if current and current.task and not current.task.done():
            current.monitor = None
            if current.stoppable:
                current.task.cancel()
            await asyncio.gather(current.task, return_exceptions=True)
        database.connection.close()

    async def check_batch(run: Run, progress: Progress) -> str:
        aliases = list(settings.accounts)
        for index, alias in enumerate(aliases, 1):
            label = f'Проверка · {alias}'
            if run.cancelled:
                run.counts[Outcome.SKIPPED] += 1
                reports.record(label, Outcome.SKIPPED, 'Владелец отменил обработку.')
                continue
            await progress(f'{index} из {len(aliases)} · {alias}')
            try:
                await accounts.verify_status(alias)
            except Exception as error:
                outcome, _ = report_error(label, error)
            else:
                outcome = Outcome.SUCCESS
                reports.record(label, outcome, 'Сессия авторизована.')
            run.counts[outcome] += 1
        return f'{"Проверка остановлена" if run.cancelled else "Проверка завершена"} · {len(aliases)} профилей.'

    async def recreate_all(run: Run, progress: Progress) -> str:
        aliases = list(settings.accounts)
        total = len(aliases)
        run.total = max(1, total)
        stopped_by_flood = ''

        async def no_prompt(*_args, **_kwargs) -> dict[str, str]:
            raise OperationError(
                'Нужен ручной ввод (код или пароль 2FA). Выполните «Повторный вход» для этого профиля отдельно.'
            )

        for index, alias in enumerate(aliases, 1):
            label = f'Пересоздание · {alias}'
            if run.cancelled or stopped_by_flood:
                run.counts[Outcome.SKIPPED] += 1
                continue

            async def step(text: str, _index: int = index, _alias: str = alias) -> None:
                await progress(f'{_index} из {total} · {_alias}\n{text}')

            await step('Подготовка…')
            try:
                old_meta = load_session_meta(settings.path(alias))
                stored = old_meta.get('twoFA')
                password = stored.strip() if isinstance(stored, str) and stored.strip() else None
                meta = resolve_device_preset(device_preset).to_meta()
                if getattr(settings, 'api_id', None) and getattr(settings, 'api_hash', None):
                    meta['app_id'] = settings.api_id
                    meta['app_hash'] = settings.api_hash
                phone = await accounts.account_phone(alias)
                last_id = await accounts.latest_code_id(alias)

                async def fetch_code(_alias: str = alias, _last: int = last_id) -> str | None:
                    return await accounts.wait_login_code(_alias, after_id=_last)

                notes: list[str] = []
                updated = await authorize(
                    settings, alias, settings.accounts[alias], step,
                    prompter=no_prompt, meta=meta, phone=phone or None,
                    code_provider=fetch_code, password=password, notes=notes,
                )
                store.profiles(settings, {**settings.accounts, alias: updated})
            except Exception as error:
                outcome, _ = report_error(label, error)
                run.counts[outcome] += 1
                if isinstance(error, (tl_errors.FloodWaitError, tl_errors.FloodPremiumWaitError)):
                    stopped_by_flood = f' Остановлено: Telegram ограничил запросы на {error.seconds} с.'
                continue
            try:
                cleanup = await accounts.wipe_chats(alias, step, lambda: run.cancelled)
            except Exception as error:
                outcome, _ = report_error(label, error, 'Сессия пересоздана, но очистка не выполнена.')
                run.counts[outcome] += 1
                continue
            run.counts[Outcome.SUCCESS] += 1
            reports.record(label, Outcome.SUCCESS, ' '.join([*notes, f'Очистка: {cleanup}']))
        head = 'Пересоздание остановлено' if run.cancelled else 'Пересоздание завершено'
        return f'{head} · профилей: {total}.{stopped_by_flood}'

    def item_rows(items: list[Item], action: Actions, alias: str, message: Message):
        rows = []
        icon = 'devices' if action == Actions.RESET_DEVICE else 'saved'
        for item in items:
            if item.current:
                rows.append([button(f'Текущий · {item.label}', 'current', icon)])
            else:
                token = pending.issue(actor_id(message), message.message_id, action, alias, item.key, item.label)
                rows.append([button(item.label, f'pick:{token}', icon)])
        return rows

    async def show_items(message: Message, view: str, alias: str, offset: int) -> None:
        cursor = None
        if view == 'devices':
            devices = await accounts.devices(alias)
            items = devices[offset:offset + PAGE_SIZE]
            if offset + PAGE_SIZE < len(devices):
                cursor = offset + PAGE_SIZE
            title = (
                f'<b>{escape(alias)} · Устройства</b>\n'
                'Выберите сеанс, который необходимо завершить.\n\n'
                '<i>Текущий сеанс программы завершить нельзя. Telegram может ограничивать сброс устройств в первые 24 часа после входа.</i>'
            )
            operation = Actions.RESET_DEVICE
            empty = f'<b>{escape(alias)} · Устройства</b>\n<i>На этой странице нет активных устройств.</i>'
        else:
            items, cursor = await accounts.saved(alias, offset)
            title = (
                f'<b>{escape(alias)} · Избранное</b>\n'
                'Выберите сообщение по номеру и времени (UTC) для удаления.\n\n'
                '<i>Сообщение будет удалено из вашего «Избранного» безвозвратно.</i>'
            )
            operation = Actions.DELETE_SAVED
            empty = f'<b>{escape(alias)} · Избранное</b>\n<i>На этой странице нет сообщений для удаления.</i>'
        rows = item_rows(items, operation, alias, message)
        paging = []
        if offset:
            previous = (max(0, offset - PAGE_SIZE) if view == 'devices'
                        else page_parents.get((view, alias, offset), 0))
            paging.append(button('Предыдущая страница', f'{view}:{alias}:{previous}', 'back'))
        if cursor is not None:
            page_parents[view, alias, cursor] = offset
            paging.append(button('Далее', f'{view}:{alias}:{cursor}'))
        if paging:
            rows.append(paging)
        rows.append([button('Обновить', f'{view}:{alias}:{offset}', 'run')])
        rows.append(account_back(alias))
        await show(message, title if items else empty, rows, icon=view)

    async def send_session_files(message: Message, alias: str) -> bool:
        sessions_dir = getattr(settings, 'sessions_dir', None)
        session_file = sessions_dir / f'{alias}.session' if sessions_dir else None
        if not session_file or not session_file.is_file():
            return False
        await message.answer_document(
            FSInputFile(session_file),
            caption=f'{tg_emoji("export")} Сессия профиля <code>{escape(alias)}</code>',
            parse_mode='HTML',
            protect_content=prefs.get('protect_content'),
        )
        json_file = session_file.with_suffix('.json')
        if json_file.is_file():
            await message.answer_document(
                FSInputFile(json_file),
                caption=f'{tg_emoji("import")} Метаданные профиля <code>{escape(alias)}</code>',
                parse_mode='HTML',
                protect_content=prefs.get('protect_content'),
            )
        return True

    async def send_all_sessions_zip(message: Message) -> str:
        sessions_dir = getattr(settings, 'sessions_dir', None)
        if not sessions_dir or not settings.accounts:
            return 'Нет файлов .session для выгрузки.'
        files: list[Path] = []
        session_count = 0
        for alias in settings.accounts:
            sf = sessions_dir / f'{alias}.session'
            if sf.is_file() and not sf.is_symlink():
                files.append(sf)
                session_count += 1
                jf = sf.with_suffix('.json')
                if jf.is_file() and not jf.is_symlink():
                    files.append(jf)
        if not session_count:
            return 'На диске не найдено файлов .session.'
        zip_path = sessions_dir / f'sessions-{datetime.now(UTC):%Y%m%d-%H%M%S}.zip'
        try:
            with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                for file_path in files:
                    archive.write(file_path, arcname=file_path.name)
            await message.answer_document(
                FSInputFile(zip_path),
                caption=f'{tg_emoji("export")} Архив всех сессий (<code>{session_count}</code> шт.)',
                parse_mode='HTML',
                protect_content=prefs.get('protect_content'),
            )
        finally:
            zip_path.unlink(missing_ok=True)
        return f'Архив отправлен ({session_count} сессий).'

    async def confirm_screen(message: Message, operation: Actions, alias: str, key: int, label: str) -> None:
        nonlocal phase
        phase = Phase.CONFIRMING
        token = pending.issue(actor_id(message), message.message_id, operation, alias, key)
        if operation == Actions.RESET_PREFS:
            text = (
                '<b>Сброс настроек</b>\n\n'
                'Вернуть все параметры бота к значениям по умолчанию («🟢 Включено»)?\n\n'
                '<i>Подтверждение действительно в течение 5 минут.</i>'
            )
            await show(message, text, [
                [button('Подтвердить', f'confirm:{token}'), button('Отмена', f'cancel:{token}', 'stop')],
                navigation('prefs'),
            ], icon='prefs_reset')
            return
        if operation == Actions.REMOVE_ADMIN:
            text = (
                '<b>Удаление администратора</b>\n\n'
                f'Отозвать доступ к боту у пользователя <code>{key}</code>?\n\n'
                '<i>Подтверждение действительно в течение 5 минут.</i>'
            )
            await show(message, text, [
                [button('Подтвердить', f'confirm:{token}'), button('Отмена', f'cancel:{token}', 'stop')],
                navigation('admins'),
            ], icon='forget')
            return
        if operation in (Actions.RECREATE_ALL, Actions.FORGET_ALL):
            count = len(settings.accounts)
            if operation == Actions.RECREATE_ALL:
                text = (
                    '<b>Пересоздать все сессии</b>\n\n'
                    f'Профилей: <code>{count}</code>. Для каждого аккаунта бот:\n'
                    '• получит код входа из чата 777000 старой сессии и войдёт заново;\n'
                    '• выйдет из <b>всех групп и каналов</b>;\n'
                    '• удалит <b>все личные переписки</b> у обеих сторон (кроме «Избранного»).\n\n'
                    '<b>Это необратимо.</b> Если нужен пароль 2FA, которого нет в .json, аккаунт будет пропущен.\n\n'
                    '<i>Подтверждение действительно в течение 5 минут.</i>'
                )
                icon = 'run'
            else:
                text = (
                    '<b>Убрать все профили из бота</b>\n\n'
                    f'Профилей: <code>{count}</code>. Они исчезнут из меню бота, '
                    'файлы .session и .json останутся на диске, аккаунты в Telegram не затрагиваются.\n\n'
                    '<i>Подтверждение действительно в течение 5 минут.</i>'
                )
                icon = 'forget'
            await show(message, text, [
                [button('Подтвердить', f'confirm:{token}'), button('Отмена', f'cancel:{token}', 'stop')],
                navigation(f'profiles:{profiles_page}'),
            ], icon=icon)
            return
        question = {
            Actions.RELOGIN: 'Заменить локальную сессию после повторного входа?',
            Actions.RESET_DEVICE: 'Завершить выбранный сеанс на устройстве?',
            Actions.DELETE_SAVED: 'Удалить выбранное сообщение из «Избранного»?',
            Actions.FORGET_PROFILE: 'Убрать профиль из меню? Локальный файл сессии останется на диске, его можно будет импортировать снова.',
        }[operation]
        text = (
            '<b>Подтверждение действия</b>\n\n'
            f'{question}\n\n'
            f'Профиль: <code>{escape(alias)}</code>\n'
            f'Объект: <code>{escape(label)}</code>\n\n'
            '<i>Подтверждение действительно в течение 5 минут.</i>'
        )
        await show(message, text, [
            [button('Подтвердить', f'confirm:{token}'), button('Отмена', f'cancel:{token}', 'stop')],
            navigation(origin or f'account:{alias}'),
        ], icon='login')

    async def confirm_action(message: Message, operation: Actions, alias: str, key: int, *, cancelled: bool) -> str | None:
        if operation == Actions.RESET_PREFS:
            if cancelled:
                await handle(message, 'prefs')
                return 'Сброс настроек отменён.'
            prefs.reset()
            await handle(message, 'prefs')
            return 'Настройки сброшены до значений по умолчанию.'
        if operation == Actions.REMOVE_ADMIN:
            if cancelled:
                await handle(message, 'admins')
                return 'Удаление отменено.'
            current_admins = tuple(uid for uid in getattr(root_settings, 'admin_ids', ()) if uid != key)
            root_store.admins(root_settings, current_admins)
            await on_remove_admin(key)
            await handle(message, 'admins')
            return f'Администратор {key} удалён.'
        if operation in (Actions.RECREATE_ALL, Actions.FORGET_ALL):
            if cancelled:
                await handle(message, f'profiles:{profiles_page}')
                return 'Действие отменено.'
            if current and not current.done:
                await show(message, '<b>Выполняется другая операция</b>\nДождитесь завершения текущей задачи или отмените её.', [
                    [button('Ход операции', 'run')], navigation(f'profiles:{profiles_page}'),
                ])
                return 'Дождитесь завершения текущей операции.'
            if not settings.accounts:
                await handle(message, f'profiles:{profiles_page}')
                return 'Список профилей пуст.'
            if operation == Actions.FORGET_ALL:
                async def forget_all(_run: Run, _progress: Progress) -> str:
                    count = len(settings.accounts)
                    store.profiles(settings, {})
                    return f'Из бота убрано профилей: {count}. Файлы .session и .json сохранены на диске.'
                await begin(message, 'Удаление всех профилей из бота', 'profiles:0', forget_all, stoppable=False)
            else:
                await begin(message, 'Пересоздание всех сессий', 'profiles:0', recreate_all, batch=True)
            return None
        if alias not in settings.accounts:
            await show(message, '<b>Профиль не найден</b>\nЭтот профиль уже убран из меню.', main_rows())
            return 'Профиль уже убран из меню.'
        if cancelled:
            reports.record('Подтверждение действия', Outcome.SKIPPED, 'Операция отменена владельцем.')
            await handle(message, origin or f'account:{alias}')
            return 'Действие отменено.'
        if current and not current.done:
            await show(message, '<b>Выполняется другая операция</b>\nДождитесь завершения текущей задачи или отмените её.', [
                [button('Ход операции', 'run')], account_back(alias),
            ])
            return 'Дождитесь завершения текущей операции.'
        if operation == Actions.RELOGIN:
            async def login(_run: Run, progress: Progress) -> str:
                preset = resolve_device_preset(device_preset)
                meta = preset.to_meta()
                if getattr(settings, 'api_id', None) and getattr(settings, 'api_hash', None):
                    meta['app_id'] = settings.api_id
                    meta['app_hash'] = settings.api_hash
                sig = inspect.signature(authorize).parameters
                notes: list[str] = []
                if 'phone' in sig and 'code_provider' in sig and hasattr(accounts, 'wait_login_code'):
                    await progress('Определяю номер и состояние текущей сессии…')
                    known_phone = await accounts.account_phone(alias)
                    last_id = await accounts.latest_code_id(alias)
                    async def fetch_code() -> str | None:
                        return await accounts.wait_login_code(alias, after_id=last_id)
                    updated = await authorize(
                        settings,
                        alias,
                        settings.accounts[alias],
                        progress,
                        prompter=bot_prompt,
                        meta=meta,
                        phone=known_phone or None,
                        code_provider=fetch_code,
                        notes=notes,
                    )
                else:
                    async with accounts.lock(alias):
                        if 'prompter' in sig and 'meta' in sig:
                            updated = await authorize(settings, alias, settings.accounts[alias], progress, prompter=bot_prompt, meta=meta)
                        elif 'prompter' in sig:
                            updated = await authorize(settings, alias, settings.accounts[alias], progress, prompter=bot_prompt)
                        else:
                            updated = await authorize(settings, alias, settings.accounts[alias], progress)
                if isinstance(updated, Account):
                    store.profiles(settings, {**settings.accounts, alias: updated})
                try:
                    await send_session_files(message, alias)
                except TelegramAPIError:
                    pass
                details = [part for part in (updated.name, f'@{updated.username}' if updated.username else '') if isinstance(updated, Account) and part]
                who = f' ({", ".join(details)})' if details else ''
                tail = ''.join(f'\n{note}' for note in notes)
                return f'Новая сессия проверена и сохранена{who}.\nУстройство: {preset.device} ({preset.sdk}){tail}'
            await begin(message, f'Повторный вход · {alias}', f'account:{alias}', login)
            return None
        label = {
            Actions.RESET_DEVICE: 'Завершение сеанса', Actions.DELETE_SAVED: 'Удаление сообщения',
            Actions.FORGET_PROFILE: 'Удаление профиля из меню',
        }[operation] + f' · {alias}'
        async def perform(_run: Run, _progress: Progress) -> str:
            async with asyncio.timeout(25):
                if operation == Actions.RESET_DEVICE:
                    await accounts.reset_device(alias, key)
                    result = 'Сеанс завершён.'
                elif operation == Actions.DELETE_SAVED:
                    await accounts.delete_saved(alias, key)
                    result = 'Сообщение удалено из «Избранного».'
                else:
                    store.profiles(settings, {name: profile for name, profile in settings.accounts.items() if name != alias})
                    result = 'Профиль убран из меню. Файл сессии сохранён локально.'
            return result
        destination = (f'profiles:{profiles_page}' if operation == Actions.FORGET_PROFILE else origin)
        await begin(message, label, destination or f'account:{alias}', perform, stoppable=False)
        return None

    async def handle(message: Message, data: str) -> str | None:
        nonlocal profiles_page, origin, device_origin, phase, read_task, device_preset
        if retry_task and not retry_task.done():
            retry_task.cancel()
        if read_task and not read_task.done():
            read_task.cancel()
            await asyncio.gather(read_task, return_exceptions=True)
        action, _, argument = data.partition(':')
        if action not in {'pick', 'confirm', 'cancel'}:
            phase = Phase.READY
        if action == 'account':
            page_parents.clear()
        if action in {'home', 'settings', 'prefs', 'admins', 'device_menu', 'profiles', 'reports', 'account', 'devices', 'saved'}:
            previous_route = database.get('route', 'home')
            if action == 'device_menu' and previous_route != 'device_menu':
                device_origin = previous_route
            database.set('route', data)
        alias, _, page_text = argument.partition(':')
        message_id = message.message_id
        if current and current.monitor and current.monitor.message_id == message_id and action not in {'stop', 'run'}:
            current.monitor = None
        if action not in {'pick', 'confirm', 'cancel'}:
            pending.clear_message(actor_id(message), message_id)

        if action == 'home':
            await show(message, main_text(), main_rows(), icon='home')
        elif action == 'prefs':
            await show(message, prefs.describe_all(), prefs_rows(), icon='prefs')
        elif action == 'admins' and is_primary:
            await show(message, admins_text(), admins_rows(), icon='profiles')
        elif action == 'add_admin' and is_primary:
            async def operation(_run: Run, progress: Progress) -> str:
                await progress('Ожидаю @username или Telegram ID нового администратора в чате.')
                values = await bot_prompt(
                    'Новый администратор',
                    'Отправьте @username (например, @username) или числовой Telegram ID пользователя.',
                    [('admin_id', '@username или Telegram ID', 'text')],
                )
                uid, label = await resolve_admin_input(values['admin_id'], message.bot)
                if is_admin(uid):
                    raise OperationError('Этот пользователь уже является администратором.')
                root_store.admins(root_settings, (*getattr(root_settings, 'admin_ids', ()), uid))
                if label:
                    labels = json.loads(database.get('admin_labels', '{}') or '{}')
                    labels[str(uid)] = label
                    database.set('admin_labels', json.dumps(labels, ensure_ascii=False))
                return f'Администратор {label or uid} (ID {uid}) добавлен.'
            await begin(message, 'Добавление администратора', 'admins', operation)
        elif action == 'del_admin' and is_primary and argument.isdecimal():
            uid = int(argument)
            if uid not in getattr(root_settings, 'admin_ids', ()):
                return 'Администратор не найден.'
            if prefs.get('confirm_actions'):
                await confirm_screen(message, Actions.REMOVE_ADMIN, '', uid, f'ID {uid}')
            else:
                return await confirm_action(message, Actions.REMOVE_ADMIN, '', uid, cancelled=False)
        elif action == 'device_menu':
            await show(message, device_menu_text(), device_rows(), icon='devices')
        elif action == 'set_device' and (argument == 'random' or argument in PRESETS_BY_KEY):
            device_preset = argument
            database.set('device_preset', device_preset)
            await update_markup(message, device_rows())
            return f'Устройство входа: {preset_display_name(device_preset)}'
        elif action == 'toggle' and argument in SPECS_BY_KEY:
            prefs.toggle(argument)
            await update_markup(message, prefs_rows())
            return prefs.status_toast(argument)
        elif action == 'prefs_reset':
            if prefs.is_default():
                return 'Все настройки уже установлены по умолчанию.'
            await confirm_screen(message, Actions.RESET_PREFS, '', 0, 'Параметры бота')
        elif action == 'profiles' and argument.isdecimal():
            total_pages = max(1, (len(settings.accounts) + PAGE_SIZE - 1) // PAGE_SIZE)
            profiles_page = min(int(argument), total_pages - 1)
            database.set('profiles_page', str(profiles_page))
            if settings.accounts:
                title = (
                    '<b>Ваши аккаунты</b>\n'
                    f'Всего профилей: <code>{len(settings.accounts)}</code> · '
                    f'Страница <code>{profiles_page + 1}</code> из <code>{total_pages}</code>\n\n'
                    '• <b>Добавить аккаунт</b> — вход по номеру, коду и паролю 2FA\n'
                    '• <b>Импортировать .session</b> — загрузка .session и .json без ввода номера'
                )
            else:
                title = (
                    '<b>Ваши аккаунты</b>\n'
                    '<i>Список профилей пока пуст.</i>\n\n'
                    '• <b>Добавить аккаунт</b> — вход по номеру, коду и паролю 2FA\n'
                    '• <b>Импортировать .session</b> — загрузка .session и .json без ввода номера'
                )
            await show(message, title, profile_rows(int(argument)), icon='profiles')
        elif action == 'settings':
            api_id_display = escape(str(getattr(settings, 'api_id', 'не задан')))
            raw_hash = str(getattr(settings, 'api_hash', '') or '')
            hash_display = f'{raw_hash[:4]}••••{raw_hash[-4:]}' if len(raw_hash) >= 8 else 'не задан'
            sessions_dir = getattr(settings, 'sessions_dir', None)
            session_files = len(list(sessions_dir.glob('*.session'))) if sessions_dir and sessions_dir.exists() else 0
            text = (
                '<b>Подключение к Telegram</b>\n\n'
                f'API ID: <code>{api_id_display}</code>\n'
                f'API HASH: <code>{escape(hash_display)}</code>\n'
                f'Файлов .session на диске: <code>{session_files}</code>\n'
                f'Профилей в меню: <code>{len(settings.accounts)}</code>\n\n'
                '<i>Параметры my.telegram.org используются по умолчанию. Если у профиля есть собственный .json, применяются его API и модель устройства.</i>'
            )
            await show(message, text, connect_rows(), icon='settings')
        elif action == 'reports' and argument.isdecimal():
            page = min(int(argument), max(0, (len(reports.entries) - 1) // 5))
            start = page * 5
            records = list(reports.entries)[start:start + 5]
            text = f'<b>Статистика и отчёты</b>\n\n{summary(reports.totals)}'
            if not records:
                text += '\n\n<i>Журнал операций пока пуст.</i>'
            outcome_icons = {
                Outcome.SUCCESS: tg_emoji('confirm'),
                Outcome.SKIPPED: tg_emoji('next'),
                Outcome.ERROR: tg_emoji('warn'),
            }
            for record in records:
                badge = outcome_icons.get(record.outcome, '•')
                text += (
                    f'\n\n{badge} <b>{escape(record.action)}</b>\n'
                    f'<i>{record.time:%d.%m.%Y %H:%M} UTC · {record.outcome.value}</i>\n'
                    f'{escape(record.detail)}'
                )
            pages = []
            if start:
                pages.append(button('Назад', f'reports:{page - 1}', 'back'))
            if start + 5 < len(reports.entries):
                pages.append(button('Далее', f'reports:{page + 1}'))
            await show(message, text, ([pages] if pages else []) + [[button('Обновить', f'reports:{page}', 'run')], home], icon='reports')
        elif action == 'run':
            if current is None:
                await show(
                    message,
                    '<b>Ход операции</b>\n\n<i>Сейчас нет активных или недавних операций.</i>',
                    main_rows(),
                    icon='run',
                )
            else:
                current.monitor = message
                await paint_run(current, force=True)
        elif action == 'stop':
            if current and not current.done and current.token == argument and current.stoppable:
                if not current.cancelled:
                    current.cancelled = True
                    if pending_input and not pending_input[1].done():
                        pending_input[1].cancel()
                    if not current.batch and current.running and current.task:
                        current.task.cancel()
                current.step = 'Отменяю операцию…'
                current.monitor = message
                await paint_run(current, force=True)
                return 'Операция останавливается…'
            await show(message, '<b>Операция завершена</b>\nЭта задача уже закончена.', main_rows())
        elif action == 'export_all':
            return await send_all_sessions_zip(message)
        elif action == 'check_all':
            if settings.accounts:
                await begin(message, 'Проверка аккаунтов', 'profiles:0', check_batch, batch=True)
            else:
                await show(message, '<b>Нет профилей</b>\nСначала добавьте хотя бы один аккаунт.', profile_rows(0))
        elif action in {'add', 'import', 'api', 'connection'}:
            if action in {'add', 'import'}:
                async def operation(_run: Run, progress: Progress) -> str:
                    before_aliases = set(settings.accounts)
                    sig = inspect.signature(new_profile).parameters
                    if 'device_meta' in sig and action == 'add':
                        preset = resolve_device_preset(device_preset)
                        meta = preset.to_meta()
                        if getattr(settings, 'api_id', None) and getattr(settings, 'api_hash', None):
                            meta['app_id'] = settings.api_id
                            meta['app_hash'] = settings.api_hash
                        result = await new_profile(settings, store, progress, importing=False, prompter=bot_prompt, device_meta=meta)
                    else:
                        result = await new_profile(settings, store, progress, importing=action == 'import', prompter=bot_prompt)
                    if action == 'add':
                        for new_alias in set(settings.accounts) - before_aliases:
                            try:
                                await send_session_files(message, new_alias)
                            except TelegramAPIError:
                                pass
                    return result
                await begin(message, 'Добавление аккаунта' if action == 'add' else 'Импорт сессии', f'profiles:{profiles_page}', operation)
            elif action == 'api':
                async def operation(_run: Run, progress: Progress) -> str:
                    return await change_connection(settings, store, progress, prompter=bot_prompt)
                await begin(message, 'Настройка подключения', 'settings', operation)
            else:
                async def operation(_run: Run, _progress: Progress) -> str:
                    return await verify_connection(settings)
                await begin(message, 'Проверка соединения', 'settings', operation)
        elif action == 'archive':
            async def operation(run: Run, progress: Progress) -> str:
                await progress('Ожидаю ZIP-архив в чате с ботом.')
                values = await bot_prompt(
                    'Загрузка архива',
                    f'Отправьте ZIP-архив с парами .session и .json (до {MAX_ACCOUNTS} аккаунтов, '
                    'до 20 МБ: предел Telegram для ботов). Повторные аккаунты пропускаются.',
                    [('archive', 'ZIP-архив', 'archive')],
                )

                def set_total(count: int) -> None:
                    run.total = max(1, count)

                result = await import_archive(
                    settings, store, Path(values['archive']), progress, run.counts,
                    lambda label, outcome, detail: reports.record(label, outcome, detail),
                    lambda: run.cancelled, set_total,
                )
                reports.record('Загрузка архива', Outcome.SUCCESS, result)
                return result
            await begin(message, 'Загрузка архива', f'profiles:{profiles_page}', operation, batch=True)
        elif action in {'recreate_all', 'forget_all'}:
            if not settings.accounts:
                await show(message, '<b>Нет профилей</b>\nСначала добавьте хотя бы один аккаунт.', profile_rows(0))
            else:
                await confirm_screen(
                    message, Actions.RECREATE_ALL if action == 'recreate_all' else Actions.FORGET_ALL, '', 0, '',
                )
        elif action == 'pick':
            selected = pending.select(argument, actor_id(message), message_id)
            if phase == Phase.CHOOSING and selected and selected.alias in settings.accounts:
                pending.clear_message(actor_id(message), message_id)
                if prefs.get('confirm_actions'):
                    await confirm_screen(message, selected.action, selected.alias, selected.key, selected.label)
                else:
                    phase = Phase.READY
                    return await confirm_action(message, selected.action, selected.alias, selected.key, cancelled=False)
            else:
                await show(message, '<b>Кнопка устарела</b>\nОткройте список заново, чтобы получить актуальные кнопки.', main_rows())
        elif action in {'confirm', 'cancel'}:
            confirmed = pending.take(argument, actor_id(message), message_id)
            if confirmed and phase == Phase.CONFIRMING:
                phase = Phase.READY
                return await confirm_action(message, *confirmed, cancelled=action == 'cancel')
            await show(message, '<b>Подтверждение устарело</b>\nСрок действия (5 минут) истёк. Выберите действие заново.', main_rows())
        elif alias in settings.accounts:
            if action == 'account':
                profile = settings.accounts[alias]
                sessions_dir = getattr(settings, 'sessions_dir', None)
                session_file = sessions_dir / f'{alias}.session' if sessions_dir else None
                meta = load_session_meta(session_file) if session_file else {}
                name_val = profile.name or ' '.join(
                    p for p in (meta.get('first_name', ''), meta.get('last_name', '')) if p
                ).strip()
                user_val = profile.username or str(meta.get('username', '') or '').lstrip('@')
                lines = [f'<b>Профиль · {escape(alias)}</b>']
                if name_val:
                    lines.append(f'Имя: <code>{escape(name_val)}</code>')
                if user_val:
                    lines.append(f'Username: <code>@{escape(user_val)}</code>')
                lines.append(f'Telegram ID: <code>{profile.user_id}</code>')
                if meta.get('phone'):
                    lines.append(f'Телефон: <code>{escape(str(meta["phone"]))}</code>')
                if meta.get('device'):
                    dev_info = ' · '.join(
                        str(x) for x in (meta.get('device'), meta.get('sdk'), meta.get('app_version')) if x
                    )
                    lines.append(f'Устройство: <code>{escape(dev_info)}</code>')
                elif session_file and session_file.exists():
                    lines.append('Устройство: <code>из файла .session (без .json)</code>')
                if meta.get('lang_code') or meta.get('lang_pack'):
                    lang_info = ' / '.join(
                        str(x) for x in (meta.get('lang_code'), meta.get('lang_pack')) if x
                    )
                    lines.append(f'Язык / клиент: <code>{escape(lang_info)}</code>')
                if 'twoFA' in meta or 'is_premium' in meta:
                    twofa = 'да' if meta.get('twoFA') else 'нет'
                    prem = 'да' if meta.get('is_premium') else 'нет'
                    lines.append(f'2FA: <code>{twofa}</code> · Premium: <code>{prem}</code>')
                if session_file and session_file.exists():
                    size_kb = max(1, session_file.stat().st_size // 1024)
                    lines.append(f'Файл сессии: <code>{escape(session_file.name)} ({size_kb} КБ)</code>')
                await show(message, '\n'.join(lines), account_rows(alias), icon='profiles')
            elif action == 'export':
                if not await send_session_files(message, alias):
                    return 'Файл сессии не найден на диске.'
                return 'Файлы сессии отправлены.'
            elif action == 'code':
                async def operation(_run: Run, _progress: Progress) -> str:
                    code, stamp = await accounts.login_code(alias)
                    when = f' ({stamp})' if stamp else ''
                    return f'Последний код входа: {code}{when}'
                await begin(message, f'Код входа · {alias}', f'account:{alias}', operation)
            elif action == 'forget':
                origin = f'account:{alias}'
                if prefs.get('confirm_actions'):
                    await confirm_screen(message, Actions.FORGET_PROFILE, alias, 0, 'Удаление из меню')
                else:
                    return await confirm_action(message, Actions.FORGET_PROFILE, alias, 0, cancelled=False)
            elif action == 'status':
                async def operation(_run: Run, _progress: Progress) -> str:
                    await accounts.verify_status(alias)
                    return 'Сессия авторизована.'
                await begin(message, f'Проверка сессии · {alias}', f'account:{alias}', operation)
            elif action == 'login':
                origin = f'account:{alias}'
                if prefs.get('confirm_actions'):
                    await confirm_screen(message, Actions.RELOGIN, alias, 0, 'Повторный вход')
                else:
                    return await confirm_action(message, Actions.RELOGIN, alias, 0, cancelled=False)
            elif action in {'devices', 'saved'} and re.fullmatch(r'[0-9]{1,10}', page_text):
                if current and not current.done:
                    await show(message, '<b>Выполняется другая операция</b>\nДождитесь окончания текущей операции или отмените её.', [
                        [button('Ход операции', 'run')], account_back(alias),
                    ])
                    return None
                origin = data
                phase = Phase.CHOOSING
                async def load_items() -> None:
                    try:
                        async with asyncio.timeout(25):
                            await show_items(message, action, alias, int(page_text))
                    except Exception as error:
                        _, detail = report_error(f'Список · {alias}', error)
                        await show(
                            message,
                            f'<b>Не удалось загрузить список</b>\n\n{escape(detail)}',
                            [[button('Обновить', data, 'run')], account_back(alias)],
                        )
                read_task = asyncio.create_task(load_items())
            else:
                await show(message, '<b>Действие недоступно</b>\nВыберите команду из меню профиля.', account_rows(alias))
        else:
            await show(message, '<b>Кнопка устарела</b>\nОткройте главное меню и повторите попытку.', main_rows())
        return None

    async def restore_session(bot: Bot) -> None:
        if appearance.message_id:
            target = Message(message_id=appearance.message_id, date=datetime.now(UTC),
                             chat=Chat(id=settings.owner_id, type='private')).as_(bot)
            async with menu_lock:
                try:
                    await handle(target, 'reports:0' if interrupted else database.get('route', 'home'))
                except TelegramAPIError as error:
                    log.info('Не удалось восстановить меню (%s)', type(error).__name__)

    async def on_start(message: Message) -> None:
        async with menu_lock:
            database.set('route', 'home')
            await show(message, main_text(), main_rows(), new=True, icon='home')

    async def on_input(message: Message) -> None:
        if pending_input is None:
            return
        kind, fut = pending_input
        if fut.done():
            return
        if kind == 'archive':
            document = message.document
            if document is None:
                return
            if not (document.file_name or '').lower().endswith('.zip'):
                fut.set_exception(OperationError('Нужен файл .zip. Начните загрузку заново.'))
            elif (document.file_size or 0) > 20 * 1024 * 1024:
                fut.set_exception(OperationError(
                    'Telegram не позволяет ботам скачивать файлы больше 20 МБ. Разделите архив на несколько частей.'
                ))
            else:
                temp_path = settings.sessions_dir / f'.upload-{token_urlsafe(6)}.zip'
                try:
                    await message.bot.download(document, destination=temp_path)
                except Exception as error:
                    temp_path.unlink(missing_ok=True)
                    fut.set_exception(OperationError(f'Не удалось скачать файл из Telegram: {type(error).__name__}'))
                else:
                    temp_uploads.append(temp_path)
                    fut.set_result(str(temp_path))
            try:
                await message.delete()
            except TelegramAPIError:
                pass
            return
        if kind == 'file' and message.document:
            filename = (message.document.file_name or '').lower()
            if filename.endswith('.json'):
                json_path = settings.sessions_dir / f'.upload-{token_urlsafe(6)}.json'
                try:
                    await message.bot.download(message.document, destination=json_path)
                except Exception:
                    json_path.unlink(missing_ok=True)
                else:
                    temp_uploads.append(json_path)
                    pending_json.append(json_path)
                    if current and not current.done:
                        current.step = 'Файл .json получен. Теперь отправьте файл .session.'
                        async with menu_lock:
                            await paint_run(current, force=True)
                try:
                    await message.delete()
                except TelegramAPIError:
                    pass
                return
            temp_path = settings.sessions_dir / f'.upload-{token_urlsafe(6)}.session'
            try:
                await message.bot.download(message.document, destination=temp_path)
            except Exception as error:
                temp_path.unlink(missing_ok=True)
                if not fut.done():
                    fut.set_exception(OperationError(f'Не удалось скачать файл из Telegram: {type(error).__name__}'))
                return
            temp_uploads.append(temp_path)
            if not fut.done():
                fut.set_result(str(temp_path))
        elif message.text:
            if not fut.done():
                fut.set_result(message.text)
        else:
            return
        try:
            await message.delete()
        except TelegramAPIError:
            pass

    async def on_callback(query: CallbackQuery) -> None:
        nonlocal last_press
        message = query.message
        token = query.data or ''
        action = appearance.actions.get(token) if message.message_id == appearance.message_id else None
        if not action:
            await query.answer('Кнопка устарела. Откройте меню через /start.')
            return
        if action == 'current':
            await query.answer('Это текущий сеанс программы.', show_alert=True)
            return
        now = monotonic()
        if now < blocked_until and not action.startswith('stop:'):
            await query.answer('Telegram ограничил обновления. Подождите немного.')
            return
        if (last_press[0] == token and now - last_press[1] < 0.6) or menu_lock.locked():
            await query.answer('Действие уже обрабатывается.')
            return
        last_press = (token, now)
        deferred_answer = (
            action.startswith(('toggle:', 'set_device:', 'export:', 'del_admin:', 'confirm:', 'cancel:'))
            or action in {'prefs_reset', 'export_all'}
        )
        if not deferred_answer:
            try:
                await query.answer()
            except TelegramAPIError:
                pass
        toast: str | None = None
        async with menu_lock:
            try:
                if appearance.actions.get(token) == action and message.message_id == appearance.message_id:
                    toast = await handle(message, action)
            except Exception as error:
                _, detail = report_error('Меню', error)
                try:
                    await show(message, f'<b>Произошла ошибка</b>\n\n{escape(detail)}', main_rows())
                except TelegramAPIError:
                    pass
        if deferred_answer:
            try:
                await query.answer(toast)
            except TelegramAPIError:
                pass

    return SimpleNamespace(
        restore=restore_session,
        on_start=on_start,
        on_input=on_input,
        on_callback=on_callback,
        shutdown=shutdown,
    )


def bot_router(settings: Settings, accounts: Accounts, store: SettingsStore) -> Router:
    router = Router()
    sessions_map: dict[int, SimpleNamespace] = {}

    async def remove_admin_session(uid: int) -> None:
        sess = sessions_map.pop(uid, None)
        if sess is not None:
            await sess.shutdown()

    def build_admin_session(uid: int) -> SimpleNamespace:
        if uid == settings.owner_id:
            return _create_admin_session(
                settings,
                accounts,
                store,
                is_primary=True,
                root_settings=settings,
                root_store=store,
                on_remove_admin=remove_admin_session,
            )
        base_dir = getattr(settings, 'sessions_dir', None)
        admin_dir = base_dir / 'admins' / str(uid) if base_dir else None
        if admin_dir is not None:
            admin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        admin_store = SettingsStore(admin_dir, {}) if admin_dir else store
        admin_settings = admin_store.load() if admin_dir else None
        if admin_settings is None:
            admin_settings = Settings(
                owner_id=uid,
                api_id=getattr(settings, 'api_id', 1),
                api_hash=getattr(settings, 'api_hash', '0' * 32),
                accounts={},
                sessions_dir=admin_dir,
                bot_token=getattr(settings, 'bot_token', '0:FAKE'),
            )
            if admin_dir:
                admin_store.save(admin_settings)
        admin_accounts = Accounts(admin_settings)
        return _create_admin_session(
            admin_settings,
            admin_accounts,
            admin_store,
            is_primary=False,
            root_settings=settings,
            root_store=store,
            on_remove_admin=remove_admin_session,
        )

    def get_session(uid: int) -> SimpleNamespace:
        if uid not in sessions_map:
            sessions_map[uid] = build_admin_session(uid)
        return sessions_map[uid]

    def is_admin(user_id: int | None) -> bool:
        return user_id is not None and (user_id == settings.owner_id or user_id in getattr(settings, 'admin_ids', ()))

    sessions_map[settings.owner_id] = build_admin_session(settings.owner_id)

    @router.startup()
    async def restore(bot: Bot) -> None:
        await get_session(settings.owner_id).restore(bot)
        for uid in getattr(settings, 'admin_ids', ()):
            await get_session(uid).restore(bot)

    @router.shutdown()
    async def stop_background_job() -> None:
        for sess in list(sessions_map.values()):
            await sess.shutdown()

    @router.message(CommandStart(), F.chat.type == 'private', F.from_user.func(lambda u: is_admin(u.id)))
    async def start(message: Message) -> None:
        if message.chat.id != message.from_user.id:
            return
        await get_session(message.from_user.id).on_start(message)

    @router.message(F.chat.type == 'private', F.from_user.func(lambda u: is_admin(u.id)))
    async def owner_input(message: Message) -> None:
        if message.chat.id != message.from_user.id:
            return
        await get_session(message.from_user.id).on_input(message)

    @router.callback_query()
    async def callback(query: CallbackQuery) -> None:
        if not owner_message(query, settings):
            await query.answer('Доступ закрыт.', show_alert=True)
            return
        await get_session(query.from_user.id).on_callback(query)

    @router.error()
    async def on_error(event: ErrorEvent) -> bool:
        log.info('Ошибка обработки обновления (%s)', type(event.exception).__name__)
        return True

    return router


