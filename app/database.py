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
import time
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

# Cached per-profile state (see get_state). Any write clears it.
_STATE_CACHE: dict[int, tuple[float, dict]] = {}
STATE_TTL = 15.0   # seconds; keeps another device's changes from going stale too long

# Cached profile list (see get_profiles). Any write clears it.
_PROFILES_CACHE: tuple[float, list[dict]] | None = None

# Profile ids known to exist, so requests don't spend a round trip verifying them.
_KNOWN_PROFILES: set[int] = set()

_conn_lock = threading.RLock()
_conn = None


def _get_conn():
    """The single shared database connection, opened on first use.

    A shared connection keeps the (remote) connection handshake to once per
    process instead of once per worker thread, which was a large part of the
    per-request latency. All access is serialised by get_conn().
    """
    global _conn
    if _conn is None:
        with _conn_lock:
            if _conn is None:
                if _USE_TURSO:
                    _conn = libsql.connect(_turso_url, auth_token=_turso_token)
                else:
                    os.makedirs(os.path.dirname(_LOCAL_DB), exist_ok=True)
                    _conn = sqlite3.connect(_LOCAL_DB, check_same_thread=False)
                    _conn.row_factory = sqlite3.Row
                    _conn.execute("PRAGMA journal_mode=WAL;")
                    _conn.execute("PRAGMA foreign_keys=ON;")
    return _conn


@contextmanager
def get_conn(commit: bool = True):
    """Yield the shared connection, serialised by a lock.

    Reads pass commit=False: on a remote database every extra round trip is
    expensive, and committing a read buys nothing. Writes commit and drop the
    cached profile list/state so the next read is fresh.
    """
    global _PROFILES_CACHE
    with _conn_lock:
        conn = _get_conn()
        try:
            yield conn
            if commit:
                conn.commit()
                _STATE_CACHE.clear()
                _PROFILES_CACHE = None
        except Exception:
            if commit:
                conn.rollback()
            raise


def _row_to_dict(row, cursor=None) -> dict:
    """Convert a database row to dict. Works with both sqlite3.Row and libsql rows.

    Column names are taken from the cursor description FIRST. libsql returns
    plain tuples, and `dict(row)` on a tuple does not always raise: a row such
    as `('20',)` is happily turned into `{'2': '0'}` (the 2-character string
    looks like a key/value pair), which silently loses the real column names.
    """
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    description = getattr(cursor, "description", None) if cursor is not None else None
    if description:
        cols = [d[0] for d in description]
        try:
            if len(cols) == len(row):
                return dict(zip(cols, row))
        except TypeError:
            pass
    # Fallbacks for row objects that carry their own keys (e.g. sqlite3.Row)
    try:
        return dict(row)
    except (TypeError, ValueError):
        pass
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
_DEFAULT_PROFILE_NAME = "Main"
_DEFAULT_DIVISOR = "20"

# Tables that hold per-profile data.
_PROFILE_TABLES = (
    "habits", "main_trackers", "stopwatches", "notes",
    "daily_totals", "settings", "daily_plan",
)

_DDL_DAILY_TOTALS = """
    CREATE TABLE IF NOT EXISTS daily_totals (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        profile_id INTEGER NOT NULL DEFAULT 1,
        date       TEXT NOT NULL,
        value      REAL NOT NULL,
        multiplier REAL,
        comment    TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
"""

_DDL_SETTINGS = """
    CREATE TABLE IF NOT EXISTS settings (
        profile_id INTEGER NOT NULL DEFAULT 1,
        key        TEXT NOT NULL,
        value      TEXT NOT NULL
    )
"""

_DDL_DAILY_PLAN = """
    CREATE TABLE IF NOT EXISTS daily_plan (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        profile_id INTEGER NOT NULL DEFAULT 1,
        content    TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
"""


def _table_exists(conn, table: str) -> bool:
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    )
    return cur.fetchone() is not None


def _column_exists(conn, table: str, column: str) -> bool:
    cur = conn.execute(f"PRAGMA table_info({table})")
    for row in cur.fetchall():
        try:
            name = row[1]          # works for sqlite3.Row and plain tuples
        except (IndexError, TypeError):
            name = None
        if name == column:
            return True
    return False


def _add_column_if_missing(conn, table: str, column: str, decl: str):
    """Add a column to an existing table (used for small additive upgrades)."""
    if _table_exists(conn, table) and not _column_exists(conn, table, column):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


# What the current version of the app needs, used as a one-read schema check so
# start-up doesn't spend dozens of remote round trips re-running DDL.
_SCHEMA_TABLES = {
    "profiles": ("name",),
    "habits": ("profile_id",),
    "main_trackers": ("profile_id",),
    "stopwatches": ("profile_id",),
    "notes": ("profile_id",),
    "daily_totals": ("profile_id", "multiplier", "comment"),
    "settings": ("profile_id",),
    "daily_plan": ("profile_id",),
}
_REQUIRED_INDEXES = (
    "idx_daily_totals_profile_date",
    "idx_settings_profile_key",
    "idx_daily_plan_profile",
)


def _schema_is_current(conn) -> bool:
    """Single read: does the database already match this app version?"""
    rows = _fetch_all(
        conn, "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'index')"
    )
    tables = {r["name"]: (r["sql"] or "").lower() for r in rows if r["type"] == "table"}
    indexes = {r["name"] for r in rows if r["type"] == "index"}
    for table, columns in _SCHEMA_TABLES.items():
        sql = tables.get(table)
        if sql is None or any(col not in sql for col in columns):
            return False
    return all(name in indexes for name in _REQUIRED_INDEXES)


def _migrate_to_profiles(conn):
    """Upgrade a pre-profiles database.

    Every row that already exists is attached to profile 1, so the current
    account keeps all of its data. Tables whose uniqueness rules changed
    (daily_totals, settings, daily_plan) are rebuilt; the rest just get a
    profile_id column.
    """
    for table in ("habits", "main_trackers", "stopwatches", "notes"):
        if _table_exists(conn, table) and not _column_exists(conn, table, "profile_id"):
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN profile_id INTEGER NOT NULL DEFAULT 1"
            )

    rebuilds = (
        ("daily_totals", _DDL_DAILY_TOTALS,
         "INSERT INTO daily_totals (id, profile_id, date, value, created_at, updated_at) "
         "SELECT id, 1, date, value, created_at, updated_at FROM _legacy_daily_totals"),
        ("settings", _DDL_SETTINGS,
         "INSERT INTO settings (profile_id, key, value) "
         "SELECT 1, key, value FROM _legacy_settings"),
        ("daily_plan", _DDL_DAILY_PLAN,
         "INSERT INTO daily_plan (id, profile_id, content, updated_at) "
         "SELECT id, 1, content, updated_at FROM _legacy_daily_plan"),
    )
    for table, ddl, copy_sql in rebuilds:
        if not _table_exists(conn, table) or _column_exists(conn, table, "profile_id"):
            continue
        legacy = f"_legacy_{table}"
        # A leftover legacy table can only come from a migration interrupted
        # after the rename; its rows were already copied.
        conn.execute(f"DROP TABLE IF EXISTS {legacy}")
        conn.execute(f"ALTER TABLE {table} RENAME TO {legacy}")
        conn.execute(ddl)
        conn.execute(copy_sql)
        conn.execute(f"DROP TABLE {legacy}")


def init_db():
    """Create tables if they don't exist and migrate older databases."""
    # Fast path: one read tells us whether anything needs doing at all.
    with get_conn(commit=False) as conn:
        if _schema_is_current(conn):
            invalidate_state()
            return

    with get_conn() as conn:
        # ── Profiles ──
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profiles (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        if conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] == 0:
            conn.execute("INSERT INTO profiles (name) VALUES (?)", (_DEFAULT_PROFILE_NAME,))

        # ── Profile-scoped data tables ──
        conn.execute("""
            CREATE TABLE IF NOT EXISTS habits (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL DEFAULT 1,
                name       TEXT NOT NULL,
                value      REAL,
                position   INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notes (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL DEFAULT 1,
                title      TEXT NOT NULL,
                content    TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute(_DDL_DAILY_PLAN)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stopwatches (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL DEFAULT 1,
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
                profile_id INTEGER NOT NULL DEFAULT 1,
                name       TEXT NOT NULL,
                value      REAL,
                position   INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute(_DDL_DAILY_TOTALS)
        conn.execute(_DDL_SETTINGS)

        # Older databases: attach everything that exists to profile 1.
        _migrate_to_profiles(conn)

        # Additive upgrades (databases created before the multiplier-only log).
        _add_column_if_missing(conn, "daily_totals", "multiplier", "REAL")
        _add_column_if_missing(conn, "daily_totals", "comment", "TEXT")

        # ── Uniqueness (per profile) + lookup indexes ──
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_totals_profile_date "
                     "ON daily_totals (profile_id, date)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_settings_profile_key "
                     "ON settings (profile_id, key)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_plan_profile "
                     "ON daily_plan (profile_id)")
        for table in ("habits", "main_trackers", "stopwatches", "notes"):
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_profile ON {table} (profile_id)")

        # ── Per-profile defaults ──
        conn.execute(
            "INSERT OR IGNORE INTO settings (profile_id, key, value) "
            "SELECT id, 'multiplier_divisor', ? FROM profiles",
            (_DEFAULT_DIVISOR,)
        )
        conn.execute("INSERT OR IGNORE INTO daily_plan (profile_id, content) "
                     "SELECT id, '' FROM profiles")

        # Seed default habits only on a brand-new database (first profile)
        habit_count = conn.execute("SELECT COUNT(*) FROM habits").fetchone()[0]
        profile_count = conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
        if habit_count == 0 and profile_count == 1:
            for i, name in enumerate(_DEFAULT_HABITS):
                conn.execute(
                    "INSERT INTO habits (profile_id, name, position) VALUES (1, ?, ?)",
                    (name, i)
                )


# ── Profiles ──────────────────────────────────────────────────────

def get_profiles() -> list[dict]:
    """All profiles (cached briefly; any write refreshes it)."""
    global _PROFILES_CACHE
    cached = _PROFILES_CACHE
    if cached and cached[0] > time.time():
        return cached[1]
    with get_conn(commit=False) as conn:
        rows = _fetch_all(conn, "SELECT id, name, created_at FROM profiles ORDER BY id")
    _KNOWN_PROFILES.clear()
    _KNOWN_PROFILES.update(r["id"] for r in rows)
    _PROFILES_CACHE = (time.time() + STATE_TTL, rows)
    return rows


def profile_exists(profile_id: int) -> bool:
    """True if the profile exists — answered from memory when already known,
    so requests don't spend a remote round trip verifying it."""
    if profile_id in _KNOWN_PROFILES:
        return True
    with get_conn(commit=False) as conn:
        row = _fetch_one(conn, "SELECT id FROM profiles WHERE id = ?", (profile_id,))
    if row:
        _KNOWN_PROFILES.add(profile_id)
    return bool(row)


def get_profile(profile_id: int) -> dict | None:
    with get_conn(commit=False) as conn:
        return _fetch_one(
            conn, "SELECT id, name, created_at FROM profiles WHERE id = ?", (profile_id,)
        )


def create_profile(name: str) -> dict:
    """Create a clean, empty profile: no trackers, logs, stopwatches, notes or plan."""
    with get_conn() as conn:
        cur = conn.execute("INSERT INTO profiles (name) VALUES (?)", (name,))
        pid = cur.lastrowid
        conn.execute(
            "INSERT OR IGNORE INTO settings (profile_id, key, value) "
            "VALUES (?, 'multiplier_divisor', ?)",
            (pid, _DEFAULT_DIVISOR)
        )
        conn.execute(
            "INSERT OR IGNORE INTO daily_plan (profile_id, content) VALUES (?, '')", (pid,)
        )
        _KNOWN_PROFILES.add(pid)
        return _fetch_one(conn, "SELECT id, name, created_at FROM profiles WHERE id = ?", (pid,))


def rename_profile(profile_id: int, name: str) -> dict | None:
    with get_conn() as conn:
        conn.execute("UPDATE profiles SET name = ? WHERE id = ?", (name, profile_id))
        return _fetch_one(
            conn, "SELECT id, name, created_at FROM profiles WHERE id = ?", (profile_id,)
        )


def delete_profile(profile_id: int) -> bool:
    """Delete a profile together with all of its data."""
    with get_conn() as conn:
        for table in _PROFILE_TABLES:
            if _table_exists(conn, table):
                conn.execute(f"DELETE FROM {table} WHERE profile_id = ?", (profile_id,))
        cur = conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
        _KNOWN_PROFILES.discard(profile_id)
        return cur.rowcount > 0


# ── Habits ────────────────────────────────────────────────────────

def get_habits(profile_id: int = 1) -> list[dict]:
    with get_conn(commit=False) as conn:
        return _fetch_all(
            conn,
            "SELECT id, name, value FROM habits WHERE profile_id = ? ORDER BY position, id",
            (profile_id,)
        )


def create_habit(name: str, profile_id: int = 1) -> dict:
    with get_conn() as conn:
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM habits WHERE profile_id = ?",
            (profile_id,)
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO habits (profile_id, name, position) VALUES (?, ?, ?)",
            (profile_id, name, pos)
        )
        return _fetch_one(conn, "SELECT id, name, value FROM habits WHERE id = ?", (cur.lastrowid,))


def rename_habit(habit_id: int, name: str, profile_id: int = 1) -> dict | None:
    """Rename a habit."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE habits SET name = ? WHERE id = ? AND profile_id = ?",
            (name, habit_id, profile_id)
        )
        return _fetch_one(
            conn, "SELECT id, name, value FROM habits WHERE id = ? AND profile_id = ?",
            (habit_id, profile_id)
        )

# ── Main trackers (main score list) ───────────────────────────────

def get_main_trackers(profile_id: int = 1) -> list[dict]:
    with get_conn(commit=False) as conn:
        return _fetch_all(
            conn,
            "SELECT id, name, value FROM main_trackers "
            "WHERE profile_id = ? ORDER BY position, id",
            (profile_id,)
        )


def create_main_tracker(name: str, profile_id: int = 1) -> dict:
    with get_conn() as conn:
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM main_trackers WHERE profile_id = ?",
            (profile_id,)
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO main_trackers (profile_id, name, position) VALUES (?, ?, ?)",
            (profile_id, name, pos)
        )
        return _fetch_one(conn, "SELECT id, name, value FROM main_trackers WHERE id = ?", (cur.lastrowid,))


def rename_main_tracker(tracker_id: int, name: str, profile_id: int = 1) -> dict | None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE main_trackers SET name = ? WHERE id = ? AND profile_id = ?",
            (name, tracker_id, profile_id)
        )
        return _fetch_one(
            conn, "SELECT id, name, value FROM main_trackers WHERE id = ? AND profile_id = ?",
            (tracker_id, profile_id)
        )


def set_main_tracker_value(tracker_id: int, value: float | None, profile_id: int = 1) -> dict | None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE main_trackers SET value = ? WHERE id = ? AND profile_id = ?",
            (value, tracker_id, profile_id)
        )
        return _fetch_one(
            conn, "SELECT id, name, value FROM main_trackers WHERE id = ? AND profile_id = ?",
            (tracker_id, profile_id)
        )


def delete_main_tracker(tracker_id: int, profile_id: int = 1) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM main_trackers WHERE id = ? AND profile_id = ?",
            (tracker_id, profile_id)
        )
        return cur.rowcount > 0


def reset_main_trackers(profile_id: int = 1) -> int:
    """Clear all main tracker values of a profile (trackers themselves are kept)."""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE main_trackers SET value = NULL WHERE profile_id = ?", (profile_id,)
        )
        return cur.rowcount


# ── Settings (custom multiplier divisor) ──────────────────────────

def get_setting(key: str, default: str = "", profile_id: int = 1) -> str:
    with get_conn(commit=False) as conn:
        row = _fetch_one(
            conn, "SELECT value FROM settings WHERE profile_id = ? AND key = ?",
            (profile_id, key)
        )
        return row["value"] if row else default


# ── Daily total history (logs) ────────────────────────────────────

def get_daily_totals(profile_id: int = 1) -> list[dict]:
    """All saved daily TOTAL scores of a profile, newest first.

    Each entry has `value` (the TOTAL), `multiplier` (the raw multiplier total,
    NULL for entries saved before that was tracked) and `comment` (free text,
    '' or NULL when there is none).
    """
    with get_conn(commit=False) as conn:
        return _fetch_all(
            conn,
            "SELECT id, date, value, multiplier, comment FROM daily_totals "
            "WHERE profile_id = ? ORDER BY date DESC",
            (profile_id,)
        )


def save_daily_total(date: str, value: float, profile_id: int = 1,
                     multiplier: float | None = None,
                     comment: str | None = None) -> dict:
    """Insert or update the scores for a given date (one entry per day, per profile).

    `multiplier` and `comment` are only overwritten when a value is supplied
    (None = keep), so saving a day without them never erases what was logged.
    """
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO daily_totals (profile_id, date, value, multiplier, comment, updated_at) "
            "VALUES (?, ?, ?, ?, ?, datetime('now')) "
            "ON CONFLICT(profile_id, date) DO UPDATE SET "
            "value = excluded.value, "
            "multiplier = COALESCE(excluded.multiplier, daily_totals.multiplier), "
            "comment = COALESCE(excluded.comment, daily_totals.comment), "
            "updated_at = datetime('now')",
            (profile_id, date, value, multiplier, comment)
        )
        return _fetch_one(
            conn,
            "SELECT id, date, value, multiplier, comment FROM daily_totals "
            "WHERE profile_id = ? AND date = ?",
            (profile_id, date)
        )


def update_daily_total(entry_id: int, value: float | None = None,
                       date: str | None = None, multiplier: float | None = None,
                       comment: str | None = None, profile_id: int = 1) -> dict | None:
    """Update a log entry's value, date, multiplier total and/or comment.

    Raises ValueError('duplicate_date') when `date` is already used by another
    entry of the same profile (there is one log per day). Returns None if the
    entry does not belong to the profile. Fields left as None stay unchanged;
    an empty `comment` clears the stored one.
    """
    with get_conn() as conn:
        row = _fetch_one(
            conn,
            "SELECT id, date, value, multiplier, comment FROM daily_totals "
            "WHERE id = ? AND profile_id = ?",
            (entry_id, profile_id)
        )
        if not row:
            return None
        new_value = row["value"] if value is None else value
        new_date = row["date"] if date is None else date
        new_multiplier = row["multiplier"] if multiplier is None else multiplier
        new_comment = row["comment"] if comment is None else comment
        if date is not None and date != row["date"]:
            clash = _fetch_one(
                conn,
                "SELECT id FROM daily_totals WHERE profile_id = ? AND date = ? AND id != ?",
                (profile_id, date, entry_id)
            )
            if clash:
                raise ValueError("duplicate_date")
        conn.execute(
            "UPDATE daily_totals SET value = ?, date = ?, multiplier = ?, comment = ?, "
            "updated_at = datetime('now') WHERE id = ? AND profile_id = ?",
            (new_value, new_date, new_multiplier, new_comment, entry_id, profile_id)
        )
        return _fetch_one(
            conn,
            "SELECT id, date, value, multiplier, comment FROM daily_totals "
            "WHERE id = ? AND profile_id = ?",
            (entry_id, profile_id)
        )


def delete_daily_total(entry_id: int, profile_id: int = 1) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM daily_totals WHERE id = ? AND profile_id = ?",
            (entry_id, profile_id)
        )
        return cur.rowcount > 0


# ── Settings (custom multiplier divisor) ──────────────────────────

def set_setting(key: str, value: str, profile_id: int = 1) -> str:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (profile_id, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(profile_id, key) DO UPDATE SET value = excluded.value",
            (profile_id, key, value)
        )
        return value


# ── Notes CRUD ────────────────────────────────────────────────────

def create_note(title: str, content: str = "", profile_id: int = 1) -> dict:
    """Create a new note."""
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO notes (profile_id, title, content) VALUES (?, ?, ?)",
            (profile_id, title, content)
        )
        return _fetch_one(conn, "SELECT * FROM notes WHERE id = ?", (cur.lastrowid,))


def get_all_notes(profile_id: int = 1) -> list[dict]:
    """Get all notes of a profile, ordered by most recently updated."""
    with get_conn(commit=False) as conn:
        return _fetch_all(
            conn, "SELECT * FROM notes WHERE profile_id = ? ORDER BY updated_at DESC",
            (profile_id,)
        )


def get_note(note_id: int, profile_id: int = 1) -> dict | None:
    with get_conn(commit=False) as conn:
        return _fetch_one(
            conn, "SELECT * FROM notes WHERE id = ? AND profile_id = ?",
            (note_id, profile_id)
        )


def update_note(note_id: int, title: str | None = None,
                content: str | None = None, profile_id: int = 1) -> dict | None:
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
        return get_note(note_id, profile_id)
    sets.append("updated_at = datetime('now')")
    params.extend([note_id, profile_id])
    with get_conn() as conn:
        conn.execute(
            f"UPDATE notes SET {', '.join(sets)} WHERE id = ? AND profile_id = ?", params
        )
        return _fetch_one(
            conn, "SELECT * FROM notes WHERE id = ? AND profile_id = ?",
            (note_id, profile_id)
        )


def delete_note(note_id: int, profile_id: int = 1) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM notes WHERE id = ? AND profile_id = ?", (note_id, profile_id)
        )
        return cur.rowcount > 0


def search_notes(query: str, profile_id: int = 1) -> list[dict]:
    """Search notes by title or content."""
    pattern = f"%{query}%"
    with get_conn(commit=False) as conn:
        return _fetch_all(
            conn,
            "SELECT * FROM notes WHERE profile_id = ? "
            "AND (title LIKE ? OR content LIKE ?) ORDER BY updated_at DESC",
            (profile_id, pattern, pattern)
        )


def get_daily_plan(profile_id: int = 1) -> str:
    """Return a profile's daily plan text ('' if none saved)."""
    with get_conn(commit=False) as conn:
        row = _fetch_one(
            conn, "SELECT content FROM daily_plan WHERE profile_id = ?", (profile_id,)
        )
        return row["content"] if row else ""


def set_daily_plan(text: str, profile_id: int = 1) -> str:
    """Save the daily plan text (one row per profile, upsert)."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO daily_plan (profile_id, content, updated_at) "
            "VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(profile_id) DO UPDATE SET "
            "content = excluded.content, updated_at = datetime('now')",
            (profile_id, text)
        )
        return text


# ── Stopwatches ───────────────────────────────────────────────────
# Timing model: elapsed_ms holds accumulated time while paused;
# started_at (epoch ms) marks when a running stopwatch was last started.
# Elapsed = elapsed_ms + (now - started_at) while running — accurate
# across reloads and devices.

def _now_ms() -> int:
    return int(time.time() * 1000)


def get_stopwatches(profile_id: int = 1) -> list[dict]:
    now = _now_ms()
    with get_conn(commit=False) as conn:
        rows = _fetch_all(
            conn,
            "SELECT id, name, elapsed_ms, running, started_at FROM stopwatches "
            "WHERE profile_id = ? ORDER BY position, id",
            (profile_id,)
        )
    for r in rows:
        r["running"] = bool(r["running"])
        r["current_ms"] = int(r["elapsed_ms"]) + (now - int(r["started_at"])) if r["running"] else int(r["elapsed_ms"])
    return rows


def create_stopwatch(name: str, profile_id: int = 1) -> dict:
    with get_conn() as conn:
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 FROM stopwatches WHERE profile_id = ?",
            (profile_id,)
        ).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO stopwatches (profile_id, name, elapsed_ms, running, started_at, position) "
            "VALUES (?, ?, 0, 0, NULL, ?)",
            (profile_id, name, pos)
        )
        return {"id": cur.lastrowid, "name": name, "elapsed_ms": 0,
                "running": False, "started_at": None, "current_ms": 0}


def rename_stopwatch(sw_id: int, name: str, profile_id: int = 1) -> dict | None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE stopwatches SET name = ? WHERE id = ? AND profile_id = ?",
            (name, sw_id, profile_id)
        )
        return _fetch_one(
            conn, "SELECT id, name FROM stopwatches WHERE id = ? AND profile_id = ?",
            (sw_id, profile_id)
        )


def delete_stopwatch(sw_id: int, profile_id: int = 1) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM stopwatches WHERE id = ? AND profile_id = ?", (sw_id, profile_id)
        )
        return cur.rowcount > 0


def start_stopwatch(sw_id: int, profile_id: int = 1) -> dict | None:
    now = _now_ms()
    with get_conn() as conn:
        conn.execute(
            "UPDATE stopwatches SET running = 1, started_at = ? WHERE id = ? AND profile_id = ?",
            (now, sw_id, profile_id)
        )
        sw = _fetch_one(
            conn,
            "SELECT id, name, elapsed_ms, running, started_at FROM stopwatches "
            "WHERE id = ? AND profile_id = ?",
            (sw_id, profile_id)
        )
        if sw:
            sw["running"] = bool(sw["running"])
        return sw


def pause_stopwatch(sw_id: int, profile_id: int = 1) -> dict | None:
    now = _now_ms()
    with get_conn() as conn:
        row = _fetch_one(
            conn, "SELECT elapsed_ms, running, started_at FROM stopwatches "
                  "WHERE id = ? AND profile_id = ?",
            (sw_id, profile_id)
        )
        if not row:
            return None
        elapsed = int(row["elapsed_ms"])
        if row["running"] and row["started_at"]:
            elapsed += now - int(row["started_at"])
        conn.execute(
            "UPDATE stopwatches SET elapsed_ms = ?, running = 0, started_at = NULL "
            "WHERE id = ? AND profile_id = ?",
            (elapsed, sw_id, profile_id)
        )
        return {"id": sw_id, "elapsed_ms": elapsed, "running": False,
                "started_at": None, "current_ms": elapsed}


def reset_stopwatch(sw_id: int, profile_id: int = 1) -> dict | None:
    now = _now_ms()
    with get_conn() as conn:
        row = _fetch_one(
            conn, "SELECT name, running FROM stopwatches WHERE id = ? AND profile_id = ?",
            (sw_id, profile_id)
        )
        if not row:
            return None
        running = bool(row["running"])
        conn.execute(
            "UPDATE stopwatches SET elapsed_ms = 0, started_at = ? "
            "WHERE id = ? AND profile_id = ?",
            (now if running else None, sw_id, profile_id)
        )
        return {"id": sw_id, "name": row["name"], "elapsed_ms": 0, "running": running,
                "started_at": now if running else None, "current_ms": 0}


def set_habit_value(habit_id: int, value: float | None, profile_id: int = 1) -> dict | None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE habits SET value = ? WHERE id = ? AND profile_id = ?",
            (value, habit_id, profile_id)
        )
        return _fetch_one(
            conn, "SELECT id, name, value FROM habits WHERE id = ? AND profile_id = ?",
            (habit_id, profile_id)
        )


def delete_habit(habit_id: int, profile_id: int = 1) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM habits WHERE id = ? AND profile_id = ?", (habit_id, profile_id)
        )
        return cur.rowcount > 0


def reset_habits(profile_id: int = 1) -> int:
    """Clear all habit values of a profile (habits themselves are kept)."""
    with get_conn() as conn:
        cur = conn.execute("UPDATE habits SET value = NULL WHERE profile_id = ?", (profile_id,))
        return cur.rowcount


# ── Whole-profile state (one round trip) ──────────────────────────
# The UI needs habits, trackers, logs, stopwatches, settings and the plan on
# every load. Fetching them one endpoint at a time made the app unusable over
# a remote database (~600 ms per round trip), so they are read with a single
# query and cached briefly.

_STATE_QUERY = """
    SELECT 'habits' AS kind, id, name, value, NULL AS text1, NULL AS real1, NULL AS text2,
           position AS num1, NULL AS num2, NULL AS num3, NULL AS num4, NULL AS text3
      FROM habits WHERE profile_id = ?
    UNION ALL
    SELECT 'trackers', id, name, value, NULL, NULL, NULL, position, NULL, NULL, NULL, NULL
      FROM main_trackers WHERE profile_id = ?
    UNION ALL
    SELECT 'totals', id, NULL, value, date, multiplier, comment, NULL, NULL, NULL, NULL, NULL
      FROM daily_totals WHERE profile_id = ?
    UNION ALL
    SELECT 'stopwatches', id, name, NULL, NULL, NULL, NULL, position, elapsed_ms, running,
           started_at, NULL
      FROM stopwatches WHERE profile_id = ?
    UNION ALL
    SELECT 'settings', NULL, NULL, value, key, NULL, NULL, NULL, NULL, NULL, NULL, NULL
      FROM settings WHERE profile_id = ?
    UNION ALL
    SELECT 'plan', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, content
      FROM daily_plan WHERE profile_id = ?
    UNION ALL
    SELECT 'notes', id, title, NULL, content, NULL, updated_at, NULL, NULL, NULL, NULL, NULL
      FROM notes WHERE profile_id = ?
"""


def invalidate_state():
    """Drop cached profile list/state (any write already does this)."""
    global _PROFILES_CACHE
    _STATE_CACHE.clear()
    _PROFILES_CACHE = None


def get_state(profile_id: int) -> dict:
    """Everything the UI needs for a profile, from ONE query.

    Results are cached for STATE_TTL seconds; every write clears the cache, so
    this process always serves what it just stored. Changes made by another
    device show up after at most STATE_TTL seconds.
    """
    cached = _STATE_CACHE.get(profile_id)
    if cached and cached[0] > time.time():
        return cached[1]

    with get_conn(commit=False) as conn:
        rows = _fetch_all(conn, _STATE_QUERY, (profile_id,) * 7)

    now_ms = _now_ms()
    habits, trackers, totals, stopwatches = [], [], [], []
    settings: dict[str, str] = {}
    plan = ""
    notes = []

    for r in rows:
        kind = r["kind"]
        if kind == "habits":
            habits.append({"id": r["id"], "name": r["name"], "value": r["value"], "_pos": r["num1"]})
        elif kind == "trackers":
            trackers.append({"id": r["id"], "name": r["name"], "value": r["value"], "_pos": r["num1"]})
        elif kind == "totals":
            totals.append({"id": r["id"], "date": r["text1"], "value": r["value"],
                           "multiplier": r["real1"], "comment": r["text2"]})
        elif kind == "stopwatches":
            running = bool(r["num3"])
            elapsed = int(r["num2"] or 0)
            started = r["num4"]
            stopwatches.append({
                "id": r["id"], "name": r["name"], "elapsed_ms": elapsed,
                "running": running, "started_at": started, "_pos": r["num1"],
                "current_ms": elapsed + (now_ms - int(started)) if running and started else elapsed,
            })
        elif kind == "settings":
            settings[r["text1"]] = r["value"]
        elif kind == "plan":
            plan = r["text3"] or ""
        elif kind == "notes":
            notes.append({"id": r["id"], "title": r["name"], "content": r["text1"] or "",
                          "_upd": r["text2"] or ""})

    def by_position(items: list[dict]) -> list[dict]:
        items.sort(key=lambda x: (x["_pos"] if x["_pos"] is not None else 0, x["id"]))
        for item in items:
            item.pop("_pos", None)
        return items

    totals.sort(key=lambda t: t["date"], reverse=True)
    # Newest note first (same order the /api/notes endpoint uses)
    notes.sort(key=lambda n: (n["_upd"], n["id"]), reverse=True)
    for n in notes:
        n.pop("_upd", None)

    payload = {
        "profile_id": profile_id,
        "habits": by_position(habits),
        "trackers": by_position(trackers),
        "totals": totals,
        "stopwatches": by_position(stopwatches),
        "divisor": settings.get("multiplier_divisor", _DEFAULT_DIVISOR),
        "factor": settings.get("multiplier_factor", "1"),
        "plan": plan,
        "notes": notes,
    }
    _STATE_CACHE[profile_id] = (time.time() + STATE_TTL, payload)
    return payload
