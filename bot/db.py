"""Tiny SQLite store for scheduled posts.

Only Telegram file_ids, texts and times are stored. Telegram keeps the files.
"""

import json
import sqlite3
import threading
import time


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock, self.conn:
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_at INTEGER NOT NULL,          -- unix time (UTC)
                    data TEXT NOT NULL,                -- JSON: media, texts, progress
                    status TEXT NOT NULL DEFAULT 'scheduled',
                    error TEXT,
                    created_at INTEGER NOT NULL,
                    posted_at INTEGER
                )"""
            )
            # A post that was mid-way when the bot stopped goes back to the queue.
            # Finished steps are remembered in data.progress, so nothing is sent twice.
            self.conn.execute("UPDATE posts SET status='scheduled' WHERE status='posting'")

    def _row(self, r):
        if r is None:
            return None
        d = dict(r)
        d["data"] = json.loads(d["data"])
        return d

    def add(self, post_at: int, data: dict) -> int:
        with self.lock, self.conn:
            cur = self.conn.execute(
                "INSERT INTO posts (post_at, data, created_at) VALUES (?, ?, ?)",
                (post_at, json.dumps(data), int(time.time())),
            )
            return cur.lastrowid

    def get(self, post_id: int):
        with self.lock:
            r = self.conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        return self._row(r)

    def update(self, post_id: int, **fields):
        if "data" in fields:
            fields["data"] = json.dumps(fields["data"])
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock, self.conn:
            self.conn.execute(f"UPDATE posts SET {cols} WHERE id=?", (*fields.values(), post_id))

    def queued(self):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM posts WHERE status IN ('scheduled','failed','posting') ORDER BY post_at"
            ).fetchall()
        return [self._row(r) for r in rows]

    def recent_posted(self, limit=5):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM posts WHERE status='posted' ORDER BY posted_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row(r) for r in rows]

    def next_code(self, start: int) -> int:
        """One more than the highest numeric code used so far (cancelled posts ignored)."""
        with self.lock:
            r = self.conn.execute(
                "SELECT MAX(CAST(json_extract(data, '$.code') AS INTEGER)) FROM posts "
                "WHERE status != 'cancelled' AND json_extract(data, '$.code') GLOB '[0-9]*'"
            ).fetchone()[0]
        return max(start, (r or 0) + 1)

    def claim_due(self, now: int):
        """Return due posts and mark them as 'posting' so they run once."""
        with self.lock, self.conn:
            rows = self.conn.execute(
                "SELECT * FROM posts WHERE status='scheduled' AND post_at<=? ORDER BY post_at", (now,)
            ).fetchall()
            for r in rows:
                self.conn.execute("UPDATE posts SET status='posting' WHERE id=?", (r["id"],))
        return [self._row(r) for r in rows]
