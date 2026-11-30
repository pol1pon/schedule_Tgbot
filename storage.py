import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class UserSubscription:
    user_id: int
    category: str
    target_id: int
    target_name: str
    notifications_enabled: bool
    last_hash: str | None
    last_week_start: str | None
    next_week_hash: str | None = None
    next_week_start: str | None = None


class Storage:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    category TEXT NOT NULL,
                    target_id INTEGER NOT NULL,
                    target_name TEXT NOT NULL,
                    notifications_enabled INTEGER NOT NULL DEFAULT 1,
                    last_hash TEXT,
                    last_week_start TEXT,
                    next_week_hash TEXT,
                    next_week_start TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            for col in ("next_week_hash", "next_week_start"):
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schedule_snapshots (
                    category TEXT NOT NULL,
                    target_id INTEGER NOT NULL,
                    week_start TEXT NOT NULL,
                    lessons_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (category, target_id, week_start)
                )
                """
            )
            conn.commit()

    def upsert_user(
        self,
        user_id: int,
        category: str,
        target_id: int,
        target_name: str,
        last_hash: str | None = None,
        last_week_start: str | None = None,
        next_week_hash: str | None = None,
        next_week_start: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO users (
                    user_id, category, target_id, target_name,
                    notifications_enabled, last_hash, last_week_start,
                    next_week_hash, next_week_start, updated_at
                )
                VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    category = excluded.category,
                    target_id = excluded.target_id,
                    target_name = excluded.target_name,
                    last_hash = excluded.last_hash,
                    last_week_start = excluded.last_week_start,
                    next_week_hash = excluded.next_week_hash,
                    next_week_start = excluded.next_week_start,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    category,
                    target_id,
                    target_name,
                    last_hash,
                    last_week_start,
                    next_week_hash,
                    next_week_start,
                    now,
                ),
            )
            conn.commit()

    def get_user(self, user_id: int) -> UserSubscription | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return None
        return self._row_to_sub(row)

    def set_notifications(self, user_id: int, enabled: bool) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE users SET notifications_enabled = ?, updated_at = ? WHERE user_id = ?",
                (1 if enabled else 0, now, user_id),
            )
            conn.commit()

    def update_target_hash(
        self,
        category: str,
        target_id: int,
        content_hash: str,
        week_start: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE users
                SET last_hash = ?, last_week_start = ?, updated_at = ?
                WHERE category = ? AND target_id = ?
                """,
                (content_hash, week_start, now, category, target_id),
            )
            conn.commit()

    def update_next_week_hash(
        self,
        category: str,
        target_id: int,
        content_hash: str,
        week_start: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE users
                SET next_week_hash = ?, next_week_start = ?, updated_at = ?
                WHERE category = ? AND target_id = ?
                """,
                (content_hash, week_start, now, category, target_id),
            )
            conn.commit()

    def get_active_subscriptions(self) -> list[UserSubscription]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM users WHERE notifications_enabled = 1"
            ).fetchall()
        return [self._row_to_sub(r) for r in rows]

    def get_meta(self, key: str) -> str | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            conn.commit()

    def get_snapshot(
        self,
        category: str,
        target_id: int,
        week_start: str,
    ) -> list[dict[str, Any]] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT lessons_json FROM schedule_snapshots
                WHERE category = ? AND target_id = ? AND week_start = ?
                """,
                (category, target_id, week_start),
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["lessons_json"])
            return data if isinstance(data, list) else None
        except json.JSONDecodeError:
            return None

    def save_snapshot(
        self,
        category: str,
        target_id: int,
        week_start: str,
        lessons: list[dict[str, Any]],
    ) -> None:
        if not week_start:
            return
        now = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(lessons, ensure_ascii=False)
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO schedule_snapshots (
                    category, target_id, week_start, lessons_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(category, target_id, week_start) DO UPDATE SET
                    lessons_json = excluded.lessons_json,
                    updated_at = excluded.updated_at
                """,
                (category, target_id, week_start, payload, now),
            )
            conn.commit()

    @staticmethod
    def _row_to_sub(row: sqlite3.Row) -> UserSubscription:
        return UserSubscription(
            user_id=int(row["user_id"]),
            category=str(row["category"]),
            target_id=int(row["target_id"]),
            target_name=str(row["target_name"]),
            notifications_enabled=bool(row["notifications_enabled"]),
            last_hash=row["last_hash"],
            last_week_start=row["last_week_start"],
            next_week_hash=row["next_week_hash"],
            next_week_start=row["next_week_start"],
        )
