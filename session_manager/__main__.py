import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNotFound, TelegramUnauthorizedError
from filelock import Timeout

from .accounts import Accounts, error_message
from .bot import bot_router
from .config import ConfigError, SettingsStore, configure_file_logging, configure_logging, parse_settings, storage
from .local_dialog import InputCancelled, prompt

log = logging.getLogger(__name__)


async def verify_bot_token(token: str) -> None:
    async with asyncio.timeout(20), Bot(token) as bot:
        await bot.get_me()


async def provision(store: SettingsStore, previous=None):
    fields = [
        ('bot_token', 'Токен бота от BotFather', 'secret'),
        ('owner_id', 'Telegram ID администратора', 'text'),
    ]
    if previous is None:
        fields += [('api_id', 'API ID', 'text'), ('api_hash', 'API HASH', 'secret')]
    detail = 'Введите данные на этом компьютере. После запуска откройте личный чат с ботом и отправьте /start.'
    if previous is not None:
        detail = 'Telegram отклонил прежний токен. Укажите действующий токен и Telegram ID администратора.'
    while True:
        values = await prompt('Настройка Telegram-бота', detail, fields)
        data = {name: value.strip() for name, value in values.items()}
        if previous is not None:
            data.update(api_id=previous.api_id, api_hash=previous.api_hash,
                        accounts={alias: account.user_id for alias, account in previous.accounts.items()})
        try:
            settings = parse_settings(data, store.directory)
            if previous and settings.owner_id != previous.owner_id:
                raise ConfigError('Для сохранённых профилей укажите прежний ID администратора.')
            await verify_bot_token(settings.bot_token)
        except ConfigError as error:
            detail = error_message(error)
            continue
        except (TelegramUnauthorizedError, TelegramNotFound):
            detail = 'Telegram отклонил токен. Укажите действующий токен от BotFather.'
            continue
        store.save(settings)
        return settings


async def run(store: SettingsStore) -> None:
    try:
        settings = store.load()
    except ConfigError:
        if store.file.exists() or store.file.is_symlink():
            raise
        settings = None
    if settings is None:
        settings = await provision(store)
    else:
        try:
            await verify_bot_token(settings.bot_token)
        except (TelegramUnauthorizedError, TelegramNotFound):
            settings = await provision(store, settings)
        if not store.file.exists():
            store.save(settings)

    dispatcher = Dispatcher()
    dispatcher.include_router(bot_router(settings, Accounts(settings), store))
    async with Bot(settings.bot_token) as bot:
        await bot.delete_webhook(drop_pending_updates=True)
        log.info('Бот запущен')
        await dispatcher.start_polling(
            bot, close_bot_session=False, tasks_shutdown_timeout=30, tasks_concurrency_limit=16,
            allowed_updates=['message', 'callback_query'],
        )


def main(notify=None) -> int:
    configure_logging()
    if notify is None:
        notify = lambda message: print(message, file=sys.stderr)
    try:
        store = SettingsStore(*storage())
        with store.lock():
            configure_file_logging(store.directory)
            asyncio.run(run(store))
    except Timeout:
        notify('Бот уже запущен для этого локального хранилища.')
        return 1
    except (KeyboardInterrupt, InputCancelled):
        return 0
    except Exception as error:
        log.info('Бот завершился с ошибкой (%s)', type(error).__name__)
        notify(error_message(error))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
