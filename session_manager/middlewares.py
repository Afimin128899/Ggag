from aiogram.types import CallbackQuery, Message


def owner_message(query: CallbackQuery, owner) -> bool:
    message = query.message
    if not isinstance(message, Message) or message.chat.type != 'private':
        return False
    uid = query.from_user.id
    if message.chat.id != uid:
        return False
    if isinstance(owner, int):
        return uid == owner
    return uid == owner.owner_id or uid in getattr(owner, 'admin_ids', ())
