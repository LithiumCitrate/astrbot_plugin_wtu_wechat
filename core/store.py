from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any

from .models import Article


class PluginStore:
    """Thread-safe SQLite (WAL) store for whitelist targets, dedup keys, and source state."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS whitelist_targets (
                    umo TEXT PRIMARY KEY,
                    platform TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    added_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_articles (
                    source_id TEXT NOT NULL,
                    article_key TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    cover_url TEXT NOT NULL DEFAULT '',
                    account_name TEXT NOT NULL DEFAULT '',
                    published_at INTEGER,
                    first_seen_at INTEGER NOT NULL,
                    pushed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (source_id, article_key)
                );

                CREATE TABLE IF NOT EXISTS source_state (
                    source_id TEXT PRIMARY KEY,
                    source_name TEXT NOT NULL DEFAULT '',
                    initialized INTEGER NOT NULL DEFAULT 0,
                    last_check_at INTEGER,
                    last_success_at INTEGER,
                    last_error TEXT NOT NULL DEFAULT '',
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    cached_fakeid TEXT NOT NULL DEFAULT ''
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # --- Whitelist ---

    def add_target(self, umo: str, platform: str = "", label: str = "") -> bool:
        umo = (umo or "").strip()
        if not umo:
            return False
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute("SELECT 1 FROM whitelist_targets WHERE umo = ?", (umo,))
            exists = cur.fetchone() is not None
            self._conn.execute(
                """
                INSERT INTO whitelist_targets (umo, platform, label, added_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(umo) DO UPDATE SET
                    platform = CASE WHEN excluded.platform != '' THEN excluded.platform ELSE whitelist_targets.platform END,
                    label = CASE WHEN excluded.label != '' THEN excluded.label ELSE whitelist_targets.label END
                """,
                (umo, platform, label, now),
            )
            self._conn.commit()
            return not exists

    def remove_target(self, umo: str) -> bool:
        umo = (umo or "").strip()
        if not umo:
            return False
        with self._lock:
            cur = self._conn.execute("DELETE FROM whitelist_targets WHERE umo = ?", (umo,))
            self._conn.commit()
            return cur.rowcount > 0

    def list_targets(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT umo, platform, label, added_at FROM whitelist_targets ORDER BY added_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def merged_whitelist(self, config_sessions: list[str] | None = None) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for raw in config_sessions or []:
            val = str(raw).strip()
            if val and val not in seen:
                seen.add(val)
                result.append(val)
        for row in self.list_targets():
            val = str(row["umo"]).strip()
            if val and val not in seen:
                seen.add(val)
                result.append(val)
        return result

    # --- Source state ---

    def get_source_state(self, source_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM source_state WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_source_states(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM source_state ORDER BY source_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_source_success(
        self,
        source_id: str,
        source_name: str,
        *,
        initialized: bool = True,
        cached_fakeid: str = "",
    ) -> None:
        now = int(time.time())
        with self._lock:
            prev = self._conn.execute(
                "SELECT initialized, cached_fakeid FROM source_state WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            new_init = 1 if (initialized or (prev and prev["initialized"])) else 0
            new_fakeid = cached_fakeid or (prev["cached_fakeid"] if prev else "")
            self._conn.execute(
                """
                INSERT INTO source_state (
                    source_id, source_name, initialized, last_check_at,
                    last_success_at, last_error, consecutive_failures, cached_fakeid
                ) VALUES (?, ?, ?, ?, ?, '', 0, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    source_name = excluded.source_name,
                    initialized = excluded.initialized,
                    last_check_at = excluded.last_check_at,
                    last_success_at = excluded.last_success_at,
                    last_error = '',
                    consecutive_failures = 0,
                    cached_fakeid = excluded.cached_fakeid
                """,
                (source_id, source_name, new_init, now, now, new_fakeid),
            )
            self._conn.commit()

    def mark_source_error(self, source_id: str, source_name: str, error: str) -> None:
        now = int(time.time())
        with self._lock:
            prev = self._conn.execute(
                "SELECT consecutive_failures, initialized, cached_fakeid FROM source_state WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            fails = (prev["consecutive_failures"] if prev else 0) + 1
            init = prev["initialized"] if prev else 0
            fakeid = prev["cached_fakeid"] if prev else ""
            self._conn.execute(
                """
                INSERT INTO source_state (
                    source_id, source_name, initialized, last_check_at,
                    last_success_at, last_error, consecutive_failures, cached_fakeid
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    source_name = excluded.source_name,
                    last_check_at = excluded.last_check_at,
                    last_error = excluded.last_error,
                    consecutive_failures = excluded.consecutive_failures
                """,
                (source_id, source_name, init, now, (error or "")[:500], fails, fakeid),
            )
            self._conn.commit()

    # --- Dedup & articles ---

    def is_seen(self, source_id: str, article_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM seen_articles WHERE source_id = ? AND article_key = ?",
                (source_id, article_key),
            ).fetchone()
            return row is not None

    def record_articles(
        self,
        source_id: str,
        articles: list[Article],
        *,
        pushed: bool = False,
        retention: int = 1000,
    ) -> None:
        if not articles:
            return
        now = int(time.time())
        with self._lock:
            for art in articles:
                self._conn.execute(
                    """
                    INSERT INTO seen_articles (
                        source_id, article_key, title, url, summary,
                        cover_url, account_name, published_at, first_seen_at, pushed
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_id, article_key) DO UPDATE SET
                        title = excluded.title,
                        url = excluded.url,
                        summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE seen_articles.summary END,
                        cover_url = CASE WHEN excluded.cover_url != '' THEN excluded.cover_url ELSE seen_articles.cover_url END,
                        published_at = COALESCE(excluded.published_at, seen_articles.published_at),
                        pushed = MAX(seen_articles.pushed, excluded.pushed)
                    """,
                    (
                        source_id,
                        art.key,
                        art.title,
                        art.url,
                        art.summary,
                        art.cover_url,
                        art.account_name,
                        art.published_at,
                        now,
                        1 if pushed else 0,
                    ),
                )
            # Prune old rows per source beyond retention
            keep = max(100, int(retention))
            self._conn.execute(
                """
                DELETE FROM seen_articles
                WHERE source_id = ?
                  AND article_key NOT IN (
                      SELECT article_key FROM seen_articles
                      WHERE source_id = ?
                      ORDER BY COALESCE(published_at, first_seen_at) DESC, first_seen_at DESC
                      LIMIT ?
                  )
                """,
                (source_id, source_id, keep),
            )
            self._conn.commit()

    def count_seen(self, source_id: str | None = None) -> int:
        with self._lock:
            if source_id:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM seen_articles WHERE source_id = ?",
                    (source_id,),
                ).fetchone()
            else:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM seen_articles").fetchone()
            return int(row["cnt"]) if row else 0
