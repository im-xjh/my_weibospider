"""
话题级断点续爬（SQLite）

职责：只管理话题状态，微博去重继续由 Pipeline 内存 set 负责（50 万条约 40MB，无需上磁盘）。

表结构：
  topic_progress(
    topic   TEXT PRIMARY KEY,
    status  TEXT,    -- 'running' | 'done' | 'failed'
    updated_at TEXT
  )

状态转移：
  (不存在) → mark_running → 'running'
  'running' → mark_done   → 'done'
  'running' → mark_failed → 'failed'
  'done'    → 任何操作    →  保持 'done'（幂等）
"""

import datetime
import sqlite3
import threading
from pathlib import Path


class CrawlCheckpoint:
    def __init__(self, db_path: str):
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._init_db()

    def _init_db(self):
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS topic_progress (
                    topic      TEXT PRIMARY KEY,
                    status     TEXT NOT NULL DEFAULT 'running',
                    updated_at TEXT NOT NULL
                )
            """)

    def _now(self) -> str:
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def mark_running(self, topic: str):
        """标记为运行中（已完成的话题不会被降级）。"""
        with self._lock:
            with self._conn:
                self._conn.execute("""
                    INSERT INTO topic_progress (topic, status, updated_at)
                    VALUES (?, 'running', ?)
                    ON CONFLICT(topic) DO UPDATE SET
                        status     = CASE WHEN status = 'done' THEN 'done' ELSE 'running' END,
                        updated_at = excluded.updated_at
                """, (topic, self._now()))

    def mark_done(self, topic: str):
        """标记为成功完成（不可被覆盖回 running）。"""
        with self._lock:
            with self._conn:
                self._conn.execute("""
                    INSERT INTO topic_progress (topic, status, updated_at)
                    VALUES (?, 'done', ?)
                    ON CONFLICT(topic) DO UPDATE SET
                        status     = 'done',
                        updated_at = excluded.updated_at
                """, (topic, self._now()))

    def mark_failed(self, topic: str):
        """标记为失败（下次重启会重试）。"""
        with self._lock:
            with self._conn:
                self._conn.execute("""
                    INSERT INTO topic_progress (topic, status, updated_at)
                    VALUES (?, 'failed', ?)
                    ON CONFLICT(topic) DO UPDATE SET
                        status     = CASE WHEN status = 'done' THEN 'done' ELSE 'failed' END,
                        updated_at = excluded.updated_at
                """, (topic, self._now()))

    def is_done(self, topic: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "SELECT status FROM topic_progress WHERE topic = ?", (topic,)
            )
            row = cur.fetchone()
            return row is not None and row[0] == "done"

    def get_done_topics(self) -> set:
        """返回所有已成功完成的话题集合。"""
        with self._lock:
            cur = self._conn.execute(
                "SELECT topic FROM topic_progress WHERE status = 'done'"
            )
            return {row[0] for row in cur.fetchall()}

    def close(self):
        self._conn.close()
