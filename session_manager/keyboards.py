from aiogram.types import InlineKeyboardButton

# Telegram iOS Icons from emoji.wivvi.net/llms.txt. Values are (Unicode fallback, custom ID).
ICONS = {
    'home': ('🤖', '6030400221232501136'),
    'profiles': ('👥', '6032609071373226027'),
    'add': ('➕', '6033108709213736873'),
    'import': ('📁', '6037475557082403885'),
    'export': ('⬇️', '6039802767931871481'),
    'settings': ('⚙️', '5904258298764334001'),
    'connection': ('🌐', '5776233299424843260'),
    'check_all': ('🗂', '5766994197705921104'),
    'status': ('👤', '5891207662678317861'),
    'devices': ('🖥', '5942734685976138521'),
    'saved': ('⭐️', '6030425896546996257'),
    'login': ('🔒', '6037249452824072506'),
    'unlock': ('🔓', '6037496202990194718'),
    'run': ('🔁', '6030657343744644592'),
    'reports': ('📊', '5936143551854285132'),
    'forget': ('🗑', '6039522349517115015'),
    'stop': ('❌', '5774077015388852135'),
    'confirm': ('✅', '5774022692642492953'),
    'back': ('⬅️', '5960671702059848143'),
    'next': ('➡️', '6037622221625626773'),
    'prefs': ('🎛', '5776424837786374634'),
    'prefs_reset': ('🔁', '6030657343744644592'),
    'admins': ('🛡', '6030445631921721471'),
    'add_admin': ('➕', '6033108709213736873'),
    'del_admin': ('🗑', '6039522349517115015'),
    'warn': ('❗️', '6030563507299160824'),
    'info': ('ℹ', '6028435952299413210'),
    'clock': ('🕓', '5775896410780079073'),
    'idea': ('💡', '5891120964468480450'),
    'shield': ('🛡', '6030445631921721471'),
    'phone': ('📞', '6039605143601680423'),
    'random': ('🔁', '6030657343744644592'),
}


def tg_emoji(key: str) -> str:
    fallback, emoji_id = ICONS[key]
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def button(text: str, payload: str, icon: str | None = None) -> InlineKeyboardButton:
    if not 0 < len(payload.encode()) <= 64:
        raise ValueError("Недопустимая длина callback_data")
    key = icon or payload.partition(':')[0]
    emoji = ICONS.get(key)
    return InlineKeyboardButton(text=text, callback_data=payload, icon_custom_emoji_id=emoji[1] if emoji else None)

