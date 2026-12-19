"""
Database layer — transparently uses local SQLite (dev) or Turso (prod).

Schema:
  habits: user-defined habit list (persisted until deleted by the user)
  habits.value: today's value per habit (NULL = not entered);
                persisted until the user presses Reset.
  notes: simple notes store.
"""

import os
import sqlite3
import threading
from contextlib import contextmanager

# ── Turso support (optional) ──────────────────────────────────────
_turso_url = os.environ.get("TURSO_URL")
_turso_token = os.environ.get("TURSO_TOKEN")

if _turso_url:
    try:
        import libsql  # type: ignore
        _USE_TURSO = True
    except ImportError:
        _USE_TURSO = False
        print("WARNING: TURSO_URL set but `libsql` package not installed. "
              "Falling back to local SQLite. Run: pip install libsql")
else:
    _USE_TURSO = False

# ── Local SQLite path ─────────────────────────────────────────────
# On Vercel the project filesystem is read-only; only /tmp is writable.
if os.environ.get("VERCEL"):
    _DEFAULT_PATH = "/tmp/energy.db"
else:
    _DEFAULT_PATH = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data", "energy.db"
    )
_LOCAL_DB = os.environ.get("DATABASE_PATH", _DEFAULT_PATH)

_thread_local = threading.local()


def _get_conn():
    """Get a thread-local database connection."""
    if not hasattr(_thread_local, "conn"):
        if _USE_TURSO:
            _thread_local.conn = libsql.connect(_turso_url, auth_token=_turso_token)
        else:
            os.makedirs(os.path.dirname(_LOCAL_DB), exist_ok=True)
            _thread_local.conn = sqlite3.connect(_LOCAL_DB, check_same_thread=False)
            _thread_local.conn.row_factory = sqlite3.Row
            _thread_local.conn.execute("PRAGMA journal_mode=WAL;")
            _thread_local.conn.execute("PRAGMA foreign_keys=ON;")
    return _thread_local.conn


@contextmanager
def get_conn():
    """Context manager that yields a connection and commits on success."""
    conn = _get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _row_to_dict(row, cursor=None) -> dict:
    """Convert a database row to dict. Works with both sqlite3.Row and libsql rows."""
    if row is None:
        return None
    # sqlite3.Row supports dict() conversion
    try:
        return dict(row)
    except (TypeError, ValueError):
        pass
    # libsql rows may be plain tuples — use the cursor's column description
    if cursor is not None and getattr(cursor, "description", None):
        cols = [d[0] for d in cursor.description]
        return dict(zip(cols, row))
    if hasattr(row, "keys"):
        return {k: row[k] for k in row.keys()}
    return dict(row)


def _fetch_one(conn, query, params=()):
    cur = conn.execute(query, params)
    row = cur.fetchone()
    return _row_to_dict(row, cur) if row else None


def _fetch_all(conn, query, params=()):
    cur = conn.execute(query, params)
    rows = cur.fetchall()
    return [_row_to_dict(row, cur) for row in rows]


# ── Schema ────────────────────────────────────────────────────────

_DEFAULT_HABITS = ["B", "NM", "Trio", "FMF", "SR", "P", "SM"]


def init_db():
    """Create tables if they don't exist."""
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS habits (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT NOT NULL,
                value      REAL,
                position   INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notes (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                title      TEXT NOT NULL,
                content    TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_plan (
                id         INTEGER PRIMARY KEY CHECK (id = 1),
                content    TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stopwatches (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT NOT NULL,
                elapsed_ms INTEGER NOT NULL DEFAULT 0,
                running    INTEGER NOT NULL DEFAULT 0,
                started_at INTEGER,
                position   INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS main_trackers (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT NOT NULL,
                value      REAL,
                position   INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_totals (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                date       TEXT NOT NULL UNIQUE,
                value      REAL NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('multiplier_divisor', '20')")
        conn.execute("INSERT OR IGNORE INTO daily_plan (id, content) VALUES (1, '')")
        # Seed default habits on a fresh database
        count = conn.execute("SELECT COUNT(*) FROM habits").fetchone()[0]
        if count == 0:
            for i, name in enumerate(_DEFAULT_HABITS):
                conn.execute(
                    "INSERT INTO habits (name, position) VALUES (?, ?)",
                    (name, i)
                )


# ── Habits ────────────────────────────────────────────────────────

def get_habits() -> list[dict]:
    with get_conn() as conn:
        return _fetch_all(
            conn,
            "SELECT id, name, value FROM habits ORDER BY position, id"
        )


def create_habit(name: str) -> dict:
    with get_conn() as conn:
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM habits"
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO habits (name, position) VALUES (?, ?)", (name, pos)
        )
        return _fetch_one(conn, "SELECT id, name, value FROM habits WHERE id = ?", (cur.lastrowid,))


def rename_habit(habit_id: int, name: str) -> dict | None:
    """Rename a habit."""
    with get_conn() as conn:
        conn.execute("UPDATE habits SET name = ? WHERE id = ?", (name, habit_id))
        return _fetch_one(conn, "SELECT id, name, value FROM habits WHERE id = ?", (habit_id,))

# ── Main trackers (main score list) ───────────────────────────────

def get_main_trackers() -> list[dict]:
    with get_conn() as conn:
        return _fetch_all(
            conn,
            "SELECT id, name, value FROM main_trackers ORDER BY position, id"
        )


def create_main_tracker(name: str) -> dict:
    with get_conn() as conn:
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM main_trackers"
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO main_trackers (name, position) VALUES (?, ?)", (name, pos)
        )
        return _fetch_one(conn, "SELECT id, name, value FROM main_trackers WHERE id = ?", (cur.lastrowid,))


def rename_main_tracker(tracker_id: int, name: str) -> dict | None:
    with get_conn() as conn:
        conn.execute("UPDATE main_trackers SET name = ? WHERE id = ?", (name, tracker_id))
        return _fetch_one(conn, "SELECT id, name, value FROM main_trackers WHERE id = ?", (tracker_id,))


def set_main_tracker_value(tracker_id: int, value: float | None) -> dict | None:
    with get_conn() as conn:
        conn.execute("UPDATE main_trackers SET value = ? WHERE id = ?", (value, tracker_id))
        return _fetch_one(conn, "SELECT id, name, value FROM main_trackers WHERE id = ?", (tracker_id,))


def delete_main_tracker(tracker_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM main_trackers WHERE id = ?", (tracker_id,))
        return cur.rowcount > 0


def reset_main_trackers() -> int:
    """Clear all main tracker values (trackers themselves are kept)."""
    with get_conn() as conn:
        cur = conn.execute("UPDATE main_trackers SET value = NULL")
        return cur.rowcount


# ── Settings (custom multiplier divisor) ──────────────────────────

def get_setting(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = _fetch_one(conn, "SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

# ── Daily total history (logs) ────────────────────────────────────

def get_daily_totals() -> list[dict]:
    """All saved daily TOTAL scores, newest first."""
    with get_conn() as conn:
        return _fetch_all(conn, "SELECT id, date, value FROM daily_totals ORDER BY date DESC")


def save_daily_total(date: str, value: float) -> dict:
    """Insert or update the TOTAL score for a given date (one entry per day)."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO daily_totals (date, value, updated_at) VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(date) DO UPDATE SET value = excluded.value, updated_at = datetime('now')",
            (date, value)
        )
        return _fetch_one(conn, "SELECT id, date, value FROM daily_totals WHERE date = ?", (date,))


def update_daily_total(entry_id: int, value: float) -> dict | None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE daily_totals SET value = ?, updated_at = datetime('now') WHERE id = ?",
            (value, entry_id)
        )
        return _fetch_one(conn, "SELECT id, date, value FROM daily_totals WHERE id = ?", (entry_id,))


def delete_daily_total(entry_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM daily_totals WHERE id = ?", (entry_id,))
        return cur.rowcount > 0


# ── Settings (custom multiplier divisor) ──────────────────────────

def set_setting(key: str, value: str) -> str:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value)
        )
        return value


# ── Notes CRUD ────────────────────────────────────────────────────

def create_note(title: str, content: str = "") -> dict:
    """Create a new note."""
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO notes (title, content) VALUES (?, ?)",
            (title, content)
        )
        return _fetch_one(conn, "SELECT * FROM notes WHERE id = ?", (cur.lastrowid,))


def get_all_notes() -> list[dict]:
    """Get all notes, ordered by most recently updated."""
    with get_conn() as conn:
        return _fetch_all(conn, "SELECT * FROM notes ORDER BY updated_at DESC")


def get_note(note_id: int) -> dict | None:
    with get_conn() as conn:
        return _fetch_one(conn, "SELECT * FROM notes WHERE id = ?", (note_id,))


def update_note(note_id: int, title: str | None = None,
                content: str | None = None) -> dict | None:
    """Update a note. Only provided fields are changed."""
    sets = []
    params = []
    if title is not None:
        sets.append("title = ?")
        params.append(title)
    if content is not None:
        sets.append("content = ?")
        params.append(content)
    if not sets:
        return get_note(note_id)
    sets.append("updated_at = datetime('now')")
    params.append(note_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE notes SET {', '.join(sets)} WHERE id = ?", params)
        return _fetch_one(conn, "SELECT * FROM notes WHERE id = ?", (note_id,))


def delete_note(note_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
        return cur.rowcount > 0


def search_notes(query: str) -> list[dict]:
    """Search notes by title or content."""
    pattern = f"%{query}%"
    with get_conn() as conn:
        return _fetch_all(
            conn,
            "SELECT * FROM notes WHERE title LIKE ? OR content LIKE ? ORDER BY updated_at DESC",
            (pattern, pattern)
        )


def get_daily_plan() -> str:
    """Return today's daily plan text ('' if none saved)."""
    with get_conn() as conn:
        row = _fetch_one(conn, "SELECT content FROM daily_plan WHERE id = 1")
        return row["content"] if row else ""


def set_daily_plan(text: str) -> str:
    """Save the daily plan text (single-row upsert)."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO daily_plan (id, content, updated_at) VALUES (1, ?, datetime('now')) "
            "ON CONFLICT(id) DO UPDATE SET content = excluded.content, updated_at = datetime('now')",
            (text,)
        )
        return text


# ── Stopwatches ───────────────────────────────────────────────────
# Timing model: elapsed_ms holds accumulated time while paused;
# started_at (epoch ms) marks when a running stopwatch was last started.
# Elapsed = elapsed_ms + (now - started_at) while running — accurate
# across reloads and devices.

def _now_ms() -> int:
    import time
    return int(time.time() * 1000)


def get_stopwatches() -> list[dict]:
    now = _now_ms()
    with get_conn() as conn:
        rows = _fetch_all(
            conn,
            "SELECT id, name, elapsed_ms, running, started_at FROM stopwatches ORDER BY position, id"
        )
    for r in rows:
        r["running"] = bool(r["running"])
        r["current_ms"] = int(r["elapsed_ms"]) + (now - int(r["started_at"])) if r["running"] else int(r["elapsed_ms"])
    return rows


def create_stopwatch(name: str) -> dict:
    now = _now_ms()
    with get_conn() as conn:
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM stopwatches"
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO stopwatches (name, elapsed_ms, running, started_at, position) "
            "VALUES (?, 0, 0, NULL, ?)",
            (name, pos)
        )
        return {"id": cur.lastrowid, "name": name, "elapsed_ms": 0,
                "running": False, "started_at": None, "current_ms": 0}


def rename_stopwatch(sw_id: int, name: str) -> dict | None:
    with get_conn() as conn:
        conn.execute("UPDATE stopwatches SET name = ? WHERE id = ?", (name, sw_id))
        cur = conn.execute("SELECT id, name FROM stopwatches WHERE id = ?", (sw_id,))
        row = cur.fetchone()
        return _row_to_dict(row, cur) if row else None


def delete_stopwatch(sw_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM stopwatches WHERE id = ?", (sw_id,))
        return cur.rowcount > 0


def start_stopwatch(sw_id: int) -> dict | None:
    now = _now_ms()
    with get_conn() as conn:
        conn.execute(
            "UPDATE stopwatches SET running = 1, started_at = ? WHERE id = ?",
            (now, sw_id)
        )
        sw = _fetch_one(
            conn, "SELECT id, name, elapsed_ms, running, started_at FROM stopwatches WHERE id = ?", (sw_id,)
        )
        if sw:
            sw["running"] = bool(sw["running"])
        return sw


def pause_stopwatch(sw_id: int) -> dict | None:
    now = _now_ms()
    with get_conn() as conn:
        row = _fetch_one(conn, "SELECT elapsed_ms, running, started_at FROM stopwatches WHERE id = ?", (sw_id,))
        if not row:
            return None
        elapsed = int(row["elapsed_ms"])
        if row["running"] and row["started_at"]:
            elapsed += now - int(row["started_at"])
        conn.execute(
            "UPDATE stopwatches SET elapsed_ms = ?, running = 0, started_at = NULL WHERE id = ?",
            (elapsed, sw_id)
        )
        return {"id": sw_id, "elapsed_ms": elapsed, "running": False,
                "started_at": None, "current_ms": elapsed}


def reset_stopwatch(sw_id: int) -> dict | None:
    now = _now_ms()
    with get_conn() as conn:
        row = _fetch_one(conn, "SELECT name, running FROM stopwatches WHERE id = ?", (sw_id,))
        if not row:
            return None
        running = bool(row["running"])
        conn.execute(
            "UPDATE stopwatches SET elapsed_ms = 0, started_at = ? WHERE id = ?",
            (now if running else None, sw_id)
        )
        return {"id": sw_id, "name": row["name"], "elapsed_ms": 0, "running": running,
                "started_at": now if running else None, "current_ms": 0}


def set_habit_value(habit_id: int, value: float | None) -> dict | None:
    with get_conn() as conn:
        conn.execute("UPDATE habits SET value = ? WHERE id = ?", (value, habit_id))
        return _fetch_one(conn, "SELECT id, name, value FROM habits WHERE id = ?", (habit_id,))


def delete_habit(habit_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM habits WHERE id = ?", (habit_id,))
        return cur.rowcount > 0


def reset_habits() -> int:
    """Clear all habit values (habits themselves are kept)."""
    with get_conn() as conn:
        cur = conn.execute("UPDATE habits SET value = NULL")
        return cur.rowcount
