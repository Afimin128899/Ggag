from aiogram import Bot, Dispatcher
from aiogram.methods import TelegramMethod


async def start_menu(dispatcher: Dispatcher, bot: Bot) -> None:
    await dispatcher.feed_raw_update(bot, {
        'update_id': 1, 'message': {
            'message_id': 22, 'date': 1, 'chat': {'id': 11, 'type': 'private'},
            'from': {'id': 11, 'is_bot': False, 'first_name': 'Test'}, 'text': '/start',
            'entities': [{'type': 'bot_command', 'offset': 0, 'length': 6}],
        },
    })


def select(method: TelegramMethod, text: str) -> str:
    return next(button.callback_data for row in method.reply_markup.inline_keyboard
                for button in row if button.text == text)
