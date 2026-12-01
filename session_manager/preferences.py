"""Persistent user preferences for bot behavior and interface."""
import json
from dataclasses import dataclass

from .database import Database


@dataclass(frozen=True)
class PreferenceSpec:
    key: str
    title: str
    button_label: str
    summary: str
    explanation: str
    default: bool = True


PREFERENCE_SPECS: tuple[PreferenceSpec, ...] = (
    PreferenceSpec(
        key='confirm_actions',
        title='Подтверждение операций',
        button_label='Подтверждение',
        summary='Запрашивать подтверждение перед удалением данных и изменением сессий.',
        explanation=(
            'Когда включено, перед завершением сеанса, удалением сообщения из «Избранного», '
            'повторным входом или удалением профиля открывается экран подтверждения (действует 5 минут). '
            'Отключение ускоряет массовую очистку, но повышает риск случайного действия.'
        ),
        default=True,
    ),
    PreferenceSpec(
        key='detailed_errors',
        title='Подробности ошибок',
        button_label='Детали ошибок',
        summary='Добавлять технический тип ошибки в журнал и отчёты.',
        explanation=(
            'Когда включено, в «Статистике и отчётах» рядом с понятным описанием причины '
            'отображается внутренний тип исключения (например, FloodWaitError или TimeoutError). '
            'Полезно для диагностики сбоев.'
        ),
        default=True,
    ),
    PreferenceSpec(
        key='protect_content',
        title='Защита сообщений',
        button_label='Защита меню',
        summary='Запрещать пересылку и копирование сообщений меню бота.',
        explanation=(
            'Включает параметр Telegram protect_content при отправке новых сообщений меню. '
            'Защищает список профилей и отчёты от случайной пересылки. Применяется к новым сообщениям.'
        ),
        default=True,
    ),
    PreferenceSpec(
        key='live_progress',
        title='Живой прогресс',
        button_label='Живой прогресс',
        summary='Обновлять индикатор выполнения на каждом шаге операции.',
        explanation=(
            'Когда включено, шкала прогресса обновляется по мере обработки каждого аккаунта. '
            'При большом количестве профилей отключение снижает число запросов к Telegram API и риск FloodWait.'
        ),
        default=True,
    ),
)

SPECS_BY_KEY: dict[str, PreferenceSpec] = {spec.key: spec for spec in PREFERENCE_SPECS}


class Preferences:
    """Stores boolean bot settings in SQLite and persists every change immediately."""

    STORAGE_KEY = 'preferences'

    def __init__(self, database: Database | None = None) -> None:
        self.database = database
        self._values: dict[str, bool] = {spec.key: spec.default for spec in PREFERENCE_SPECS}
        self.load()

    def load(self) -> None:
        if not self.database:
            return
        raw = self.database.get(self.STORAGE_KEY, '')
        if not raw:
            return
        try:
            parsed = json.loads(raw)
        except ValueError:
            return
        if not isinstance(parsed, dict):
            return
        for key, spec in SPECS_BY_KEY.items():
            if key in parsed and isinstance(parsed[key], bool):
                self._values[key] = parsed[key]

    def save(self) -> None:
        if self.database:
            self.database.set(self.STORAGE_KEY, json.dumps(self._values, ensure_ascii=False))

    def get(self, key: str) -> bool:
        return self._values[key]

    def toggle(self, key: str) -> bool:
        if key not in SPECS_BY_KEY:
            raise KeyError(key)
        new_value = not self._values[key]
        self._values[key] = new_value
        self.save()
        return new_value

    def reset(self) -> None:
        self._values = {spec.key: spec.default for spec in PREFERENCE_SPECS}
        self.save()

    def is_default(self) -> bool:
        return all(self._values[spec.key] == spec.default for spec in PREFERENCE_SPECS)

    @staticmethod
    def indicator(enabled: bool) -> str:
        return '🟢 Включено' if enabled else '🔴 Выключено'

    def button_text(self, key: str) -> str:
        spec = SPECS_BY_KEY[key]
        return f'{spec.button_label} · {self.indicator(self._values[key])}'

    def status_toast(self, key: str) -> str:
        spec = SPECS_BY_KEY[key]
        return f'{spec.title}: {self.indicator(self._values[key])}'

    def describe_all(self) -> str:
        lines = [
            '<b>Настройки бота</b>',
            'Управляйте поведением интерфейса и операций. Переключение кнопок ниже обновляет параметры мгновенно без перезагрузки экрана.',
        ]
        for spec in PREFERENCE_SPECS:
            default_label = self.indicator(spec.default)
            lines.append(
                f'\n<b>• {spec.title}</b>\n'
                f'{spec.summary}\n'
                f'<i>Как работает:</i> {spec.explanation}\n'
                f'<i>По умолчанию:</i> {default_label}'
            )
        lines.append('\n<i>Текущее состояние каждого параметра отображается прямо на кнопках ниже.</i>')
        return '\n'.join(lines)
