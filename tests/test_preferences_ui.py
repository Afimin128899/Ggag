import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText, SendMessage
from aiogram.types import Message

from menu_helpers import select, start_menu
from session_manager.accounts import Accounts
from session_manager.bot import bot_router
from session_manager.config import Account, Settings, SettingsStore


class PreferencesUITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.settings = Settings(11, 12, 'a' * 32, {'user0': Account('user0', 11)}, root, '123456:FAKE_TOKEN')
        self.store = SettingsStore(root, {})
        self.accounts = AsyncMock(spec=Accounts)
        self.sent = 0
        self.methods = []
        self.responses = []
        self.screen = None
        self.text = ''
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
        self.methods.append(method)
        if isinstance(method, SendMessage):
            self.sent += 1
        self.screen = method
        if getattr(method, 'text', None):
            self.text = method.text
        return Message.model_validate(
            {'message_id': self.sent + 100, 'date': 1, 'chat': {'type': 'private', 'id': 11}},
            context={'bot': bot},
        )

    async def press(self, label: str):
        await self.dispatcher.feed_raw_update(self.bot, {
            'update_id': 2,
            'callback_query': {
                'id': 'query',
                'from': {'id': 11, 'is_bot': False, 'first_name': 'Test'},
                'data': select(self.screen, label),
                'chat_instance': 'chat',
                'message': {'message_id': self.sent + 100, 'date': 1, 'chat': {'id': 11, 'type': 'private'}},
            },
        })
        await asyncio.sleep(0)

    async def test_toggle_updates_only_markup_answers_and_persists_across_restart(self):
        await self.press('Настройки бота')
        self.assertIsInstance(self.screen, EditMessageText)
        self.assertEqual(self.sent, 1)
        self.assertIn('Подтверждение операций', self.text)
        self.assertIn('Как работает:', self.text)

        self.methods.clear()
        await self.press('Подтверждение · 🟢 Включено')
        self.assertEqual(len(self.methods), 1)
        self.assertIsInstance(self.methods[0], EditMessageReplyMarkup)
        self.assertIsInstance(select(self.screen, 'Подтверждение · 🔴 Выключено'), str)
        self.assertIn('🔴 Выключено', self.responses[-1].text)
        self.assertEqual(self.sent, 1)

        # Restart bot and verify state is restored
        await self.dispatcher.emit_shutdown()
        self.mount()
        await self.dispatcher.emit_startup(bot=self.bot)
        self.assertIsInstance(select(self.screen, 'Подтверждение · 🔴 Выключено'), str)
        self.assertEqual(self.sent, 1)

    async def test_reset_confirmation_and_cancel(self):
        await self.press('Настройки бота')
        # Pressing reset when already at defaults shows toast without redraw
        self.methods.clear()
        await self.press('Сбросить по умолчанию')
        self.assertEqual(self.methods, [])
        self.assertIn('по умолчанию', self.responses[-1].text)

        # Toggle one setting, then test cancel and confirm reset
        await self.press('Защита меню · 🟢 Включено')
        await self.press('Сбросить по умолчанию')
        self.assertIn('Сброс настроек', self.text)
        await self.press('Отмена')
        self.assertIsInstance(select(self.screen, 'Защита меню · 🔴 Выключено'), str)

        await self.press('Сбросить по умолчанию')
        await self.press('Подтвердить')
        self.assertIsInstance(select(self.screen, 'Защита меню · 🟢 Включено'), str)
        self.assertIn('сброшены', self.responses[-1].text)

    async def send_text(self, text: str, sender: int = 11):
        await self.dispatcher.feed_raw_update(self.bot, {
            'update_id': 3,
            'message': {
                'message_id': 50,
                'date': 1,
                'chat': {'id': 11, 'type': 'private'},
                'from': {'id': sender, 'is_bot': False, 'first_name': 'Test'},
                'text': text,
            },
        })
        await asyncio.sleep(0)

    async def test_connection_change_via_bot_chat_without_local_window(self):
        await self.press('Подключение')
        await self.press('Изменить API ID и API HASH')
        self.assertIn('API ID', self.text)
        # Non-owner input is ignored
        await self.send_text('999', sender=12)
        self.assertIn('API ID', self.text)
        # Owner sends API ID, then API HASH
        await self.send_text('55555')
        self.assertIn('API HASH', self.text)
        await self.send_text('b' * 32)
        self.assertEqual(self.settings.api_id, 55555)
        self.assertEqual(self.settings.api_hash, 'b' * 32)
        self.assertIn('Параметры сохранены', self.text)

    async def test_bot_chat_input_can_be_cancelled(self):
        await self.press('Подключение')
        await self.press('Изменить API ID и API HASH')
        self.assertIn('API ID', self.text)
        await self.press('Отмена')
        self.assertIn('Операция отменена.', self.text)

    async def test_start_always_replies_with_new_menu_message(self):
        await self.press('Настройки бота')
        before = self.sent
        await start_menu(self.dispatcher, self.bot)
        self.assertEqual(self.sent, before + 1)
        self.assertIn('Главное меню', self.text)

    def test_json_metadata_parses_and_applies_to_client(self):
        import json
        from unittest.mock import patch
        from telethon.sessions import MemorySession
        from session_manager.accounts import make_client
        from session_manager.services import load_json_metadata

        sample = {
            'app_id': 34910343,
            'app_hash': 'd20860d195501ba0993b794f952b1ef1',
            'device': 'Lenovo ThinkPad X1',
            'sdk': 'Windows 11 Pro',
            'app_version': '5.4.0 x64',
            'system_lang_code': 'en',
            'lang_code': 'en',
            'id': 8710225301,
        }
        json_file = Path(self.folder.name) / 'account.json'
        json_file.write_text(json.dumps(sample), encoding='utf-8')
        meta, expected_id = load_json_metadata(json_file)
        self.assertEqual(expected_id, 8710225301)
        with patch('session_manager.accounts.TelegramClient') as mock_client:
            make_client(MemorySession(), self.settings, meta=meta)
            args, kwargs = mock_client.call_args
            self.assertEqual(args[1], 34910343)
            self.assertEqual(args[2], 'd20860d195501ba0993b794f952b1ef1')
            self.assertEqual(kwargs['device_model'], 'Lenovo ThinkPad X1')
            self.assertEqual(kwargs['system_version'], 'Windows 11 Pro')
            self.assertEqual(kwargs['app_version'], '5.4.0 x64')
            self.assertEqual(kwargs['lang_code'], 'en')
            self.assertEqual(kwargs['system_lang_code'], 'en')

    async def test_import_replaces_abandoned_phone_prompt(self):
        await self.press('Аккаунты')
        await self.press('Добавить аккаунт')
        self.assertIn('Номер с кодом страны', self.text)
        await self.press('Назад')
        await self.press('Импортировать .session')
        self.assertIn('Файл сессии (.session)', self.text)
        self.assertNotIn('Номер с кодом страны', self.text)

    async def test_account_name_and_username_persisted_and_displayed(self):
        from types import SimpleNamespace
        from session_manager.config import Account, SettingsStore
        from session_manager.login import extract_user_info

        uid, name, username = extract_user_info(
            SimpleNamespace(id=777, first_name='Иван', last_name='Петров', username='ivan_petrov')
        )
        self.assertEqual((uid, name, username), (777, 'Иван Петров', 'ivan_petrov'))
        acc = Account('account-01', uid, name, username)
        self.store.profiles(self.settings, {**self.settings.accounts, 'account-01': acc})
        restored = SettingsStore(Path(self.folder.name), {}).load()
        self.assertEqual(restored.accounts['account-01'], acc)

        await self.press('Аккаунты')
        await self.press('account-01 · @ivan_petrov')
        self.assertIn('Иван Петров', self.text)
        self.assertIn('@ivan_petrov', self.text)

    async def test_device_preset_selection_updates_markup_and_persists(self):
        from session_manager.keyboards import ICONS

        await self.press('Настройки бота')
        await self.press('Устройство входа: Случайное устройство')
        self.assertIn('Устройство для входа', self.text)
        self.methods.clear()
        await self.press('MacBook Pro M3')
        self.assertEqual(len(self.methods), 1)
        self.assertIsInstance(self.methods[0], EditMessageReplyMarkup)
        self.assertIn('MacBook Pro M3', self.responses[-1].text)
        btn = next(b for row in self.screen.reply_markup.inline_keyboard for b in row if b.text == 'MacBook Pro M3')
        self.assertEqual(btn.icon_custom_emoji_id, ICONS['confirm'][1])

        await self.dispatcher.emit_shutdown()
        self.mount()
        await self.dispatcher.emit_startup(bot=self.bot)
        btn = next(b for row in self.screen.reply_markup.inline_keyboard for b in row if b.text == 'MacBook Pro M3')
        self.assertEqual(btn.icon_custom_emoji_id, ICONS['confirm'][1])

    def test_device_preset_randomizes_language_and_includes_lang_pack(self):
        from session_manager.devices import LANGUAGE_PAIRS, PRESETS_BY_KEY

        preset = PRESETS_BY_KEY['thinkpad_x1']
        meta = preset.to_meta(randomize_lang=True)
        self.assertEqual(meta['lang_pack'], 'tdesktop')
        self.assertIn((meta['lang_code'], meta['system_lang_code']), LANGUAGE_PAIRS)
        self.assertEqual(meta['system_lang_pack'], meta['system_lang_code'])

    async def test_device_menu_back_returns_to_origin(self):
        await self.press('Настройки бота')
        await self.press('Устройство входа: Случайное устройство')
        await self.press('Назад')
        self.assertIn('Настройки бота', self.text)

        await self.press('Главное меню')
        await self.press('Аккаунты')
        await self.press('Устройство входа: Случайное устройство')
        await self.press('Назад')
        self.assertIn('Ваши аккаунты', self.text)

    async def test_add_and_remove_admin_persists(self):
        from session_manager.config import SettingsStore

        await self.press('Настройки бота')
        await self.press('Администраторы')
        self.assertIn('11', self.text)
        await self.press('Добавить администратора')
        await self.send_text('998877')
        self.assertIn(998877, self.settings.admin_ids)
        restored = SettingsStore(Path(self.folder.name), {}).load()
        self.assertIn(998877, restored.admin_ids)

        await self.press('Назад')
        await self.press('Удалить ID 998877')
        await self.press('Подтвердить')
        self.assertNotIn(998877, self.settings.admin_ids)

    async def test_add_admin_by_username(self):
        from contextlib import asynccontextmanager
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        client = AsyncMock()
        client.get_entity.return_value = SimpleNamespace(id=556677, bot=False, broadcast=False)

        @asynccontextmanager
        async def fake_auth(_alias):
            yield client

        self.accounts.authorized = fake_auth
        with patch.object(self.bot, 'get_chat', AsyncMock(side_effect=Exception('not found'))):
            pass
        # Test Telethon fallback when Bot API get_chat raises TelegramBadRequest
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import GetChat
        with patch.object(self.bot, 'get_chat', AsyncMock(side_effect=TelegramBadRequest(GetChat(chat_id='@new_admin'), 'chat not found'))):
            await self.press('Настройки бота')
            await self.press('Администраторы')
            await self.press('Добавить администратора')
            await self.send_text('@new_admin')
        self.assertIn(556677, self.settings.admin_ids)
        self.assertIn('@new_admin', self.text)
        await self.press('Назад')
        self.assertIn('@new_admin', self.text)

    async def test_each_admin_has_isolated_db_and_sessions(self):
        await self.press('Настройки бота')
        await self.press('Администраторы')
        await self.press('Добавить администратора')
        await self.send_text('998877')

        # Second admin sends /start in their own private chat
        await self.dispatcher.feed_raw_update(self.bot, {
            'update_id': 10,
            'message': {
                'message_id': 200,
                'date': 1,
                'chat': {'id': 998877, 'type': 'private'},
                'from': {'id': 998877, 'is_bot': False, 'first_name': 'Admin2'},
                'text': '/start',
                'entities': [{'type': 'bot_command', 'offset': 0, 'length': 6}],
            },
        })
        await asyncio.sleep(0)
        # Second admin sees 0 profiles (not owner's user0) and has their own admin directory & DB
        self.assertIn('Профилей: <code>0</code>', self.text)
        admin_dir = Path(self.folder.name) / 'admins' / '998877'
        self.assertTrue((admin_dir / '.settings.json').is_file())
        self.assertTrue((admin_dir / '.ui-998877-123456.sqlite').is_file())

    async def test_get_login_code_from_profile(self):
        self.accounts.login_code.return_value = ('54321', '27.11.2026 18:00:00 UTC')
        await self.press('Аккаунты')
        await self.press('user0')
        await self.press('Получить код')
        self.accounts.login_code.assert_awaited_once_with('user0')
        self.assertIn('54321', self.text)

    async def test_add_account_automatically_sends_session_and_json_files(self):
        from unittest.mock import patch
        from aiogram.methods import SendDocument
        from session_manager.config import Account

        root = Path(self.folder.name)

        async def fake_new_profile(settings, store, _progress, **_kwargs):
            (root / 'account-01.session').write_bytes(b'session')
            (root / 'account-01.json').write_text('{"device": "MacBook Pro"}', encoding='utf-8')
            store.profiles(settings, {**settings.accounts, 'account-01': Account('account-01', 222)})
            return 'Аккаунт «account-01» добавлен.'

        await self.press('Аккаунты')
        self.methods.clear()
        with patch('session_manager.handlers.new_profile', side_effect=fake_new_profile):
            await self.press('Добавить аккаунт')
        docs = [m for m in self.methods if isinstance(m, SendDocument)]
        self.assertEqual(len(docs), 2)
        self.assertIn('account-01', self.text)

    async def test_relogin_uses_saved_phone_and_auto_code_without_prompt(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from session_manager.config import Account
        from session_manager.login import authorize

        root = Path(self.folder.name)
        client = AsyncMock()
        client.send_code_request.return_value = SimpleNamespace(phone_code_hash='hash123')
        client.get_me.return_value = SimpleNamespace(id=11, bot=False, first_name='Test', last_name='', username='testuser', phone='+10000000000', premium=False, photo=None)
        prompter = AsyncMock()
        progress = AsyncMock()

        async def auto_code():
            return '98765'

        with patch('session_manager.login.make_client', return_value=client), patch('session_manager.login.verify_file', AsyncMock()):
            account = await authorize(
                self.settings,
                'user0',
                Account('user0', 11),
                progress,
                prompter=prompter,
                phone='+10000000000',
                code_provider=auto_code,
            )
        prompter.assert_not_awaited()
        client.sign_in.assert_awaited_once_with('+10000000000', '98765', phone_code_hash='hash123')
        self.assertEqual(account.username, 'testuser')
        self.assertTrue((root / 'user0.session').is_file())

    async def test_relogin_falls_back_to_manual_code_when_auto_code_missing(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from session_manager.config import Account
        from session_manager.login import authorize

        client = AsyncMock()
        client.send_code_request.return_value = SimpleNamespace(phone_code_hash='hash123')
        client.get_me.return_value = SimpleNamespace(id=11, bot=False, first_name='Test', last_name='', username='testuser', phone='+10000000000', premium=False, photo=None)
        prompter = AsyncMock(return_value={'code': '11223'})
        progress = AsyncMock()

        async def no_code():
            return None

        with patch('session_manager.login.make_client', return_value=client), patch('session_manager.login.verify_file', AsyncMock()):
            await authorize(
                self.settings,
                'user0',
                Account('user0', 11),
                progress,
                prompter=prompter,
                phone='+10000000000',
                code_provider=no_code,
            )
        prompter.assert_awaited_once()
        client.sign_in.assert_awaited_once_with('+10000000000', '11223', phone_code_hash='hash123')

    async def test_export_all_sessions_sends_zip_archive(self):
        from aiogram.methods import SendDocument

        root = Path(self.folder.name)
        (root / 'user0.session').write_bytes(b'session-0')
        (root / 'user0.json').write_text('{"device": "MacBook Pro"}', encoding='utf-8')
        await self.press('Аккаунты')
        self.methods.clear()
        await self.press('Скачать все (.zip)')
        docs = [m for m in self.methods if isinstance(m, SendDocument)]
        self.assertEqual(len(docs), 1)
        self.assertIn('Архив отправлен', self.responses[-1].text)

    async def test_authorize_passes_device_meta_to_verify_file(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from session_manager.login import authorize

        client = AsyncMock()
        client.send_code_request.return_value = SimpleNamespace(phone_code_hash='h')
        client.get_me.return_value = SimpleNamespace(id=999, bot=False, first_name='A', last_name='', username='u', phone='+10000000000', premium=False, photo=None)
        verify_mock = AsyncMock()
        meta = {'device': 'iPad Pro 13-inch', 'sdk': 'iPadOS 18.1', 'app_version': '11.3'}
        with patch('session_manager.login.make_client', return_value=client), patch('session_manager.login.verify_file', verify_mock):
            await authorize(
                self.settings,
                'account-01',
                None,
                AsyncMock(),
                prompter=AsyncMock(side_effect=[{'phone': '+10000000000'}, {'code': '12345'}]),
                meta=meta,
            )
        self.assertEqual(verify_mock.await_args.kwargs['meta']['device'], 'iPad Pro 13-inch')

    async def test_export_session_sends_session_and_json_documents(self):
        from aiogram.methods import SendDocument

        root = Path(self.folder.name)
        (root / 'user0.session').write_bytes(b'session-data')
        (root / 'user0.json').write_text('{"device": "MacBook Pro"}', encoding='utf-8')
        await self.press('Аккаунты')
        await self.press('user0')
        self.methods.clear()
        await self.press('Получить .session')
        docs = [m for m in self.methods if isinstance(m, SendDocument)]
        self.assertEqual(len(docs), 2)
        self.assertIn('отправлены', self.responses[-1].text)
