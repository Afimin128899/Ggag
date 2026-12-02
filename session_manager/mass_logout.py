"""Массовое завершение чужих сессий у всех аккаунтов (кроме текущей сессии бота)."""
import asyncio
from collections.abc import Callable

from telethon import errors, functions

LOGOUT_WORKERS = 3  # параллельно 3 аккаунта; после проверки стабильности можно 5

def _err_text(error: Exception) -> str:
    if isinstance(error, errors.FreshResetAuthorisationForbiddenError):
        secs = getattr(error, 'needs_action_for', None) or 86400
        return f'сессия свежее 24ч, повторить через ~{secs // 60} мин'
    return str(error)

async def logout_other_sessions(client) -> int:
    """Завершает все сессии аккаунта, кроме текущей. Возвращает число завершённых."""
    result = await client(functions.account.GetAuthorizationsRequest())
    done = 0
    for auth in result.authorizations:
        if auth.current:
            continue  # свою сессию не трогаем
        try:
            confirmed = await client(
                functions.account.ResetAuthorizationRequest(hash=auth.hash)
            )
        except errors.HashInvalidError:
            continue  # устройство уже само отвалилось
        if confirmed:
            done += 1
            await asyncio.sleep(1)  # пауза против FloodWait внутри аккаунта
    return done

async def logout_all_accounts(
    accounts,
    progress: Callable[[str], None],
    should_stop: Callable[[], bool] = lambda: False,
) -> str:
    items = list(accounts.settings.accounts.items())
    if not items:
        return 'Нет аккаунтов.'

    total = len(items)
    stats = {'done': 0, 'ok': 0, 'failed': 0}
    failures: list[str] = []
    sem = asyncio.Semaphore(LOGOUT_WORKERS)

    async def run_one(alias: str) -> None:
        async with sem:
            if should_stop():
                return
            stats['done'] += 1
            await progress(f'Сброс сессий: {stats["done"]}/{total} · {alias}')
            try:
                client = accounts.client(alias)
                count = await logout_other_sessions(client)
                stats['ok'] += 1
            except Exception as error:
                stats['failed'] += 1
                failures.append(f'• {alias}: {_err_text(error)}')

    await asyncio.gather(*(run_one(alias) for alias, _ in items))

    lines = [f'Готово: {stats["ok"]}/{total} — чужие сессии завершены (своя осталась).']
    if stats['failed']:
        lines.append(f'Не удалось: {stats["failed"]}')
        lines.extend(failures)
    return '\n'.join(lines)
