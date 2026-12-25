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

                CREATE TABLE IF NOT EXISTS deliveries (
                    source_id TEXT NOT NULL,
                    article_key TEXT NOT NULL,
                    umo TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    retries INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (source_id, article_key, umo)
                );

                CREATE INDEX IF NOT EXISTS idx_deliveries_status_umo
                    ON deliveries (status, umo, created_at);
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

    def mark_source_success(
        self,
        source_id: str,
        source_name: str,
        *,
        initialized: bool = True,
    ) -> None:
        now = int(time.time())
        with self._lock:
            prev = self._conn.execute(
                "SELECT initialized FROM source_state WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            new_init = 1 if (initialized or (prev and prev["initialized"])) else 0
            self._conn.execute(
                """
                INSERT INTO source_state (
                    source_id, source_name, initialized, last_check_at,
                    last_success_at, last_error, consecutive_failures
                ) VALUES (?, ?, ?, ?, ?, '', 0)
                ON CONFLICT(source_id) DO UPDATE SET
                    source_name = excluded.source_name,
                    initialized = excluded.initialized,
                    last_check_at = excluded.last_check_at,
                    last_success_at = excluded.last_success_at,
                    last_error = '',
                    consecutive_failures = 0
                """,
                (source_id, source_name, new_init, now, now),
            )
            self._conn.commit()

    def mark_source_error(self, source_id: str, source_name: str, error: str) -> None:
        now = int(time.time())
        with self._lock:
            prev = self._conn.execute(
                "SELECT consecutive_failures, initialized FROM source_state WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            fails = (prev["consecutive_failures"] if prev else 0) + 1
            init = prev["initialized"] if prev else 0
            self._conn.execute(
                """
                INSERT INTO source_state (
                    source_id, source_name, initialized, last_check_at,
                    last_success_at, last_error, consecutive_failures
                ) VALUES (?, ?, ?, ?, NULL, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    source_name = excluded.source_name,
                    last_check_at = excluded.last_check_at,
                    last_error = excluded.last_error,
                    consecutive_failures = excluded.consecutive_failures
                """,
                (source_id, source_name, init, now, (error or "")[:500], fails),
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

    # --- Per-target deliveries queue ---

    def enqueue_deliveries(
        self,
        source_id: str,
        article_key: str,
        umos: list[str],
    ) -> int:
        """Enqueue pending delivery records for each target UMO (idempotent)."""
        clean_umos = [str(u).strip() for u in umos if str(u).strip()]
        if not clean_umos:
            return 0
        now = int(time.time())
        added = 0
        with self._lock:
            for umo in clean_umos:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO deliveries (
                        source_id, article_key, umo, status, retries, last_error, created_at, updated_at
                    ) VALUES (?, ?, ?, 'pending', 0, '', ?, ?)
                    """,
                    (source_id, article_key, umo, now, now),
                )
                added += cur.rowcount
            self._conn.commit()
        return added

    def list_pending_deliveries(
        self,
        *,
        umo: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return pending deliveries joined with seen_articles metadata (oldest first)."""
        lim = max(1, int(limit))
        with self._lock:
            base_sql = """
                SELECT
                    d.source_id,
                    d.article_key,
                    d.umo,
                    d.retries,
                    d.last_error,
                    d.created_at,
                    s.title,
                    s.url,
                    s.summary,
                    s.cover_url,
                    s.account_name,
                    s.published_at
                FROM deliveries d
                JOIN seen_articles s
                  ON d.source_id = s.source_id AND d.article_key = s.article_key
                WHERE d.status = 'pending'
            """
            if umo:
                rows = self._conn.execute(
                    base_sql + " AND d.umo = ? ORDER BY COALESCE(s.published_at, d.created_at) ASC, d.created_at ASC LIMIT ?",
                    (umo, lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    base_sql + " ORDER BY COALESCE(s.published_at, d.created_at) ASC, d.created_at ASC LIMIT ?",
                    (lim,),
                ).fetchall()
            return [dict(r) for r in rows]

    def pending_umos(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT umo FROM deliveries WHERE status = 'pending'"
            ).fetchall()
            return {str(r["umo"]) for r in rows}

    def count_pending_deliveries(self, umo: str | None = None) -> int:
        with self._lock:
            if umo:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM deliveries WHERE status = 'pending' AND umo = ?",
                    (umo,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM deliveries WHERE status = 'pending'"
                ).fetchone()
            return int(row["cnt"]) if row else 0

    def count_failed_deliveries(self, umo: str | None = None) -> int:
        with self._lock:
            if umo:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM deliveries WHERE status = 'failed' AND umo = ?",
                    (umo,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM deliveries WHERE status = 'failed'"
                ).fetchone()
            return int(row["cnt"]) if row else 0

    def reset_failed_deliveries(self, umo: str | None = None) -> int:
        """Move failed deliveries back to pending with retries reset so they can be retried."""
        now = int(time.time())
        with self._lock:
            if umo:
                cur = self._conn.execute(
                    """
                    UPDATE deliveries
                    SET status = 'pending', retries = 0, last_error = '', updated_at = ?
                    WHERE status = 'failed' AND umo = ?
                    """,
                    (now, umo),
                )
            else:
                cur = self._conn.execute(
                    """
                    UPDATE deliveries
                    SET status = 'pending', retries = 0, last_error = '', updated_at = ?
                    WHERE status = 'failed'
                    """,
                    (now,),
                )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def prune_deliveries(self, *, max_age_days: int = 30) -> int:
        """Remove completed (sent/failed) delivery rows older than max_age_days."""
        cutoff = int(time.time()) - max(1, int(max_age_days)) * 86400
        with self._lock:
            cur = self._conn.execute(
                """
                DELETE FROM deliveries
                WHERE status IN ('sent', 'failed') AND updated_at < ?
                """,
                (cutoff,),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def list_recent_pushed_titles(
        self,
        source_id: str,
        *,
        within_hours: int = 72,
    ) -> list[str]:
        """Return titles of articles pushed or queued within the recent time window."""
        cutoff = int(time.time()) - max(1, int(within_hours)) * 3600
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT s.title
                FROM seen_articles s
                LEFT JOIN deliveries d
                  ON s.source_id = d.source_id AND s.article_key = d.article_key
                WHERE s.source_id = ?
                  AND s.first_seen_at >= ?
                  AND (s.pushed = 1 OR d.status IN ('pending', 'sent'))
                ORDER BY s.first_seen_at DESC
                """,
                (source_id, cutoff),
            ).fetchall()
            return [str(r["title"]) for r in rows if r["title"]]

    def mark_delivery_sent(self, source_id: str, article_key: str, umo: str) -> None:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                UPDATE deliveries
                SET status = 'sent', last_error = '', updated_at = ?
                WHERE source_id = ? AND article_key = ? AND umo = ?
                """,
                (now, source_id, article_key, umo),
            )
            rem = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM deliveries
                WHERE source_id = ? AND article_key = ? AND status = 'pending'
                """,
                (source_id, article_key),
            ).fetchone()
            if rem and int(rem["cnt"]) == 0:
                self._conn.execute(
                    "UPDATE seen_articles SET pushed = 1 WHERE source_id = ? AND article_key = ?",
                    (source_id, article_key),
                )
            self._conn.commit()

    def mark_delivery_deferred(
        self,
        source_id: str,
        article_key: str,
        umo: str,
        error: str,
    ) -> None:
        """Keep delivery pending without consuming retry budget (e.g. missing QQ msg_id)."""
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                UPDATE deliveries
                SET status = 'pending', last_error = ?, updated_at = ?
                WHERE source_id = ? AND article_key = ? AND umo = ?
                """,
                ((error or "")[:500], now, source_id, article_key, umo),
            )
            self._conn.commit()

    def mark_delivery_retry(
        self,
        source_id: str,
        article_key: str,
        umo: str,
        error: str,
        *,
        max_retries: int = 10,
    ) -> str:
        """Increment retries and mark failed if max_retries is reached. Returns new status."""
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT retries FROM deliveries WHERE source_id = ? AND article_key = ? AND umo = ?",
                (source_id, article_key, umo),
            ).fetchone()
            retries = (int(row["retries"]) if row else 0) + 1
            new_status = "failed" if retries >= max(1, max_retries) else "pending"
            self._conn.execute(
                """
                UPDATE deliveries
                SET status = ?, retries = ?, last_error = ?, updated_at = ?
                WHERE source_id = ? AND article_key = ? AND umo = ?
                """,
                (new_status, retries, (error or "")[:500], now, source_id, article_key, umo),
            )
            self._conn.commit()
            return new_status
