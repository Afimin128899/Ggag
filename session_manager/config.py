import json
import logging
import os
import re
from dataclasses import dataclass, field, replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import dotenv_values
from filelock import FileLock


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Account:
    alias: str
    user_id: int
    name: str = ''
    username: str = ''

    def button_label(self) -> str:
        if self.username:
            return f'{self.alias} · @{self.username}'[:48]
        if self.name:
            return f'{self.alias} · {self.name}'[:48]
        return self.alias


@dataclass
class Settings:
    owner_id: int
    api_id: int
    api_hash: str = field(repr=False)
    accounts: dict[str, Account]
    sessions_dir: Path
    bot_token: str = field(repr=False)
    admin_ids: tuple[int, ...] = ()

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and (user_id == self.owner_id or user_id in self.admin_ids)

    def path(self, alias: str) -> Path:
        if alias not in self.accounts:
            raise ConfigError('Файл для этого профиля не настроен.')
        return self.sessions_dir / f'{alias}.session'

def positive_id(value: str, name: str, maximum: int = 2**63 - 1) -> int:
    if not re.fullmatch(r'[1-9][0-9]{0,18}', value) or int(value) > maximum:
        raise ConfigError(f'Укажите корректное целое значение для {name}.')
    return int(value)


def connection_values(api_id: str, api_hash: str) -> tuple[int, str]:
    number = positive_id(api_id, 'API ID', 2**31 - 1)
    if not re.fullmatch(r'[0-9a-fA-F]{32}', api_hash):
        raise ConfigError('API HASH должен содержать 32 шестнадцатеричных символа.')
    return number, api_hash.lower()


def parse_settings(data: dict, directory: Path) -> Settings:
    owner = positive_id(str(data.get('owner_id', '')), 'Telegram ID администратора')
    api_id, api_hash = connection_values(str(data.get('api_id', '')), str(data.get('api_hash', '')))
    token = str(data.get('bot_token', ''))
    if not re.fullmatch(r'[1-9][0-9]*:[A-Za-z0-9_-]+', token):
        raise ConfigError('Укажите токен бота от BotFather.')

    raw_accounts = data.get('accounts', {})
    if not isinstance(raw_accounts, dict):
        raise ConfigError('Локальный список аккаунтов повреждён.')
    accounts = {}
    for alias, raw_entry in raw_accounts.items():
        if not re.fullmatch(r'[a-z][a-z0-9_-]{0,23}', alias):
            raise ConfigError('Псевдонимы аккаунтов должны содержать до 24 латинских букв, цифр, дефисов и подчёркиваний.')
        if isinstance(raw_entry, dict):
            raw_id = raw_entry.get('id', '')
            name = str(raw_entry.get('name', '') or '').strip()[:120]
            username = str(raw_entry.get('username', '') or '').strip().lstrip('@')[:64]
        else:
            raw_id, name, username = raw_entry, '', ''
        accounts[alias] = Account(alias, positive_id(str(raw_id), 'Telegram ID аккаунта'), name, username)

    raw_admins = data.get('admin_ids', [])
    if not isinstance(raw_admins, list):
        raise ConfigError('Список администраторов повреждён.')
    admin_ids: list[int] = []
    for raw_admin in raw_admins:
        uid = positive_id(str(raw_admin), 'Telegram ID администратора')
        if uid != owner and uid not in admin_ids:
            admin_ids.append(uid)
    return Settings(owner, api_id, api_hash, accounts, directory, token, tuple(admin_ids))


def storage() -> tuple[Path, dict]:
    if os.name == 'posix':
        os.umask(0o077)
    project = Path(__file__).resolve().parent.parent
    legacy = {**dotenv_values(project / '.env'), **os.environ}
    directory = project / (legacy.get('SESSIONS_DIR') or 'sessions')
    if directory.is_symlink():
        raise ConfigError('SESSIONS_DIR должен быть обычным локальным каталогом.')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == 'posix' and directory.stat().st_mode & 0o077:
        raise ConfigError('Ограничьте права на SESSIONS_DIR командой chmod 700.')
    return directory.resolve(), legacy


class SettingsStore:
    def __init__(self, directory: Path, legacy: dict):
        self.directory = directory
        self.legacy = legacy
        self.file = directory / '.settings.json'

    def lock(self) -> FileLock:
        return FileLock(self.directory / '.manager.lock', timeout=0, mode=0o600)

    def load(self) -> Settings | None:
        if self.file.is_symlink():
            raise ConfigError('Файл настроек должен находиться в локальном хранилище.')
        if self.file.exists():
            if os.name == 'posix' and self.file.stat().st_mode & 0o077:
                raise ConfigError('Ограничьте доступ к локальному файлу настроек.')
            try:
                data = json.loads(self.file.read_text(encoding='utf-8'))
            except ValueError:
                raise ConfigError('Локальный файл настроек повреждён.') from None
            if not isinstance(data, dict):
                raise ConfigError('Локальный файл настроек повреждён.')
            return parse_settings(data, self.directory)

        if not self.legacy.get('BOT_TOKEN'):
            return None
        profiles = {}
        for item in (self.legacy.get('ACCOUNTS') or '').split(','):
            if item:
                alias, _, user_id = item.strip().partition(':')
                if alias in profiles:
                    raise ConfigError('В прежней конфигурации повторяется псевдоним аккаунта.')
                profiles[alias] = user_id
        settings = parse_settings({
            'owner_id': self.legacy.get('BOT_OWNER_ID'),
            'api_id': self.legacy.get('API_ID'),
            'api_hash': self.legacy.get('API_HASH'),
            'bot_token': self.legacy['BOT_TOKEN'],
            'accounts': profiles,
        }, self.directory)
        return settings

    def save(self, settings: Settings) -> None:
        data = {
            'owner_id': settings.owner_id, 'api_id': settings.api_id, 'api_hash': settings.api_hash,
            'bot_token': settings.bot_token,
            'admin_ids': list(settings.admin_ids),
            'accounts': {
                alias: (
                    {'id': account.user_id, 'name': account.name, 'username': account.username}
                    if account.name or account.username
                    else account.user_id
                )
                for alias, account in settings.accounts.items()
            },
        }
        temporary = None
        try:
            with NamedTemporaryFile('w', encoding='utf-8', dir=self.directory, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(data, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.file)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def connection(self, settings: Settings, api_id: int, api_hash: str) -> None:
        self.save(replace(settings, api_id=api_id, api_hash=api_hash))
        settings.api_id, settings.api_hash = api_id, api_hash

    def profiles(self, settings: Settings, accounts: dict[str, Account]) -> None:
        self.save(replace(settings, accounts=accounts))
        settings.accounts = accounts

    def admins(self, settings: Settings, admin_ids: tuple[int, ...]) -> None:
        cleaned = tuple(dict.fromkeys(uid for uid in admin_ids if uid != settings.owner_id))
        self.save(replace(settings, admin_ids=cleaned))
        settings.admin_ids = cleaned


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    for name in ('aiogram', 'telethon', 'aiohttp', 'asyncio'):
        logger = logging.getLogger(name)
        logger.addHandler(logging.NullHandler())
        logger.propagate = False


def configure_file_logging(directory: Path) -> None:
    path = directory / '.manager.log'
    if path.is_symlink():
        raise ConfigError('Журнал должен находиться в локальном хранилище.')
    handler = RotatingFileHandler(path, maxBytes=256_000, backupCount=2, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logging.getLogger().addHandler(handler)
