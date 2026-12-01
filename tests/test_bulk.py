import asyncio
import json
import tempfile
import unittest
import zipfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import Message

from menu_helpers import select, start_menu
from session_manager.accounts import Accounts, DuplicateAccount, OperationError
from session_manager.bot import bot_router
from session_manager.bulk import import_archive, read_archive
from session_manager.config import Account, Settings, SettingsStore
from session_manager.jobs import Outcome
from session_manager.login import authorize


def make_zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)

    def test_reads_pairs_ignores_junk_and_never_uses_member_paths(self):
        archive = make_zip(self.root / 'a.zip', {
            'one.session': b'S1', 'one.json': json.dumps({'id': 5, 'phone': '+1'}).encode(),
            'dir/two.session': b'S2', '__MACOSX/._one.session': b'junk', 'notes.txt': b'x',
            '../evil.session': b'S3',
        })
        entries, extra = read_archive(archive)
        self.assertEqual(extra, 0)
        self.assertEqual(sorted(entry.name for entry in entries), ['evil.session', 'one.session', 'two.session'])
        one = next(entry for entry in entries if entry.name == 'one.session')
        self.assertEqual((one.session, one.user_id, one.meta['phone']), (b'S1', 5, '+1'))

    def test_limit_and_invalid_archives(self):
        archive = make_zip(self.root / 'a.zip', {f'{i}.session': b'x' for i in range(5)})
        entries, extra = read_archive(archive, limit=3)
        self.assertEqual((len(entries), extra), (3, 2))
        (self.root / 'bad.zip').write_bytes(b'not a zip')
        with self.assertRaises(OperationError):
            read_archive(self.root / 'bad.zip')
        with self.assertRaises(OperationError):
            read_archive(make_zip(self.root / 'empty.zip', {'a.txt': b'x'}))

    async def test_import_skips_duplicates_and_reports_each_outcome(self):
        settings = Settings(11, 12, 'a' * 32, {'account-01': Account('account-01', 100)}, self.root, '1:T')
        store = SettingsStore(self.root, {})
        archive = make_zip(self.root / 'a.zip', {
            'a.session': b'A', 'a.json': json.dumps({'id': 100}).encode(),   # already known (by json id)
            'b.session': b'B', 'b.json': json.dumps({'id': 200}).encode(),   # new
            'c.session': b'C',                                               # duplicate found after connecting
            'd.session': b'D',                                               # broken
            'e.session': b'E', 'e.json': json.dumps({'id': 200}).encode(),   # same id as b inside the archive
        })

        async def fake_import(settings_, alias, source, progress, *, expected_id=None, meta=None):
            self.assertTrue(source.is_file())
            data = source.read_bytes()
            if data == b'C':
                raise DuplicateAccount('dup')
            if data == b'D':
                raise OperationError('broken')
            return Account(alias, expected_id)

        counts, records = Counter(), []
        totals = []
        with patch('session_manager.bulk.import_session', fake_import):
            result = await import_archive(
                settings, store, archive, AsyncMock(), counts,
                lambda label, outcome, detail: records.append((label, outcome, detail)),
                lambda: False, totals.append,
            )
        self.assertEqual(totals, [5])
        self.assertEqual(sorted(settings.accounts), ['account-01', 'account-02'])
        self.assertEqual(settings.accounts['account-02'].user_id, 200)
        self.assertEqual((counts[Outcome.SUCCESS], counts[Outcome.SKIPPED], counts[Outcome.ERROR]), (1, 3, 1))
        self.assertIn('добавлено: 1', result)
        self.assertIn('повторов пропущено: 3', result)
        self.assertEqual(len(records), 1)
        self.assertEqual(list(self.root.glob('.arc-*')), [])

    async def test_cancellation_skips_remaining(self):
        settings = Settings(11, 12, 'a' * 32, {}, self.root, '1:T')
        archive = make_zip(self.root / 'a.zip', {'a.session': b'A', 'b.session': b'B'})
        counts = Counter()
        with patch('session_manager.bulk.import_session', AsyncMock()) as importer:
            result = await import_archive(
                settings, SettingsStore(self.root, {}), archive, AsyncMock(), counts,
                lambda *_: None, lambda: True, lambda _n: None,
            )
        importer.assert_not_awaited()
        self.assertEqual(counts[Outcome.SKIPPED], 2)
        self.assertIn('не обработано: 2', result)


class RelogoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_relogin_logs_out_previous_session_and_removes_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = SimpleNamespace(sessions_dir=root, api_id=1, api_hash='a' * 32)
            (root / 'user0.session').write_bytes(b'old-session')
            (root / 'user0.json').write_text(json.dumps({'app_id': 7}), encoding='utf-8')
            client = AsyncMock()
            client.send_code_request.return_value = SimpleNamespace(phone_code_hash='h')
            client.get_me.return_value = SimpleNamespace(
                id=11, bot=False, first_name='T', last_name='', username='t', phone='+1', premium=False, photo=None)
            logout = AsyncMock(return_value='Прежняя сессия завершена на сервере Telegram.')
            notes: list[str] = []
            with patch('session_manager.login.make_client', return_value=client), \
                    patch('session_manager.login.verify_file', AsyncMock()), \
                    patch('session_manager.login.logout_old_session', logout):
                await authorize(
                    settings, 'user0', Account('user0', 11), AsyncMock(), prompter=AsyncMock(),
                    phone='+1', code_provider=AsyncMock(return_value='12345'), notes=notes, retire_old=True,
                )
            logout.assert_awaited_once()
            snapshot, _settings, account, old_meta = logout.await_args.args
            self.assertEqual((account.user_id, old_meta), (11, {'app_id': 7}))
            self.assertEqual(notes, ['Прежняя сессия завершена на сервере Telegram.'])
            self.assertEqual(sorted(path.name for path in root.glob('.old-*')), [])
            self.assertFalse(snapshot.exists())

    async def test_logout_failure_keeps_new_session_and_adds_note(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = SimpleNamespace(sessions_dir=root, api_id=1, api_hash='a' * 32)
            (root / 'user0.session').write_bytes(b'old-session')
            client = AsyncMock()
            client.send_code_request.return_value = SimpleNamespace(phone_code_hash='h')
            client.get_me.return_value = SimpleNamespace(
                id=11, bot=False, first_name='T', last_name='', username='t', phone='+1', premium=False, photo=None)
            notes: list[str] = []
            with patch('session_manager.login.make_client', return_value=client), \
                    patch('session_manager.login.verify_file', AsyncMock()), \
                    patch('session_manager.login.logout_old_session', AsyncMock(side_effect=TimeoutError())):
                account = await authorize(
                    settings, 'user0', Account('user0', 11), AsyncMock(), prompter=AsyncMock(),
                    phone='+1', code_provider=AsyncMock(return_value='12345'), notes=notes, retire_old=True,
                )
            self.assertEqual(account.user_id, 11)
            self.assertIn('не удалось', notes[0])
            client.sign_in.assert_awaited_once()
            self.assertEqual(sorted(path.name for path in root.glob('.old-*')), [])


class BulkMenuTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.settings = Settings(11, 12, 'a' * 32, {f'user{i}': Account(f'user{i}', i + 11) for i in range(3)},
                                 self.root, '123456:FAKE_TOKEN')
        for alias in self.settings.accounts:
            (self.root / f'{alias}.session').write_bytes(b'keep')
        self.store = SettingsStore(self.root, {})
        self.accounts = AsyncMock(spec=Accounts)
        self.sent = 0
        self.screen = None
        self.text = ''
        self.bot = Bot(self.settings.bot_token, session=self.deliver)
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(bot_router(self.settings, self.accounts, self.store))
        await start_menu(self.dispatcher, self.bot)

    async def asyncTearDown(self):
        await self.dispatcher.emit_shutdown()

    async def deliver(self, bot, method, **kwargs):
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, SendMessage):
            self.sent += 1
        self.screen = method
        if getattr(method, 'text', None):
            self.text = method.text
        return Message.model_validate({'message_id': self.sent + 100, 'date': 1,
                                       'chat': {'type': 'private', 'id': 11}}, context={'bot': bot})

    async def press(self, label):
        await self.dispatcher.feed_raw_update(self.bot, {
            'update_id': 2, 'callback_query': {
                'id': 'query', 'from': {'id': 11, 'is_bot': False, 'first_name': 'Test'},
                'data': select(self.screen, label), 'chat_instance': 'chat',
                'message': {'message_id': self.sent + 100, 'date': 1, 'chat': {'id': 11, 'type': 'private'}},
            },
        })
        await asyncio.sleep(0.05)

    async def test_forget_all_needs_confirmation_and_keeps_files(self):
        await self.press('Аккаунты')
        await self.press('Убрать все профили из бота')
        await self.press('Отмена')
        self.assertEqual(len(self.settings.accounts), 3)
        await self.press('Убрать все профили из бота')
        self.assertEqual(len(self.settings.accounts), 3)
        await self.press('Подтвердить')
        self.assertEqual(self.settings.accounts, {})
        self.assertEqual(len(list(self.root.glob('user*.session'))), 3)
        self.assertEqual(SettingsStore(self.root, {}).load().accounts, {})

    async def test_recreate_all_runs_every_account_and_cleans_chats(self):
        self.accounts.account_phone.return_value = '+100'
        self.accounts.latest_code_id.return_value = 0
        self.accounts.wipe_chats.return_value = 'ok'
        auth = AsyncMock(side_effect=lambda settings, alias, expected, *a, **k: Account(alias, expected.user_id, 'N'))
        with patch('session_manager.handlers.authorize', auth):
            await self.press('Аккаунты')
            await self.press('Пересоздать все сессии')
            auth.assert_not_awaited()
            await self.press('Подтвердить')
            for _ in range(40):
                if 'Успешно · 3' in self.text:
                    break
                await asyncio.sleep(0.05)
        self.assertEqual(auth.await_count, 3)
        self.assertEqual(self.accounts.wipe_chats.await_count, 3)
        self.assertIn('Успешно · 3', self.text)
        self.assertEqual(auth.await_args.kwargs['phone'], '+100')

    async def test_recreate_all_continues_after_error(self):
        self.accounts.account_phone.return_value = '+100'
        self.accounts.latest_code_id.return_value = 0
        self.accounts.wipe_chats.return_value = 'ok'

        async def flaky(settings, alias, expected, *a, **k):
            if alias == 'user1':
                raise OperationError('нужен ввод')
            return Account(alias, expected.user_id)

        with patch('session_manager.handlers.authorize', AsyncMock(side_effect=flaky)):
            await self.press('Аккаунты')
            await self.press('Пересоздать все сессии')
            await self.press('Подтвердить')
            for _ in range(40):
                if 'Ошибки · 1' in self.text:
                    break
                await asyncio.sleep(0.05)
        self.assertIn('Успешно · 2', self.text)
        self.assertIn('Ошибки · 1', self.text)
        self.assertEqual(self.accounts.wipe_chats.await_count, 2)


if __name__ == '__main__':
    unittest.main()
