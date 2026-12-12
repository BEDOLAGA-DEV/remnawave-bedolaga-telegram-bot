from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from itertools import pairwise
from pathlib import Path


class State:
    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        self.directory = directory
        self.lock = threading.RLock()
        self.db = sqlite3.connect(directory / 'state.sqlite3', check_same_thread=False)
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS samples (at REAL PRIMARY KEY, online INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS incidents (
            id TEXT PRIMARY KEY, status TEXT NOT NULL, expires REAL NOT NULL, payload TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS used (ip TEXT PRIMARY KEY, at REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS events (at REAL NOT NULL, incident TEXT, event TEXT NOT NULL);
        """)
        self.db.commit()
        (directory / 'state.sqlite3').chmod(0o600)
        # Never replay an approval after a process crash. Partial mutations require human review.
        self.db.execute("UPDATE incidents SET status='needs_review' WHERE status='running'")
        self.db.execute("UPDATE incidents SET status='expired' WHERE status='pending'")
        self.db.execute('DELETE FROM samples')  # fresh five-minute warm-up after every restart
        self.db.commit()

    def get(self, key: str, default=None):
        with self.lock:
            row = self.db.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def close(self):
        with self.lock:
            self.db.close()

    def set(self, key: str, value):
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO kv VALUES (?,?)', (key, json.dumps(value)))

    def event(self, incident: str | None, message: str):
        with self.lock, self.db:
            self.db.execute('INSERT INTO events VALUES (?,?,?)', (time.time(), incident, message))

    def sample(self, at: float, online: int, window: float, gap: float) -> int | None:
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO samples VALUES (?,?)', (at, online))
            rows = self.db.execute(
                'SELECT at,online FROM samples WHERE at>=? ORDER BY at', (at - window - gap,)
            ).fetchall()
            self.db.execute('DELETE FROM samples WHERE at<?', (at - window - gap,))
            if not rows or rows[0][0] > at - window + gap:
                return None
            if any(b[0] - a[0] > gap for a, b in pairwise(rows)):
                return None
            candidates = [row for row in rows if abs(row[0] - (at - window)) <= gap]
            return min(candidates, key=lambda row: abs(row[0] - (at - window)))[1] if candidates else None

    def busy(self) -> bool:
        with self.lock, self.db:
            self.db.execute(
                "UPDATE incidents SET status='expired' WHERE status='pending' AND expires<?", (time.time(),)
            )
            return bool(
                self.db.execute(
                    "SELECT 1 FROM incidents WHERE status IN ('pending','running','needs_review') LIMIT 1"
                ).fetchone()
            )

    def create(self, payload: dict, ttl: float) -> str:
        with self.lock, self.db:
            if self.busy():
                raise RuntimeError('An incident already exists')
            key = secrets.token_hex(8)
            self.db.execute(
                'INSERT INTO incidents VALUES (?,?,?,?)', (key, 'pending', time.time() + ttl, json.dumps(payload))
            )
            return key

    def incident(self, key: str) -> dict | None:
        with self.lock:
            row = self.db.execute('SELECT status,expires,payload FROM incidents WHERE id=?', (key,)).fetchone()
            return {'status': row[0], 'expires': row[1], 'payload': json.loads(row[2])} if row else None

    def claim(self, key: str, approve: bool) -> bool:
        with self.lock, self.db:
            cursor = self.db.execute(
                "UPDATE incidents SET status=? WHERE id=? AND status='pending' AND expires>?",
                ('running' if approve else 'rejected', key, time.time()),
            )
            return cursor.rowcount == 1

    def finish(self, key: str, status: str):
        with self.lock, self.db:
            self.db.execute('UPDATE incidents SET status=? WHERE id=?', (status, key))

    def used(self) -> set[str]:
        with self.lock:
            return {r[0] for r in self.db.execute('SELECT ip FROM used')}

    def consume(self, ip: str):
        with self.lock, self.db:
            self.db.execute('INSERT OR IGNORE INTO used VALUES (?,?)', (ip, time.time()))

    def latest(self):
        with self.lock:
            return self.db.execute('SELECT id,status FROM incidents ORDER BY rowid DESC LIMIT 1').fetchone()
