import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from menu_helpers import select, start_menu

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, SendMessage
from telethon import errors

from session_manager.bot import bot_router
from session_manager.config import Account, SettingsStore, parse_settings
from session_manager.emoji import Appearance
from session_manager.jobs import Outcome, Reports
from session_manager.local_dialog import InputCancelled
from session_manager.login import authorize


class ManagementTests(unittest.TestCase):
    def test_new_install_can_start_with_no_accounts(self):
        settings = parse_settings({
            'owner_id': '11', 'api_id': '12', 'api_hash': 'a' * 32,
            'bot_token': '123456:FAKE_TOKEN', 'accounts': {},
        }, None)
        self.assertEqual(settings.accounts, {})

    def test_reports_separate_skipped_success_and_errors(self):
        reports = Reports()
        reports.record('Вход', Outcome.SUCCESS, 'Авторизован.')
        reports.record('Проверка', Outcome.SKIPPED, 'Операция отменена.')
        reports.record('Устройства', Outcome.ERROR, 'Ошибка соединения.')
        self.assertEqual([reports.totals[outcome] for outcome in Outcome], [1, 1, 1])

    def test_configuration_changes_are_saved_for_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            store = SettingsStore(path, {})
            settings = parse_settings({
                'owner_id': '11', 'api_id': '12', 'api_hash': 'a' * 32,
                'bot_token': '123456:FAKE_TOKEN', 'accounts': {},
            }, path)
            store.profiles(settings, {'personal': Account('personal', 11)})
            store.connection(settings, 20, 'b' * 32)
            restored = SettingsStore(path, {}).load()
            self.assertEqual(restored.accounts, settings.accounts)
            self.assertEqual(restored.api_id, 20)
            self.assertEqual(restored.api_hash, 'b' * 32)


class InterfaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_2fa_cancellation_leaves_existing_session_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / 'personal.session'
            target.write_bytes(b'original')
            target.chmod(0o600)
            settings = SimpleNamespace(sessions_dir=root)
            client = AsyncMock()
            client.send_code_request.return_value = SimpleNamespace(phone_code_hash='temporary-hash')
            client.sign_in.side_effect = errors.SessionPasswordNeededError(request=None)
            dialogs = AsyncMock(side_effect=[{'phone': '+10000000000'}, {'code': '12345'}, InputCancelled()])
            progress = AsyncMock()
            with patch('session_manager.login.make_client', return_value=client), patch('session_manager.login.prompt', dialogs):
                with self.assertRaises(InputCancelled):
                    await authorize(settings, 'personal', Account('personal', 11), progress)
            self.assertEqual(target.read_bytes(), b'original')
            self.assertEqual(list(root.iterdir()), [target])
            self.assertIn('двухэтапной', dialogs.await_args.args[2][0][1])
            visible = str(progress.await_args_list)
            self.assertNotIn('12345', visible)
            self.assertNotIn('+10000000000', visible)
            client.disconnect.assert_awaited_once()

    async def test_premium_rejection_falls_back_in_message_and_buttons(self):
        bad_request = TelegramBadRequest(SendMessage(chat_id=11, text='test'), 'CUSTOM_EMOJI_INVALID')
        message = SimpleNamespace(answer=AsyncMock(side_effect=[bad_request, True]))
        appearance = Appearance()
        buttons = [[appearance.button('Настройки', 'settings')]]
        await appearance.show(message, 'Меню <тест>', buttons, new=True, icon='home')
        premium, fallback = message.answer.await_args_list
        self.assertIn('<tg-emoji emoji-id=', premium.args[0])
        self.assertIn('&lt;тест&gt;', premium.args[0])
        self.assertIsNotNone(premium.kwargs['reply_markup'].inline_keyboard[0][0].icon_custom_emoji_id)
        self.assertNotIn('<tg-emoji', fallback.args[0])
        plain_button = fallback.kwargs['reply_markup'].inline_keyboard[0][0]
        self.assertIsNone(plain_button.icon_custom_emoji_id)
        self.assertTrue(plain_button.text.endswith('Настройки'))

    async def test_bot_can_cancel_while_local_login_is_waiting(self):
        rendered = []
        started, cancelled, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send(_bot, method, **_kwargs):
            if isinstance(method, (EditMessageText, SendMessage)):
                rendered.append(method)
                if 'Операция отменена.' in method.text:
                    finished.set()
            return True

        async def login(_settings, _alias, _expected, progress):
            await progress('Ожидаю код подтверждения в локальном окне.')
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        bot = Bot('123456:FAKE_TOKEN', session=send)
        settings = SimpleNamespace(owner_id=11, accounts={'personal': Account('personal', 11)})
        accounts = SimpleNamespace(lock=Mock(return_value=asyncio.Lock()))
        dispatcher = Dispatcher()
        dispatcher.include_router(bot_router(settings, accounts, Mock()))
        self.addAsyncCleanup(dispatcher.emit_shutdown)

        async def callback(data, sender=11):
            await dispatcher.feed_raw_update(bot, {
                'update_id': 1,
                'callback_query': {
                    'id': 'callback', 'from': {'id': sender, 'is_bot': False, 'first_name': 'Test'},
                    'chat_instance': 'chat', 'data': data,
                    'message': {'message_id': 22, 'date': 1, 'chat': {'id': 11, 'type': 'private'}},
                },
            })

        with patch('session_manager.handlers.authorize', login):
            await start_menu(dispatcher, bot)
            for label in ('Аккаунты', 'personal', 'Повторный вход', 'Подтвердить'):
                await callback(select(rendered[-1], label))
            await asyncio.wait_for(started.wait(), timeout=2)
            stop = rendered[-1].reply_markup.inline_keyboard[0][0].callback_data
            await callback(stop, sender=12)
            self.assertFalse(cancelled.is_set())
            await callback(stop)
            await asyncio.wait_for(finished.wait(), timeout=2)
        self.assertTrue(cancelled.is_set())
        self.assertIn('Пропущено · 1', rendered[-1].text)
