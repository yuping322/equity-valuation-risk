#!/usr/bin/env python3
"""Lightweight SQLite TTL cache and token-bucket rate limiter for API calls."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import sanitize_json_value

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path

from equity_valuation_risk.common.numerics import finite_float, strict_json_dumps
from typing import Any


class RateLimiter:
    """Thread-safe token-bucket rate limiter."""

    def __init__(self, calls_per_second: float = 5.0) -> None:
        cps = finite_float(calls_per_second)
        self.min_interval = 1.0 / max(0.1, cps if cps is not None else 5.0)
        self._lock = threading.Lock()
        self._last_ts = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delta = now - self._last_ts
            if delta < self.min_interval:
                time.sleep(self.min_interval - delta)
            self._last_ts = time.monotonic()


class TTLCache:
    """SQLite-backed JSON TTL cache (supports :memory: for tests)."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        if self.db_path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA busy_timeout=5000;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_cache (
                cache_key TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        self.conn.commit()

    @staticmethod
    def make_key(namespace: str, params: dict[str, Any]) -> str:
        raw = json.dumps(sanitize_json_value({"ns": namespace, "p": params}), sort_keys=True, ensure_ascii=False, allow_nan=False, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, key: str) -> Any | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT payload_json, expires_at FROM api_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if not row:
                return None
            payload_json, expires_at = row
            if time.time() > expires_at:
                self.conn.execute("DELETE FROM api_cache WHERE cache_key = ?", (key,))
                self.conn.commit()
                return None
            try:
                return json.loads(payload_json)
            except json.JSONDecodeError:
                self.conn.execute("DELETE FROM api_cache WHERE cache_key = ?", (key,))
                self.conn.commit()
                return None

    def set(self, key: str, value: Any, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            return
        with self._lock:
            expires_at = time.time() + ttl_seconds
            self.conn.execute(
                """
                INSERT INTO api_cache (cache_key, payload_json, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key)
                DO UPDATE SET payload_json = excluded.payload_json, expires_at = excluded.expires_at
                """,
                (key, strict_json_dumps(value, ensure_ascii=False, default=str), expires_at),
            )
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> TTLCache:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()
