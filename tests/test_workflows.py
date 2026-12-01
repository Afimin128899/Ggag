import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, SendMessage
from aiogram.types import Message

from menu_helpers import select, start_menu
from session_manager.accounts import Accounts, Item, OperationError
from session_manager.bot import bot_router
from session_manager.config import Account, Settings, SettingsStore
from session_manager.database import Database


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.settings = Settings(11, 12, 'a' * 32, {f'user{i}': Account(f'user{i}', i + 11)
                                for i in range(10)}, root, '123456:FAKE_TOKEN')
        self.store = SettingsStore(root, {})
        self.accounts = AsyncMock(spec=Accounts)
        self.sent = 0
        self.screen = None
        self.responses = []
        self.deleted = False
        self.failure = None
        self.bot = Bot(self.settings.bot_token, session=self.deliver)
        self.mount()
        await start_menu(self.dispatcher, self.bot)

    def mount(self):
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(bot_router(self.settings, self.accounts, self.store))

    async def asyncTearDown(self):
        await self.dispatcher.emit_shutdown()

    async def deliver(self, bot, method, **kwargs):
        if isinstance(method, AnswerCallbackQuery):
            self.responses.append(method)
            return True
        if self.failure:
            failure, self.failure = self.failure, None
            raise failure(method)
        if isinstance(method, SendMessage):
            self.sent += 1
            self.deleted = False
        elif self.deleted:
            raise TelegramBadRequest(method, 'message to edit not found')
        self.screen = method
        if getattr(method, 'text', None):
            self.text = method.text
        return Message.model_validate({'message_id': self.sent + 100, 'date': 1,
                                       'chat': {'type': 'private', 'id': 11}}, context={'bot': bot})

    async def press(self, label=None, token=None):
        await self.dispatcher.feed_raw_update(self.bot, {
            'update_id': 2, 'callback_query': {
                'id': 'query', 'from': {'id': 11, 'is_bot': False, 'first_name': 'Test'},
                'data': token or select(self.screen, label), 'chat_instance': 'chat',
                'message': {'message_id': self.sent + 100, 'date': 1, 'chat': {'id': 11, 'type': 'private'}},
            },
        })
        await asyncio.sleep(0)

    async def test_navigation_refresh_deletion_and_stale_click(self):
        await self.press('Аккаунты')
        await self.press('Далее')
        await self.press('user8')
        old = select(self.screen, 'Проверить вход')
        await self.press('Назад')
        self.assertIsInstance(select(self.screen, 'user8'), str)
        await self.press(token=old)
        self.accounts.verify_status.assert_not_called()
        self.assertIn('устарела', self.responses[-1].text)
        await self.press('Обновить')
        self.assertEqual(self.sent, 1)
        self.deleted = True
        await self.press('user8')
        self.assertEqual(self.sent, 2)
        await self.press('Убрать профиль')
        await self.press('Отмена')
        self.assertIn('user8', self.settings.accounts)
        await self.press('Убрать профиль')
        await self.press('Подтвердить')
        self.assertNotIn('user8', self.settings.accounts)
        await self.press('Назад')
        self.assertIsInstance(select(self.screen, 'user9'), str)

    async def test_device_refresh_confirmation_and_return_to_page(self):
        self.accounts.devices.return_value = [Item(i, f'device{i}', i == 0) for i in range(10)]
        for label in ('Аккаунты', 'user0', 'Устройства', 'Текущий · device0', 'Далее', 'Обновить'):
            await self.press(label)
        self.assertIsInstance(self.screen, EditMessageReplyMarkup)
        await self.press('device8')
        await self.press('Отмена')
        await self.press('device9')
        await self.press('Подтвердить')
        self.accounts.reset_device.assert_awaited_once_with('user0', 9)
        await self.press('Назад')
        self.assertIsInstance(select(self.screen, 'device8'), str)
        self.assertEqual(self.sent, 1)

    async def test_batch_summary_and_restart(self):
        self.accounts.verify_status.side_effect = [OperationError('Ошибка проверки.')] + [None] * 9
        await self.press('Проверить все')
        self.assertIn('100%', self.text)
        self.assertIn('Успешно · 9', self.text)
        self.assertIn('Ошибки · 1', self.text)
        await self.press('Отчёты')
        await self.press('Далее')
        await self.dispatcher.emit_shutdown()
        self.mount()
        await self.dispatcher.emit_startup(bot=self.bot)
        self.assertIsInstance(select(self.screen, 'Назад'), str)
        self.assertIn('Успешно · 9', self.text)
        self.assertEqual(self.sent, 1)

    async def test_restart_reports_interruption_once(self):
        await self.dispatcher.emit_shutdown()
        db = Database(self.settings.sessions_dir / '.ui-11-123456.sqlite')
        db.set('operation', 'Завершение сеанса')
        db.connection.close()
        for _ in range(2):
            self.mount()
            await self.dispatcher.emit_startup(bot=self.bot)
            self.assertIn('Проверьте результат операции', self.text)
            self.assertIn('Ошибки · 1', self.text)
            if not _:
                await self.dispatcher.emit_shutdown()
        self.accounts.reset_device.assert_not_awaited()

    async def test_retry_after_preserves_latest_screen(self):
        self.failure = lambda method: TelegramRetryAfter(method, 'retry after', retry_after=1)
        await self.press('Аккаунты')
        await self.press('Проверить все')
        self.accounts.verify_status.assert_not_called()
        await asyncio.sleep(1.1)
        self.assertIn('Ваши аккаунты', self.text)
        self.assertEqual(self.sent, 1)

    async def test_profile_and_connection_operations(self):
        for section, label, service in [
            ('Аккаунты', 'Добавить аккаунт', 'new_profile'),
            ('Аккаунты', 'Импортировать .session', 'new_profile'),
            ('Подключение', 'Изменить API ID и API HASH', 'change_connection'),
            ('Подключение', 'Проверить соединение', 'verify_connection'),
        ]:
            with self.subTest(label=label), patch(f'session_manager.handlers.{service}', new_callable=AsyncMock) as op:
                op.return_value = 'Готово'
                await self.press(section)
                await self.press(label)
                op.assert_awaited_once()
                self.assertIn('Готово', self.text)
                await self.press('Главное меню')

    async def test_batch_stop_finishes_current_account_and_skips_queue(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def verify(_alias):
            started.set()
            await release.wait()

        self.accounts.verify_status.side_effect = verify
        launch = select(self.screen, 'Проверить все')
        await self.press(token=launch)
        await asyncio.wait_for(started.wait(), 1)
        await self.press(token=launch)
        await self.press('Отмена')
        release.set()
        await asyncio.sleep(0)
        self.accounts.verify_status.assert_awaited_once()
        self.assertIn('Проверка остановлена', self.text)
        self.assertIn('Пропущено · 9', self.text)
        self.assertIn('100%', self.text)

    async def test_open_progress_after_deleted_message_and_network_error(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def verify(_alias):
            started.set()
            await release.wait()
            raise TimeoutError()

        self.accounts.verify_status.side_effect = verify
        for label in ('Аккаунты', 'user0', 'Проверить вход'):
            await self.press(label)
        await asyncio.wait_for(started.wait(), 1)
        await self.press('Главное меню')
        await self.press('Ход операции')
        self.deleted = True
        release.set()
        await asyncio.sleep(0)
        self.assertEqual(self.sent, 2)
        self.assertIn('Ошибки · 1', self.text)
        self.assertIn('Проверьте результат', self.text)
        await self.press('Назад')
        self.assertIsInstance(select(self.screen, 'Проверить вход'), str)
