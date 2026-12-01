from html import escape
import re

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from secrets import token_urlsafe

from .keyboards import ICONS, button


class Appearance:
    button = staticmethod(button)

    def __init__(self) -> None:
        self.premium = True
        self.message_id = 0
        self.actions: dict[str, str] = {}
        self.layout = None
        self.content = None
        self.markup = None

    @staticmethod
    def _build_markup(rows: list, tokens: dict[str, str], premium: bool) -> InlineKeyboardMarkup:
        buttons = []
        for row in rows:
            plain = []
            for btn in row:
                if not premium and btn.icon_custom_emoji_id:
                    fallback = next(symbol for symbol, identifier in ICONS.values() if identifier == btn.icon_custom_emoji_id)
                    btn = btn.model_copy(update={'text': f'{fallback} {btn.text}', 'icon_custom_emoji_id': None})
                plain.append(btn.model_copy(update={'callback_data': tokens[btn.callback_data]}))
            buttons.append(plain)
        return InlineKeyboardMarkup(inline_keyboard=buttons)

    async def show(
        self,
        message: Message,
        text: str,
        rows: list,
        *,
        new: bool = False,
        icon: str | None = None,
        raw_html: bool = False,
        protect_content: bool = True,
    ):
        layout = tuple(tuple(b.callback_data for b in row) for row in rows)
        actions = self.actions
        if layout != self.layout or new:
            revision = token_urlsafe(8)
            actions = {f'{revision}.{i}': data for i, data in enumerate(b for row in layout for b in row)}
        tokens = {data: token for token, data in actions.items()}

        async def render(premium: bool):
            content = text if raw_html else escape(text)
            if not premium:
                content = re.sub(r'<tg-emoji[^>]*>([^<]+)</tg-emoji>', r'\1', content)
            if icon:
                fallback, emoji_id = ICONS[icon]
                prefix = f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>' if premium else fallback
                content = f'{prefix} {content}'
            markup = self._build_markup(rows, tokens, premium)
            same = self.message_id == getattr(message, 'message_id', None)
            try:
                if new:
                    result = await message.answer(content, parse_mode='HTML', reply_markup=markup, protect_content=protect_content)
                elif same and self.content == content:
                    result = (message if self.markup == markup else await message.edit_reply_markup(reply_markup=markup))
                else:
                    result = await message.edit_text(content, parse_mode='HTML', reply_markup=markup)
            except TelegramBadRequest as error:
                detail = error.message.lower()
                if 'message is not modified' in detail:
                    result = message
                elif not new and ('message to edit not found' in detail or "message can't be edited" in detail):
                    result = await message.answer(content, parse_mode='HTML', reply_markup=markup, protect_content=protect_content)
                else:
                    raise
            self.actions, self.layout = actions, layout
            self.content, self.markup = content, markup
            self.message_id = getattr(result, 'message_id', getattr(message, 'message_id', 0))
            return result if isinstance(result, Message) else message

        try:
            return await render(self.premium)
        except TelegramBadRequest as error:
            if not self.premium or not any(marker in error.message.lower() for marker in ('emoji', 'button_type_invalid', 'button type')):
                raise
            self.premium = False
            return await render(False)

    async def update_markup(self, message: Message, rows: list) -> Message:
        """Update only the inline keyboard via edit_message_reply_markup without touching message text."""
        layout = tuple(tuple(b.callback_data for b in row) for row in rows)
        actions = self.actions
        if layout != self.layout:
            revision = token_urlsafe(8)
            actions = {f'{revision}.{i}': data for i, data in enumerate(b for row in layout for b in row)}
        tokens = {data: token for token, data in actions.items()}

        async def render(premium: bool) -> Message:
            markup = self._build_markup(rows, tokens, premium)
            if self.markup == markup:
                return message
            try:
                result = await message.edit_reply_markup(reply_markup=markup)
            except TelegramBadRequest as error:
                if 'message is not modified' in error.message.lower():
                    result = message
                else:
                    raise
            self.actions, self.layout, self.markup = actions, layout, markup
            self.message_id = getattr(result, 'message_id', getattr(message, 'message_id', 0))
            return result if isinstance(result, Message) else message

        try:
            return await render(self.premium)
        except TelegramBadRequest as error:
            if not self.premium or not any(marker in error.message.lower() for marker in ('emoji', 'button_type_invalid', 'button type')):
                raise
            self.premium = False
            return await render(False)
