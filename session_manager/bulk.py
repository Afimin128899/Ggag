"""Bulk import of .session/.json pairs from a ZIP archive."""

import asyncio
import json
import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from telethon import errors

from .accounts import DuplicateAccount, OperationError, error_message, is_skipped
from .config import Settings, SettingsStore
from .jobs import Outcome
from .login import Progress, import_session
from .services import next_alias

MAX_ACCOUNTS = 200
MAX_MEMBERS = 5000
MAX_SESSION_BYTES = 16 * 1024 * 1024
MAX_JSON_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 400 * 1024 * 1024


@dataclass(frozen=True)
class ArchiveEntry:
    name: str
    session: bytes
    meta: dict | None
    user_id: int | None


def _positive_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def parse_meta(raw: bytes) -> tuple[dict | None, int | None]:
    try:
        data = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    return data, _positive_int(data.get('user_id')) or _positive_int(data.get('id'))


def _read_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    with archive.open(info) as member:
        data = member.read(limit + 1)
    if len(data) > limit:
        raise OperationError(f'Файл «{info.filename[:60]}» в архиве слишком большой.')
    return data


def read_archive(path: Path, limit: int = MAX_ACCOUNTS) -> tuple[list[ArchiveEntry], int]:
    """Return up to `limit` session entries and how many more were found beyond the limit."""
    if not zipfile.is_zipfile(path):
        raise OperationError('Это не ZIP-архив. Упакуйте файлы .session и .json в .zip.')
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise OperationError('Архив повреждён и не открывается.') from None
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_MEMBERS:
            raise OperationError('В архиве слишком много файлов.')
        sessions: dict[tuple[str, str], zipfile.ZipInfo] = {}
        jsons: dict[tuple[str, str], zipfile.ZipInfo] = {}
        total = 0
        for info in infos:
            if info.is_dir():
                continue
            parts = [part for part in PurePosixPath(info.filename.replace('\\', '/')).parts if part not in ('/', '')]
            if not parts or '__MACOSX' in parts or parts[-1].startswith('._'):
                continue
            name = parts[-1]
            lower = name.lower()
            key = ('/'.join(parts[:-1]).lower(), PurePosixPath(lower).stem)
            if lower.endswith('.session'):
                target = sessions
            elif lower.endswith('.json'):
                target = jsons
            else:
                continue
            if info.flag_bits & 0x1:
                raise OperationError('Архив защищён паролем. Загрузите архив без пароля.')
            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                raise OperationError('Архив слишком большой после распаковки.')
            target.setdefault(key, info)
        if not sessions:
            raise OperationError('В архиве нет файлов .session.')
        ordered = sorted(sessions.items(), key=lambda item: item[0])
        entries = []
        for key, info in ordered[:limit]:
            session = _read_member(archive, info, MAX_SESSION_BYTES)
            meta = user_id = None
            json_info = jsons.get(key)
            if json_info is not None:
                meta, user_id = parse_meta(_read_member(archive, json_info, MAX_JSON_BYTES))
            entries.append(ArchiveEntry(PurePosixPath(info.filename.replace('\\', '/')).name, session, meta, user_id))
        return entries, max(0, len(ordered) - limit)


async def import_archive(
    settings: Settings,
    store: SettingsStore,
    archive: Path,
    progress: Progress,
    counts: Counter,
    record: Callable[[str, Outcome, str], None],
    should_stop: Callable[[], bool],
    set_total: Callable[[int], None],
) -> str:
    await progress('Читаю архив…')
    entries, extra = await asyncio.to_thread(read_archive, archive)
    set_total(len(entries))
    added = duplicates = failed = unprocessed = 0
    notice = ''
    known = {profile.user_id for profile in settings.accounts.values()}
    with TemporaryDirectory(prefix='.arc-', dir=settings.sessions_dir) as directory:
        for index, entry in enumerate(entries, 1):
            label = f'Импорт из архива · {entry.name[:40]}'
            if should_stop() or notice:
                counts[Outcome.SKIPPED] += 1
                unprocessed += 1
                continue
            await progress(f'{index} из {len(entries)} · {entry.name[:40]}')
            if entry.user_id is not None and entry.user_id in known:
                counts[Outcome.SKIPPED] += 1
                duplicates += 1
                continue
            source = Path(directory) / 'incoming.session'
            alias = ''
            try:
                source.write_bytes(entry.session)
                alias = next_alias(settings)
                account = await import_session(
                    settings, alias, source, progress, expected_id=entry.user_id, meta=entry.meta,
                )
                try:
                    store.profiles(settings, {**settings.accounts, alias: account})
                except Exception:
                    settings.sessions_dir.joinpath(f'{alias}.session').unlink(missing_ok=True)
                    settings.sessions_dir.joinpath(f'{alias}.json').unlink(missing_ok=True)
                    raise
            except DuplicateAccount:
                counts[Outcome.SKIPPED] += 1
                duplicates += 1
            except (errors.FloodWaitError, errors.FloodPremiumWaitError) as error:
                counts[Outcome.SKIPPED] += 1
                unprocessed += 1
                notice = f' Остановлено: Telegram ограничил запросы на {error.seconds} с.'
                record(label, Outcome.SKIPPED, error_message(error))
            except Exception as error:
                outcome = Outcome.SKIPPED if is_skipped(error) else Outcome.ERROR
                counts[outcome] += 1
                failed += 1
                record(label, outcome, error_message(error))
            else:
                counts[Outcome.SUCCESS] += 1
                added += 1
                known.add(account.user_id)
            finally:
                source.unlink(missing_ok=True)
    parts = [f'добавлено: {added}', f'повторов пропущено: {duplicates}', f'ошибок: {failed}']
    if unprocessed:
        parts.append(f'не обработано: {unprocessed}')
    if extra:
        parts.append(f'сверх лимита {MAX_ACCOUNTS}: {extra}')
    return 'Архив обработан · ' + ', '.join(parts) + '.' + notice
