from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Any, AsyncIterator

import aiosqlite

from cinight.config import utc_now_iso


MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


class DictRow(tuple):
    __slots__ = ("_keys",)

    def __new__(cls, keys: tuple[str, ...], values: tuple[Any, ...]):
        obj = super().__new__(cls, values)
        obj._keys = keys
        return obj

    def keys(self) -> tuple[str, ...]:
        return self._keys

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            try:
                return super().__getitem__(self._keys.index(key))
            except ValueError as exc:
                raise KeyError(key) from exc
        return super().__getitem__(key)


def _row_factory(cursor: sqlite3.Cursor, row: tuple[Any, ...]) -> DictRow:
    keys = tuple(col[0] for col in cursor.description)
    return DictRow(keys, row)


class Database:
    def __init__(self, db_path: str, backup_dir: str) -> None:
        self.db_path = Path(db_path)
        self.backup_dir = Path(backup_dir)

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[aiosqlite.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self.db_path), timeout=10.0)
        try:
            conn.row_factory = _row_factory
            await conn.execute("PRAGMA foreign_keys = ON;")
            await conn.execute("PRAGMA busy_timeout = 5000;")
            await conn.execute("PRAGMA journal_mode = WAL;")
            await conn.execute("PRAGMA synchronous = NORMAL;")
            yield conn
        finally:
            await conn.close()

    async def init(self) -> None:
        async with self.connect() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            applied = {
                row["version"]
                for row in await (await conn.execute("SELECT version FROM schema_migrations")).fetchall()
            }
            for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if sql_file.name in applied:
                    continue
                script = sql_file.read_text(encoding="utf-8")
                await conn.executescript(script)
                # executescript resets implicit transactions; re-assert pragmas and record version
                await conn.execute("PRAGMA foreign_keys = ON;")
                await conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (sql_file.name, utc_now_iso()),
                )
            # Stamp app_live_since once (used as cold-start prompt watermark)
            await conn.execute(
                "INSERT OR IGNORE INTO app_meta(key, value) VALUES ('app_live_since', ?)",
                (utc_now_iso(),),
            )
            await conn.commit()

    async def get_meta(self, key: str) -> str | None:
        async with self.connect() as conn:
            row = await (await conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,))).fetchone()
            return row["value"] if row else None

    async def set_meta(self, key: str, value: str) -> None:
        async with self.connect() as conn:
            await conn.execute(
                "INSERT INTO app_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            await conn.commit()

    async def ping(self) -> bool:
        try:
            async with self.connect() as conn:
                row = await (await conn.execute("SELECT 1")).fetchone()
                return bool(row and row[0] == 1)
        except Exception:
            return False

    async def run_backup(self, retain_days: int = 14) -> Path:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        dest = self.backup_dir / f"cinight-{stamp}.db"

        def _do_backup() -> None:
            src = sqlite3.connect(str(self.db_path), timeout=10.0)
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()

        await asyncio.to_thread(_do_backup)

        cutoff = (datetime.now(timezone.utc) - timedelta(days=retain_days)).strftime("%Y%m%d")
        for existing in self.backup_dir.glob("cinight-*.db"):
            stem_date = existing.stem.replace("cinight-", "")
            if len(stem_date) == 8 and stem_date.isdigit() and stem_date < cutoff:
                existing.unlink(missing_ok=True)
        return dest
