import asyncio
import json
from pathlib import Path

from telethon.sessions import MemorySession

from .accounts import OperationError, make_client
from .config import Account, Settings, SettingsStore, connection_values
from .local_dialog import prompt
from .login import Progress, Prompter, authorize, import_session


def next_alias(settings: Settings) -> str:
    for number in range(1, 10001):
        alias = f'account-{number:02d}'
        target = settings.sessions_dir / f'{alias}.session'
        if alias not in settings.accounts and not target.exists() and not target.is_symlink():
            return alias
    raise OperationError('Нет свободного имени для нового профиля.')


def load_json_metadata(path: Path) -> tuple[dict | None, int | None]:
    if not path.is_file() or path.is_symlink():
        return None, None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    raw_id = data.get('user_id') or data.get('id')
    expected_id = None
    if isinstance(raw_id, int) and raw_id > 0:
        expected_id = raw_id
    elif isinstance(raw_id, str) and raw_id.isdigit() and int(raw_id) > 0:
        expected_id = int(raw_id)
    return data, expected_id


async def new_profile(
    settings: Settings,
    store: SettingsStore,
    progress: Progress,
    *,
    importing: bool,
    prompter: Prompter | None = None,
    device_meta: dict | None = None,
) -> str:
    ask = prompter or prompt
    alias = next_alias(settings)
    if importing:
        await progress('Ожидаю файл .session в чате с ботом.')
        values = await ask(
            'Импорт сессии',
            'Отправьте файл .session (при наличии можно также отправить .json файл — параметры устройства, API и Telegram ID определятся автоматически).',
            [('file', 'Файл сессии (.session)', 'file')],
        )
        source = Path(values['file']).absolute()
        json_path = Path(values['json']) if values.get('json') else source.with_suffix('.json')
        meta, expected_id = load_json_metadata(json_path)
        account = await import_session(settings, alias, source, progress, expected_id=expected_id, meta=meta)
    else:
        account = await authorize(settings, alias, None, progress, prompter=ask, meta=device_meta)
    try:
        store.profiles(settings, {**settings.accounts, alias: account})
    except Exception:
        settings.sessions_dir.joinpath(f'{alias}.session').unlink(missing_ok=True)
        settings.sessions_dir.joinpath(f'{alias}.json').unlink(missing_ok=True)
        raise
    details = [part for part in (account.name, f'@{account.username}' if account.username else '') if part]
    suffix = f' ({", ".join(details)})' if details else ''
    used_meta = device_meta if not importing else meta
    dev = ''
    if used_meta and used_meta.get('device'):
        dev = f'\nУстройство: {used_meta["device"]} ({used_meta.get("sdk", "")})'
    return f'Аккаунт «{alias}» добавлен{suffix}. Сессия авторизована.{dev}'

async def change_connection(
    settings: Settings,
    store: SettingsStore,
    progress: Progress,
    prompter: Prompter | None = None,
) -> str:
    ask = prompter or prompt
    await progress('Ожидаю API ID и API HASH в чате с ботом.')
    values = await ask('Параметры подключения', 'Введите данные приложения из my.telegram.org.',
                       [('api_id', 'API ID', 'text'), ('api_hash', 'API HASH', 'secret')])
    api_id, api_hash = connection_values(values['api_id'].strip(), values['api_hash'].strip())
    store.connection(settings, api_id, api_hash)
    return 'Параметры сохранены. Telegram проверит API HASH при следующем входе.'

async def verify_connection(settings: Settings) -> str:
    client = make_client(MemorySession(), settings)
    try:
        async with asyncio.timeout(25):
            await client.connect()
    finally:
        await client.disconnect()
    return 'Связь с Telegram установлена. API HASH проверяется при входе.'

