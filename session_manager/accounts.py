import asyncio
import json
import logging
import os
import re
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path

from telethon import TelegramClient, errors, functions, types
from telethon.sessions import SQLiteSession

from .config import Account, ConfigError, Settings

log = logging.getLogger(__name__)
PAGE_SIZE = 8


class OperationError(Exception):
    """An error whose message can be shown without exposing private data."""


class DuplicateAccount(OperationError):
    """The Telegram account is already present in the profile list."""


def error_message(error: Exception) -> str:
    if isinstance(error, (OperationError, ConfigError)):
        return str(error)
    if isinstance(error, errors.FreshResetAuthorisationForbiddenError):
        return 'Операция пропущена. Telegram запрещает завершать другие сеансы в первые 24 часа после входа.'
    if isinstance(error, (errors.FloodWaitError, errors.FloodPremiumWaitError)):
        return f'Telegram ограничил запросы. Повторите вручную через {error.seconds} с.'
    if isinstance(error, (errors.PhoneCodeInvalidError, errors.PhoneCodeExpiredError)):
        return 'Код входа неверен или истёк.'
    if isinstance(error, errors.PasswordHashInvalidError):
        return 'Неверный пароль двухэтапной аутентификации.'
    if isinstance(error, errors.PhoneNumberInvalidError):
        return 'Telegram отклонил номер телефона.'
    if isinstance(error, errors.ApiIdInvalidError):
        return 'Telegram отклонил API ID или API HASH.'
    if isinstance(error, (errors.AuthKeyNotFound, errors.AuthKeyError, errors.UnauthorizedError)):
        return 'Сессия не авторизована или Telegram отозвал ключ. Проверьте вход локально.'
    if isinstance(error, sqlite3.DatabaseError):
        return 'Файл сессии повреждён, несовместим или занят другой программой.'
    if isinstance(error, (TimeoutError, ConnectionError)):
        return 'Связь с Telegram прервалась. Проверьте результат перед повтором.'
    if isinstance(error, OSError):
        return 'Ошибка доступа к локальному хранилищу или сети.'
    return 'Операция завершилась ошибкой. Обновите список, чтобы проверить результат.'


def is_skipped(error: Exception) -> bool:
    return isinstance(error, (
        errors.FreshResetAuthorisationForbiddenError, errors.FloodWaitError, errors.FloodPremiumWaitError,
    ))


def check_file(path: Path, *, required: bool = True) -> None:
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.resolve() != path)):
        raise OperationError('Для профиля нужен обычный локальный файл .session.')
    if not path.exists():
        if required:
            raise OperationError('Файл сессии отсутствует.')
        return
    if os.name == 'posix' and path.stat().st_mode & 0o077:
        raise OperationError('Ограничьте права на файл сессии командой chmod 600.')


def load_session_meta(path: Path) -> dict:
    json_path = path.with_suffix('.json')
    if not json_path.is_file() or json_path.is_symlink():
        return {}
    try:
        data = json.loads(json_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def make_client(session, settings: Settings, *, request_retries: int = 0, meta: dict | None = None) -> TelegramClient:
    info = meta or {}
    api_id = info.get('app_id') or info.get('api_id') or settings.api_id
    api_hash = info.get('app_hash') or info.get('api_hash') or settings.api_hash
    kwargs: dict = {}
    for src, dst in (
        ('device', 'device_model'),
        ('sdk', 'system_version'),
        ('app_version', 'app_version'),
        ('lang_code', 'lang_code'),
        ('system_lang_code', 'system_lang_code'),
    ):
        value = info.get(src)
        if isinstance(value, str) and value.strip():
            kwargs[dst] = value.strip()
    client = TelegramClient(
        session,
        int(api_id),
        str(api_hash),
        receive_updates=False,
        flood_sleep_threshold=0,
        request_retries=request_retries,
        raise_last_call_error=True,
        connection_retries=0,
        auto_reconnect=False,
        **kwargs,
    )
    client.session.save_entities = False
    return client


def open_existing_session(path: Path) -> SQLiteSession:
    check_file(path)
    if path.stat().st_size == 0:
        raise OperationError('Файл сессии пуст.')
    # Avoid Telethon initializing a new schema in an invalid existing file.
    with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True, timeout=1)) as database:
        row = database.execute("SELECT length(auth_key) FROM sessions WHERE typeof(auth_key) = 'blob' LIMIT 1").fetchone()
        if row is None or row[0] != 256:
            raise OperationError('В файле сессии отсутствует действительный ключ авторизации.')
    return SQLiteSession(str(path))


@dataclass(frozen=True)
class Item:
    key: int
    label: str
    current: bool = False


class Accounts:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.locks = {alias: asyncio.Lock() for alias in settings.accounts}

    @staticmethod
    async def verify_identity(client: TelegramClient, account: Account) -> None:
        user = await client.get_me()
        if user is None:
            raise OperationError('Сессия не авторизована.')
        if user.bot or user.id != account.user_id:
            raise OperationError('Telegram ID в файле не совпадает с ID указанного аккаунта.')

    @asynccontextmanager
    async def authorized(self, alias: str):
        path = self.settings.path(alias)
        async with self.lock(alias):
            session = open_existing_session(path)
            try:
                client = make_client(session, self.settings, meta=load_session_meta(path))
                try:
                    await client.connect()
                    await self.verify_identity(client, self.settings.accounts[alias])
                    yield client
                finally:
                    await client.disconnect()
            finally:
                session.close()

    def lock(self, alias: str) -> asyncio.Lock:
        return self.locks.setdefault(alias, asyncio.Lock())

    async def status(self, alias: str) -> str:
        try:
            await self.verify_status(alias)
        except Exception as error:
            log.info('Проверка сессии завершилась ошибкой (%s)', type(error).__name__)
            return error_message(error)
        return 'Авторизован.'

    async def verify_status(self, alias: str) -> None:
        async with asyncio.timeout(25), self.authorized(alias):
            pass

    async def check_all(self):
        for alias in self.settings.accounts:
            yield alias, await self.status(alias)

    async def devices(self, alias: str) -> list[Item]:
        async with self.authorized(alias) as client:
            result = await client(functions.account.GetAuthorizationsRequest())
            devices = []
            for device in result.authorizations:
                raw_name = ' '.join(f'{device.app_name} · {device.device_model}'.split())
                name = ''.join(char for char in raw_name if char.isprintable())[:56]
                date = device.date_active.strftime('%Y-%m-%d %H:%M UTC')
                devices.append(Item(device.hash, f'{name} · {date}', device.current))
            return devices

    async def reset_device(self, alias: str, key: int) -> None:
        async with self.authorized(alias) as client:
            result = await client(functions.account.GetAuthorizationsRequest())
            if not any(device.hash == key and not device.current for device in result.authorizations):
                raise OperationError('Выбранный сеанс уже завершён либо является текущим.')
            if not await client(functions.account.ResetAuthorizationRequest(hash=key)):
                raise OperationError('Telegram не подтвердил завершение сеанса.')

    async def saved(self, alias: str, before: int) -> tuple[list[Item], int | None]:
        async with self.authorized(alias) as client:
            messages = await client.get_messages('me', limit=PAGE_SIZE + 1, offset_id=before)
            items = [
                Item(message.id, f'№ {message.id} · {message.date:%Y-%m-%d %H:%M:%S UTC}')
                for message in messages[:PAGE_SIZE]
                if isinstance(message, types.Message)
            ]
            next_cursor = messages[PAGE_SIZE - 1].id if len(messages) > PAGE_SIZE else None
            return items, next_cursor

    async def delete_saved(self, alias: str, message_id: int) -> None:
        async with self.authorized(alias) as client:
            message = await client.get_messages('me', ids=message_id)
            account = self.settings.accounts[alias]
            if (
                not isinstance(message, types.Message)
                or message.id != message_id
                or getattr(message.peer_id, 'user_id', None) != account.user_id
            ):
                raise OperationError('Сообщение больше не найдено в «Избранном».')
            await client(functions.messages.DeleteMessagesRequest(id=[message_id], revoke=True))

    async def wipe_chats(
        self,
        alias: str,
        progress: Callable[[str], Awaitable[None]],
        should_stop: Callable[[], bool] = lambda: False,
    ) -> str:
        """Leave every group/channel and delete every private chat (both sides).

        Saved Messages and the Telegram service chat (777000) are kept.
        """
        left = deleted = failed = 0
        first_error = ''
        aborted = ''
        async with self.authorized(alias) as client:
            dialogs = [dialog async for dialog in client.iter_dialogs()]
            total = len(dialogs)
            for index, dialog in enumerate(dialogs, 1):
                if should_stop():
                    aborted = 'Очистка остановлена владельцем.'
                    break
                entity = dialog.entity
                if getattr(entity, 'is_self', False) or getattr(entity, 'id', None) == 777000:
                    continue
                if index == 1 or index % 10 == 0:
                    await progress(f'Очистка чатов: {index} из {total}')
                for attempt in (1, 2):
                    try:
                        async with asyncio.timeout(60):
                            if dialog.is_user:
                                peer = await client.get_input_entity(entity)
                                while True:
                                    result = await client(functions.messages.DeleteHistoryRequest(
                                        peer=peer, max_id=0, revoke=True))
                                    if not getattr(result, 'offset', 0):
                                        break
                                deleted += 1
                            else:
                                await client.delete_dialog(entity)
                                left += 1
                        break
                    except (errors.FloodWaitError, errors.FloodPremiumWaitError) as error:
                        if attempt == 1 and error.seconds <= 120:
                            await progress(f'Telegram просит подождать {error.seconds} с…')
                            await asyncio.sleep(error.seconds + 1)
                            continue
                        aborted = f'Очистка прервана: Telegram ограничил запросы на {error.seconds} с.'
                        break
                    except Exception as error:
                        failed += 1
                        first_error = first_error or type(error).__name__
                        break
                if aborted:
                    break
        parts = [f'вышел из групп и каналов: {left}', f'удалено личных переписок: {deleted}']
        if failed:
            parts.append(f'не удалось: {failed} ({first_error})')
        if aborted:
            parts.append(aborted)
        return '; '.join(parts) + '.'

    async def login_code(self, alias: str) -> tuple[str, str]:
        async with asyncio.timeout(25), self.authorized(alias) as client:
            messages = await client.get_messages(777000, limit=5)
            for message in messages:
                text = getattr(message, 'message', None) or ''
                match = re.search(r'(?<!\d)(\d{5,6})(?!\d)', text)
                if match:
                    stamp = f'{message.date:%d.%m.%Y %H:%M:%S UTC}' if getattr(message, 'date', None) else ''
                    return match.group(1), stamp
        raise OperationError('В чате с Telegram (777000) не найдено недавних кодов входа.')

    async def account_phone(self, alias: str) -> str:
        try:
            meta = load_session_meta(self.settings.path(alias))
            raw = str(meta.get('phone') or '').strip()
            if raw:
                return raw if raw.startswith('+') else f'+{raw}'
        except Exception:
            pass
        try:
            async with asyncio.timeout(15), self.authorized(alias) as client:
                user = await client.get_me()
                raw = str(getattr(user, 'phone', None) or '').strip()
                if raw:
                    return raw if raw.startswith('+') else f'+{raw}'
        except Exception:
            pass
        return ''

    async def latest_code_id(self, alias: str) -> int:
        try:
            async with asyncio.timeout(15), self.authorized(alias) as client:
                messages = await client.get_messages(777000, limit=1)
                if messages:
                    return int(getattr(messages[0], 'id', 0) or 0)
        except Exception:
            pass
        return 0

    async def wait_login_code(self, alias: str, *, after_id: int = 0, timeout: float = 18.0) -> str | None:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                async with asyncio.timeout(10), self.authorized(alias) as client:
                    messages = await client.get_messages(777000, limit=5)
                    for message in messages:
                        if getattr(message, 'id', 0) <= after_id:
                            continue
                        match = re.search(r'(?<!\d)(\d{5,6})(?!\d)', getattr(message, 'message', None) or '')
                        if match:
                            return match.group(1)
            except Exception:
                return None
            await asyncio.sleep(2.0)
        return None
