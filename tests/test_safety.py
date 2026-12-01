import asyncio
import tempfile
from menu_helpers import select, start_menu
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from telethon import errors

from session_manager.accounts import Accounts, Item, OperationError, error_message
from session_manager.bot import Actions, Confirmations, bot_router
from session_manager.config import Account
from session_manager.login import replace_session

PROJECT = Path(__file__).resolve().parent.parent


class ConfirmationTests(unittest.TestCase):
    def test_confirmation_is_bound_to_owner_and_message_and_consumed_once(self):
        pending = Confirmations()
        token = pending.issue(11, 22, Actions.DELETE_SAVED, 'personal', 9)
        self.assertIsNone(pending.take(token, 12, 22))
        self.assertIsNone(pending.take(token, 11, 23))
        self.assertEqual(pending.take(token, 11, 22), (Actions.DELETE_SAVED, 'personal', 9))
        self.assertIsNone(pending.take(token, 11, 22))

    @patch('session_manager.handlers.monotonic', side_effect=[0, 301])
    def test_confirmation_expires(self, _clock):
        pending = Confirmations()
        token = pending.issue(11, 22, Actions.RESET_DEVICE, 'personal', 9)
        self.assertIsNone(pending.take(token, 11, 22))


class AccountTests(unittest.IsolatedAsyncioTestCase):
    def test_recent_session_and_flood_wait_errors_are_sanitized(self):
        recent = errors.FreshResetAuthorisationForbiddenError(request=None)
        flood = errors.FloodWaitError(request=None, capture=42)
        self.assertIn('Операция пропущена', error_message(recent))
        self.assertIn('42 с', error_message(flood))

    async def test_wrong_account_blocks_actions(self):
        account = Account('personal', 11)
        client = AsyncMock()
        client.get_me.return_value = SimpleNamespace(id=12, bot=False)
        with self.assertRaises(OperationError):
            await Accounts.verify_identity(client, account)

    async def test_bulk_check_continues_after_bad_account(self):
        settings = SimpleNamespace(accounts={'first': Account('first', 11), 'second': Account('second', 22)})
        accounts = Accounts(settings)

        @asynccontextmanager
        async def connect(alias):
            if alias == 'first':
                raise OperationError('Сессия повреждена.')
            yield object()

        with patch.object(accounts, 'authorized', connect):
            results = [result async for result in accounts.check_all()]
        self.assertEqual(results, [('first', 'Сессия повреждена.'), ('second', 'Авторизован.')])

    async def test_failed_verification_preserves_original(self):
        with tempfile.TemporaryDirectory(dir=PROJECT) as directory:
            target = Path(directory) / 'personal.session'
            target.write_bytes(b'original')
            target.chmod(0o600)

            async def reject(staged):
                staged.write_bytes(b'unverified')
                raise OperationError('Проверка не пройдена.')

            with self.assertRaises(OperationError):
                await replace_session(target, reject)
            self.assertEqual(target.read_bytes(), b'original')
            self.assertEqual(list(Path(directory).iterdir()), [target])

    async def test_atomic_replacement_after_verification(self):
        with tempfile.TemporaryDirectory(dir=PROJECT) as directory:
            target = Path(directory) / 'personal.session'
            target.write_bytes(b'original')
            target.chmod(0o600)

            async def verify(staged):
                self.assertEqual(target.read_bytes(), b'original')
                staged.write_bytes(b'verified')
                staged.chmod(0o600)

            await replace_session(target, verify)
            self.assertEqual(target.read_bytes(), b'verified')


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_private_owner_can_select_and_confirm_removal(self):
        session = AsyncMock(return_value=True)
        bot = Bot('123456:FAKE_TOKEN', session=session)
        accounts = AsyncMock()
        accounts.saved.return_value = ([Item(9, 'message 9')], None)
        dispatcher = Dispatcher()
        settings = SimpleNamespace(owner_id=11, accounts={'personal': Account('personal', 11)})
        dispatcher.include_router(bot_router(settings, accounts, Mock()))
        self.addAsyncCleanup(dispatcher.emit_shutdown)

        async def callback(data, user_id=11, chat_type='private'):
            session.reset_mock()
            await dispatcher.feed_raw_update(bot, {
                'update_id': 1,
                'callback_query': {
                    'id': 'callback',
                    'from': {'id': user_id, 'is_bot': False, 'first_name': 'Test'},
                    'chat_instance': 'chat',
                    'message': {
                        'message_id': 22,
                        'date': 1,
                        'chat': {'id': 11, 'type': chat_type},
                    },
                    'data': data,
                },
            })
            await asyncio.sleep(0)
            return [call.args[1] for call in session.await_args_list]

        denied = await callback('saved:personal:0', user_id=12)
        self.assertEqual(len(denied), 1)
        self.assertIsInstance(denied[0], AnswerCallbackQuery)
        self.assertTrue(denied[0].show_alert)
        await callback('saved:personal:0', chat_type='group')
        accounts.saved.assert_not_awaited()

        await start_menu(dispatcher, bot)
        screen = session.await_args_list[-1].args[1]
        for label in ('Аккаунты', 'personal', 'Очистить «Избранное»'):
            screen = (await callback(select(screen, label)))[-1]
        listing = screen
        self.assertIsInstance(listing, EditMessageText)
        pick = listing.reply_markup.inline_keyboard[0][0].callback_data
        confirmation = (await callback(pick))[-1]
        self.assertIsInstance(confirmation, EditMessageText)
        confirm = confirmation.reply_markup.inline_keyboard[0][0].callback_data
        accounts.delete_saved.assert_not_awaited()
        await callback(confirm, user_id=12)
        accounts.delete_saved.assert_not_awaited()
        await callback(confirm)
        await callback(confirm)
        accounts.delete_saved.assert_awaited_once_with('personal', 9)
