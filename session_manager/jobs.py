from collections import Counter, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum

from .database import Database


class Outcome(Enum):
    SUCCESS = 'Успешно'
    SKIPPED = 'Пропущено'
    ERROR = 'Ошибки'


@dataclass(frozen=True)
class Entry:
    action: str
    outcome: Outcome
    detail: str
    time: datetime


class Reports:
    def __init__(self, database: Database | None = None) -> None:
        self.database = database
        self.entries: deque[Entry] = deque(maxlen=100)
        self.totals: Counter[Outcome] = Counter()

        if database:
            for action, outcome, detail, time in database.connection.execute(
                'SELECT action,outcome,detail,time FROM reports ORDER BY id DESC LIMIT 100'
            ):
                self.entries.append(Entry(action, Outcome(outcome), detail, datetime.fromisoformat(time)))
            for outcome, count in database.connection.execute('SELECT outcome,count FROM totals'):
                self.totals[Outcome(outcome)] = count

    def record(self, action: str, outcome: Outcome, detail: str, *, finish: bool = False) -> None:
        now = datetime.now(UTC)
        if self.database:
            with self.database.connection as db:
                if finish:
                    db.execute("DELETE FROM state WHERE key='operation'")
                db.execute('INSERT INTO reports(action,outcome,detail,time) VALUES (?,?,?,?)',
                           (action, outcome.value, detail, now.isoformat()))
                db.execute('DELETE FROM reports WHERE id <= (SELECT MAX(id)-100 FROM reports)')
                db.execute('INSERT INTO totals VALUES (?,1) ON CONFLICT(outcome) DO UPDATE SET count=count+1',
                           (outcome.value,))
        self.totals[outcome] += 1
        self.entries.appendleft(Entry(action, outcome, detail, now))


def summary(counts: Counter[Outcome]) -> str:
    return '\n'.join(f'{outcome.value} · {counts[outcome]}' for outcome in Outcome)
