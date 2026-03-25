"""
Offline queue for robust data delivery.
Stores pulses and screenshot paths when network fails; retries when back online.
"""
import json
import logging
import os
import sqlite3
import time
from typing import Any, Callable, List, Optional, Tuple

DB_FILENAME = "workpulse_queue.db"
MAX_RETRIES = 5
MAX_QUEUE_SIZE = 1000  # Cap to prevent unbounded growth


def _db_path(base_dir: str) -> str:
    return os.path.join(base_dir, DB_FILENAME)


def init_queue(base_dir: str) -> None:
    """Create queue tables if they don't exist."""
    path = _db_path(base_dir)
    conn = sqlite3.connect(path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pulse_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                retry_count INTEGER DEFAULT 0,
                last_error TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS screenshot_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filepath TEXT NOT NULL,
                attendance_id INTEGER NOT NULL,
                created_at REAL NOT NULL,
                retry_count INTEGER DEFAULT 0
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pulse_created ON pulse_queue(created_at)")
        conn.commit()
    finally:
        conn.close()


def enqueue_pulse(base_dir: str, payload: dict) -> bool:
    """Queue a pulse for later retry. Returns False if queue is full."""
    try:
        path = _db_path(base_dir)
        count = 0
        conn = sqlite3.connect(path)
        try:
            cur = conn.execute("SELECT COUNT(*) FROM pulse_queue")
            count = cur.fetchone()[0]
            if count >= MAX_QUEUE_SIZE:
                logging.warning("Pulse queue full (%d), dropping oldest", MAX_QUEUE_SIZE)
                conn.execute("DELETE FROM pulse_queue WHERE id IN (SELECT id FROM pulse_queue ORDER BY id LIMIT 100)")
            conn.execute(
                "INSERT INTO pulse_queue (payload, created_at) VALUES (?, ?)",
                (json.dumps(payload), time.time())
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as e:
        logging.error("Failed to enqueue pulse: %s", e)
        return False


def enqueue_screenshot(base_dir: str, filepath: str, attendance_id: int) -> bool:
    """Queue a screenshot filepath for later upload."""
    try:
        path = _db_path(base_dir)
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "INSERT INTO screenshot_queue (filepath, attendance_id, created_at) VALUES (?, ?, ?)",
                (filepath, attendance_id, time.time())
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as e:
        logging.error("Failed to enqueue screenshot: %s", e)
        return False


def get_pending_pulses(base_dir: str, limit: int = 50) -> List[Tuple[int, dict, int]]:
    """Return list of (id, payload, retry_count) for pending pulses."""
    path = _db_path(base_dir)
    conn = sqlite3.connect(path)
    try:
        cur = conn.execute(
            "SELECT id, payload, retry_count FROM pulse_queue WHERE retry_count < ? ORDER BY id LIMIT ?",
            (MAX_RETRIES, limit)
        )
        rows = cur.fetchall()
        result = []
        for row in rows:
            try:
                payload = json.loads(row[1])
                result.append((row[0], payload, row[2]))
            except json.JSONDecodeError:
                conn.execute("DELETE FROM pulse_queue WHERE id = ?", (row[0],))
        conn.commit()
        return result
    finally:
        conn.close()


def get_pending_screenshots(base_dir: str, limit: int = 10) -> List[Tuple[int, str, int, int]]:
    """Return list of (id, filepath, attendance_id, retry_count)."""
    path = _db_path(base_dir)
    conn = sqlite3.connect(path)
    try:
        cur = conn.execute(
            "SELECT id, filepath, attendance_id, retry_count FROM screenshot_queue WHERE retry_count < ? ORDER BY id LIMIT ?",
            (MAX_RETRIES, limit)
        )
        return cur.fetchall()
    finally:
        conn.close()


def remove_pulse(base_dir: str, row_id: int) -> None:
    """Remove a successfully sent pulse from queue."""
    path = _db_path(base_dir)
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM pulse_queue WHERE id = ?", (row_id,))
        conn.commit()
    finally:
        conn.close()


def remove_screenshot(base_dir: str, row_id: int) -> None:
    """Remove a successfully uploaded screenshot from queue."""
    path = _db_path(base_dir)
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM screenshot_queue WHERE id = ?", (row_id,))
        conn.commit()
    finally:
        conn.close()


def increment_pulse_retry(base_dir: str, row_id: int, error: str = "") -> None:
    """Increment retry count for a failed pulse."""
    path = _db_path(base_dir)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "UPDATE pulse_queue SET retry_count = retry_count + 1, last_error = ? WHERE id = ?",
            (error[:500], row_id)
        )
        conn.commit()
    finally:
        conn.close()


def increment_screenshot_retry(base_dir: str, row_id: int) -> None:
    """Increment retry count for a failed screenshot upload."""
    path = _db_path(base_dir)
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE screenshot_queue SET retry_count = retry_count + 1 WHERE id = ?", (row_id,))
        conn.commit()
    finally:
        conn.close()


def queue_counts(base_dir: str) -> Tuple[int, int]:
    """Return (pulse_count, screenshot_count)."""
    path = _db_path(base_dir)
    conn = sqlite3.connect(path)
    try:
        pc = conn.execute("SELECT COUNT(*) FROM pulse_queue").fetchone()[0]
        sc = conn.execute("SELECT COUNT(*) FROM screenshot_queue").fetchone()[0]
        return (pc, sc)
    finally:
        conn.close()
