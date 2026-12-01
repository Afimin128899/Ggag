"""Device presets for Telegram client login emulation."""
import random
from dataclasses import dataclass

LANGUAGE_PAIRS: tuple[tuple[str, str], ...] = (
    ('en', 'en'),
    ('ru', 'ru'),
    ('uk', 'uk'),
    ('de', 'de'),
    ('es', 'es'),
    ('fr', 'fr'),
    ('pl', 'pl'),
    ('tr', 'tr'),
    ('it', 'it'),
    ('pt-br', 'pt'),
)


@dataclass(frozen=True)
class DevicePreset:
    key: str
    category: str
    label: str
    device: str
    sdk: str
    app_version: str
    lang_pack: str

    def to_meta(self, *, randomize_lang: bool = True) -> dict:
        lang_code, sys_lang = random.choice(LANGUAGE_PAIRS) if randomize_lang else ('en', 'en')
        return {
            'device': self.device,
            'sdk': self.sdk,
            'app_version': self.app_version,
            'system_lang_pack': sys_lang,
            'system_lang_code': sys_lang,
            'lang_pack': self.lang_pack,
            'lang_code': lang_code,
        }

    def summary(self) -> str:
        return f'{self.device} · {self.sdk} · v{self.app_version} ({self.lang_pack})'


DEVICE_PRESETS: tuple[DevicePreset, ...] = (
    # Ноутбуки и ПК
    DevicePreset('macbook_m3', '💻 Ноутбуки и ПК', 'MacBook Pro M3', 'MacBook Pro', 'macOS 14.5', '5.5.0', 'macos'),
    DevicePreset('thinkpad_x1', '💻 Ноутбуки и ПК', 'Lenovo ThinkPad X1', 'Lenovo ThinkPad X1', 'Windows 11 Pro', '5.4.0 x64', 'tdesktop'),
    DevicePreset('asus_rog', '💻 Ноутбуки и ПК', 'ASUS ROG Zephyrus', 'ASUS ROG Zephyrus G16', 'Windows 11 Home', '5.4.0 x64', 'tdesktop'),
    DevicePreset('dell_xps', '💻 Ноутбуки и ПК', 'Dell XPS 15', 'Dell XPS 15 9530', 'Windows 11 Pro', '5.5.0 x64', 'tdesktop'),
    DevicePreset('ubuntu_pc', '💻 Ноутбуки и ПК', 'Ubuntu Desktop', 'PC 64bit', 'Ubuntu 24.04', '5.4.1 x64', 'tdesktop'),
    # iPhone и iPad
    DevicePreset('iphone_16_pro_max', '📱 Apple iOS', 'iPhone 16 Pro Max', 'iPhone 16 Pro Max', 'iOS 18.1', '11.3', 'ios'),
    DevicePreset('iphone_15_pro', '📱 Apple iOS', 'iPhone 15 Pro', 'iPhone 15 Pro', 'iOS 17.6', '11.2', 'ios'),
    DevicePreset('iphone_14', '📱 Apple iOS', 'iPhone 14', 'iPhone 14', 'iOS 17.5', '11.1', 'ios'),
    DevicePreset('ipad_pro_m4', '📱 Apple iOS', 'iPad Pro M4', 'iPad Pro 13-inch', 'iPadOS 18.1', '11.3', 'ios'),
    # Android
    DevicePreset('galaxy_s24_ultra', '🤖 Android', 'Samsung Galaxy S24 Ultra', 'Samsung SM-S928B', 'SDK 34', '11.2.2', 'android'),
    DevicePreset('pixel_9_pro', '🤖 Android', 'Google Pixel 9 Pro', 'Google Pixel 9 Pro', 'SDK 35', '11.2.2', 'android'),
    DevicePreset('xiaomi_14_pro', '🤖 Android', 'Xiaomi 14 Pro', 'Xiaomi 23116PN5BC', 'SDK 34', '11.2.0', 'android'),
    DevicePreset('oneplus_12', '🤖 Android', 'OnePlus 12', 'OnePlus CPH2581', 'SDK 34', '11.2.0', 'android'),
)

PRESETS_BY_KEY: dict[str, DevicePreset] = {preset.key: preset for preset in DEVICE_PRESETS}


def resolve_device_preset(key: str) -> DevicePreset:
    if key in PRESETS_BY_KEY:
        return PRESETS_BY_KEY[key]
    return random.choice(DEVICE_PRESETS)


def preset_display_name(key: str) -> str:
    if key in PRESETS_BY_KEY:
        return PRESETS_BY_KEY[key].label
    return 'Случайное устройство'
