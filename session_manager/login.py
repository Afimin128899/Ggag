import asyncio
import json
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from telethon import errors, functions
from telethon.sessions import MemorySession, SQLiteSession

from .accounts import (
    Accounts, DuplicateAccount, OperationError, check_file, load_session_meta, make_client, open_existing_session,
)
from .config import Account, Settings
from .local_dialog import prompt

Progress = Callable[[str], Awaitable[None]]
Prompter = Callable[[str, str, list[tuple[str, str, str]]], Awaitable[dict[str, str]]]


def extract_user_info(user) -> tuple[int, str, str]:
    full_name = ' '.join(
        part.strip() for part in (getattr(user, 'first_name', None), getattr(user, 'last_name', None))
        if isinstance(part, str) and part.strip()
    )[:120]
    raw_username = getattr(user, 'username', None)
    username = raw_username.strip().lstrip('@')[:64] if isinstance(raw_username, str) else ''
    return user.id, full_name, username


def check_sidecars(path: Path) -> None:
    for suffix in ('-journal', '-wal', '-shm'):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise OperationError('У базы остались служебные файлы SQLite. Закройте программы, использующие сессию, и проверьте базу.')


async def replace_session(target: Path, prepare_and_verify: Callable[[Path], Awaitable[None]]) -> None:
    check_file(target, required=False)
    check_sidecars(target)
    with TemporaryDirectory(prefix='.login-', dir=target.parent) as directory:
        staged = Path(directory) / target.name
        await prepare_and_verify(staged)
        check_file(staged)
        check_sidecars(staged)
        with staged.open('r+b') as database:
            os.fsync(database.fileno())
        check_file(target, required=False)
        check_sidecars(target)
        staged.replace(target)


async def verify_file(path: Path, settings: Settings, account: Account, *, meta: dict | None = None) -> None:
    database = open_existing_session(path)
    try:
        client = make_client(database, settings, meta=meta)
        try:
            async with asyncio.timeout(30):
                await client.connect()
                await Accounts.verify_identity(client, account)
        finally:
            await client.disconnect()
    finally:
        database.close()


async def logout_old_session(snapshot: Path, settings: Settings, account: Account, meta: dict) -> str:
    """End the previous login on Telegram's side using its own (copied) auth key."""
    database = open_existing_session(snapshot)
    try:
        client = make_client(database, settings, meta=meta)
        try:
            async with asyncio.timeout(30):
                await client.connect()
                user = await client.get_me()
                if user is None:
                    return 'Прежняя сессия уже была недействительна.'
                if user.bot or user.id != account.user_id:
                    raise OperationError('Прежняя сессия принадлежит другому аккаунту, выход не выполнен.')
                await client(functions.auth.LogOutRequest())
            return 'Прежняя сессия завершена на сервере Telegram.'
        finally:
            await client.disconnect()
    finally:
        database.close()


async def authorize(
    settings: Settings,
    alias: str,
    expected: Account | None,
    progress: Progress,
    prompter: Prompter | None = None,
    *,
    meta: dict | None = None,
    phone: str | None = None,
    code_provider: Callable[[], Awaitable[str | None]] | None = None,
    password: str | None = None,
    notes: list[str] | None = None,
    retire_old: bool = False,
) -> Account:
    ask = prompter or prompt
    target = settings.sessions_dir / f'{alias}.session'
    snapshot: Path | None = None
    old_meta: dict = {}
    if expected is not None and retire_old and target.is_file() and not target.is_symlink():
        # The old auth key disappears when the file is replaced, so keep a copy to log it out afterwards.
        try:
            old_meta = load_session_meta(target)
            snapshot = target.with_name(f'.old-{alias}-{os.urandom(4).hex()}.session')
            shutil.copy2(target, snapshot)
        except OSError:
            snapshot = None
    account = expected
    memory = MemorySession()
    auth_attempted = False
    used_2fa = False
    entered_phone = ''

    async def prepare(staged: Path) -> None:
        nonlocal account, auth_attempted, used_2fa, entered_phone
        if phone and phone.strip():
            entered_phone = phone.strip()
        else:
            await progress('Ожидаю номер телефона в чате с ботом.')
            values = await ask('Вход в Telegram', f'Введите номер своего аккаунта для профиля «{alias}».',
                               [('phone', 'Номер с кодом страны', 'secret')])
            entered_phone = values['phone'].strip()
        client = make_client(memory, settings, request_retries=3, meta=meta)
        try:
            await progress('Запрашиваю код у Telegram.')
            async with asyncio.timeout(30):
                await client.connect()
                sent = await client.send_code_request(entered_phone)
            code = ''
            if code_provider is not None:
                await progress('Ожидаю код подтверждения (проверяю чат 777000)…')
                auto_code = await code_provider()
                if auto_code:
                    code = re.sub(r'[\s-]+', '', auto_code)
            if not code:
                await progress('Ожидаю код подтверждения в чате с ботом.')
                values = await ask('Код подтверждения', 'Введите код, полученный от Telegram (можно с пробелами, например 123 45).',
                                   [('code', 'Код подтверждения', 'secret')])
                code = re.sub(r'[\s-]+', '', values['code'])
            auth_attempted = True
            try:
                async with asyncio.timeout(30):
                    await client.sign_in(entered_phone, code, phone_code_hash=sent.phone_code_hash)
            except errors.SessionPasswordNeededError:
                used_2fa = True
                typed = password
                if not typed:
                    await progress('Ожидаю пароль двухэтапной аутентификации в чате с ботом.')
                    values = await ask('Двухэтапная аутентификация', 'Введите пароль своего аккаунта.',
                                       [('password', 'Пароль двухэтапной аутентификации', 'secret')])
                    typed = values['password']
                try:
                    async with asyncio.timeout(30):
                        await client.sign_in(password=typed)
                except errors.PasswordHashInvalidError:
                    if typed is not password or not password:
                        raise
                    raise OperationError('Сохранённый пароль 2FA не подходит. Выполните повторный вход вручную.') from None
            async with asyncio.timeout(30):
                if expected is not None:
                    await Accounts.verify_identity(client, expected)
                    user = await client.get_me()
                    uid, full_name, username = extract_user_info(user) if user else (expected.user_id, expected.name, expected.username)
                    account = Account(alias, uid, full_name, username)
                else:
                    user = await client.get_me()
                    if user is None or user.bot:
                        raise OperationError('Telegram не подтвердил вход в пользовательский аккаунт.')
                    if any(profile.user_id == user.id for profile in settings.accounts.values()):
                        raise DuplicateAccount('Этот аккаунт уже добавлен. Откройте его профиль для повторного входа.')
                    uid, full_name, username = extract_user_info(user)
                    account = Account(alias, uid, full_name, username)
                if meta is not None and user is not None:
                    now_ts = int(time.time())
                    meta.update({
                        'twoFA': (password or True) if used_2fa else None,
                        'id': user.id,
                        'phone': getattr(user, 'phone', None) or entered_phone,
                        'username': username,
                        'is_premium': bool(getattr(user, 'premium', False)),
                        'has_profile_pic': getattr(user, 'photo', None) is not None,
                        'last_check_time': now_ts,
                        'first_name': getattr(user, 'first_name', None) or '',
                        'last_name': getattr(user, 'last_name', None) or '',
                        'session_file': target.name,
                    })
        finally:
            await client.disconnect()

        database = SQLiteSession(str(staged))
        try:
            database.set_dc(memory.dc_id, memory.server_address, memory.port)
            database.auth_key = memory.auth_key
            database.save()
        finally:
            database.close()
        await progress('Проверяю авторизацию новой сессии с диска.')
        await verify_file(staged, settings, account, meta=meta)

    if expected is None and (target.exists() or target.is_symlink()):
        raise OperationError('Файл нового профиля уже существует.')
    try:
        await replace_session(target, prepare)
        if meta:
            meta_target = target.with_suffix('.json')
            meta_target.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')
            if os.name == 'posix':
                meta_target.chmod(0o600)
    except (Exception, asyncio.CancelledError):
        if snapshot is not None:
            snapshot.unlink(missing_ok=True)
        if auth_attempted and memory.auth_key:
            # Clean up only the newly created remote login. It uses a separate key.
            try:
                async with asyncio.timeout(8):
                    client = make_client(memory, settings)
                    try:
                        await client.connect()
                        await client(functions.auth.LogOutRequest())
                    finally:
                        await client.disconnect()
            except Exception:
                pass
        raise
    # The new session is already in place: failures below must not touch it.
    try:
        if snapshot is not None and account is not None:
            try:
                note = await logout_old_session(snapshot, settings, account, old_meta)
            except Exception as error:
                note = f'Прежнюю сессию завершить не удалось ({type(error).__name__}). Проверьте раздел «Устройства».'
            if notes is not None:
                notes.append(note)
    finally:
        if snapshot is not None:
            snapshot.unlink(missing_ok=True)
    return account


async def detect_user_info(path: Path, settings: Settings, *, meta: dict | None = None) -> tuple[int, str, str, dict]:
    database = open_existing_session(path)
    try:
        client = make_client(database, settings, meta=meta)
        try:
            async with asyncio.timeout(30):
                await client.connect()
                user = await client.get_me()
                if user is None or user.bot:
                    raise OperationError('Сессия не авторизована или принадлежит боту.')
                uid, full_name, username = extract_user_info(user)
                info = {
                    'id': uid,
                    'phone': getattr(user, 'phone', None) or '',
                    'username': username,
                    'is_premium': bool(getattr(user, 'premium', False)),
                    'has_profile_pic': getattr(user, 'photo', None) is not None,
                    'last_check_time': int(time.time()),
                    'first_name': getattr(user, 'first_name', None) or '',
                    'last_name': getattr(user, 'last_name', None) or '',
                }
                return uid, full_name, username, info
        finally:
            await client.disconnect()
    finally:
        database.close()


async def import_session(
    settings: Settings,
    alias: str,
    source: Path,
    progress: Progress,
    *,
    expected_id: int | None = None,
    meta: dict | None = None,
) -> Account:
    target = settings.sessions_dir / f'{alias}.session'
    check_file(source)
    check_sidecars(source)
    if source.suffix.lower() != '.session':
        raise OperationError('Выберите локальный файл Telethon с расширением .session.')
    if target.exists() or target.is_symlink():
        raise OperationError('Файл нового профиля уже существует.')

    effective_meta = dict(meta) if meta is not None else dict(load_session_meta(source))
    detected_id, detected_name, detected_username = 0, '', ''

    async def prepare(staged: Path) -> None:
        nonlocal detected_id, detected_name, detected_username
        await progress('Проверяю выбранный файл и авторизацию сессии.')
        def copy() -> None:
            with source.open('rb') as input_file, staged.open('xb') as output_file:
                shutil.copyfileobj(input_file, output_file)

        transfer = asyncio.create_task(asyncio.to_thread(copy))
        try:
            await asyncio.shield(transfer)
        except asyncio.CancelledError:
            await transfer
            raise
        check_sidecars(source)
        detected_id, detected_name, detected_username, user_info = await detect_user_info(staged, settings, meta=effective_meta)
        if expected_id is not None and detected_id != expected_id:
            raise OperationError('Telegram ID в файле .session не совпадает с указанным в .json.')
        if any(profile.user_id == detected_id for profile in settings.accounts.values()):
            raise DuplicateAccount('Этот аккаунт уже добавлен.')
        for key, value in user_info.items():
            effective_meta.setdefault(key, value)
        effective_meta['last_check_time'] = user_info['last_check_time']
        effective_meta['session_file'] = target.name

    await replace_session(target, prepare)
    if effective_meta:
        meta_target = target.with_suffix('.json')
        meta_target.write_text(json.dumps(effective_meta, ensure_ascii=False, indent=2), encoding='utf-8')
        if os.name == 'posix':
            meta_target.chmod(0o600)
    return Account(alias, detected_id, detected_name, detected_username)
