"""Кнопка «Завершить все сессии» — отдельный роутер, включается в диспетчер."""
import asyncio

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from .mass_logout import LOGOUT_WORKERS, logout_all_accounts

router = Router()
BUSY = False  # защита от повторного запуска

@router.callback_query(F.data == 'logoutask:all')
async def ask_confirm(call: CallbackQuery):
    await call.message.edit_text(
        f'Завершить все ЧУЖИЕ сессии у всех аккаунтов?\n'
        f'(текущая сессия каждого аккаунта останется, параллельно ×{LOGOUT_WORKERS})',
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton('✅ Да, завершить', callback_data='logout:all'),
            InlineKeyboardButton('❌ Отмена', callback_data='logout:no'),
        ]]),
    )

@router.callback_query(F.data == 'logout:no')
async def cancel(call: CallbackQuery):
    await call.message.delete_reply_markup()

@router.callback_query(F.data == 'logout:all')
async def start_logout(call: CallbackQuery, **kwargs):
    global BUSY
    accounts = kwargs.get('accounts')  # подставь, как боты получает Accounts в твоём коде
    if accounts is None:
        await call.answer('Нет доступа к менеджеру аккаунтов.', show_alert=True)
        return
    if BUSY:
        await call.answer('Уже выполняется.', show_alert=True)
        return
    BUSY = True
    chat_id = call.message.chat.id
    await call.message.edit_text('Начинаю сброс сессий…')

    async def job():
        global BUSY
        try:
            from aiogram import Bot
            bot: Bot = call.bot
            result = await logout_all_accounts(
                accounts,
                progress=lambda text: asyncio.create_task(
                    bot.send_message(chat_id, text)
                ),
            )
            await bot.send_message(chat_id, result)
        finally:
            BUSY = False

    asyncio.create_task(job())
    await call.answer('Запущено')

# Добавление кнопки: вызови из своего модуля меню, где строится клавиатура:
# from .logout_handlers import add_logout_button
def build_inline_kb(base_kb=None):
    buttons = [[InlineKeyboardButton(
        '🚪 Завершить все сессии', callback_data='logoutask:all')]]
    return base_kb  # кнопки внедряются в твоё меню — одна строка ниже в инструкции
