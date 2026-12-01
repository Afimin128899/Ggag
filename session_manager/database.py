"""Durable local UI state. Each bot and owner uses a separate database."""
import sqlite3
from pathlib import Path


class Database:
    def __init__(self, path: Path | None) -> None:
        if path and path.is_symlink():
            raise ValueError('Недопустимый путь к базе интерфейса.')
        self.connection = sqlite3.connect(path or ':memory:')
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY, action TEXT, outcome TEXT, detail TEXT, time TEXT);
            CREATE TABLE IF NOT EXISTS totals (outcome TEXT PRIMARY KEY, count INTEGER NOT NULL);
        """)

    def get(self, key: str, default: str = '') -> str:
        row = self.connection.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value: str) -> None:
        with self.connection:
            self.connection.execute('INSERT OR REPLACE INTO state VALUES (?,?)', (key, value))
