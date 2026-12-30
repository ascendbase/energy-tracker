"""
FastAPI app — serves the API routes and static frontend.

Local dev:  python run.py
Vercel:     api/index.py imports `app` from here
"""

import os
import re
import math
from datetime import datetime
from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from typing import Optional
from . import database as db

app = FastAPI(title="Habit Tracker API")

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "static")

# On Vercel, the project root is different
if not os.path.isdir(STATIC_DIR):
    _vercel_root = os.environ.get("VERCEL_PROJECT_ROOT", "")
    if _vercel_root:
        STATIC_DIR = os.path.join(_vercel_root, "static")


# ── Lazy DB init (works in serverless where startup event may not fire) ──
_db_initialized = False

def _ensure_db():
    global _db_initialized
    if not _db_initialized:
        db.init_db()
        _db_initialized = True


@app.on_event("startup")
def startup():
    _ensure_db()


@app.middleware("http")
async def ensure_db_middleware(request, call_next):
    _ensure_db()
    response = await call_next(request)
    return response


# ── API: Profiles ─────────────────────────────────────────────────

class ProfileCreateRequest(BaseModel):
    name: str


class ProfileRenameRequest(BaseModel):
    name: str


def get_profile_id(x_profile_id: Optional[str] = Header(default=None)) -> int:
    """Active profile, sent by the client in the X-Profile-Id header."""
    _ensure_db()
    try:
        pid = int(x_profile_id) if x_profile_id else 1
    except (TypeError, ValueError):
        pid = 1
    if not db.profile_exists(pid):
        db.get_profiles()   # maybe created by another process since we last looked
        if not db.profile_exists(pid):
            raise HTTPException(status_code=404, detail=f"Profile {pid} not found")
    return pid


@app.get("/api/profiles")
def list_profiles():
    """All profiles; the client picks which one is active."""
    _ensure_db()
    return {"profiles": db.get_profiles()}


@app.post("/api/profiles")
def add_profile(req: ProfileCreateRequest):
    """Create a new, clean profile (no trackers, logs, stopwatches, notes or plan)."""
    _ensure_db()
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Profile name cannot be empty")
    profile = db.create_profile(name)
    return {"success": True, "profile": profile}


@app.patch("/api/profiles/{profile_id}")
def rename_profile(profile_id: int, req: ProfileRenameRequest):
    _ensure_db()
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Profile name cannot be empty")
    profile = db.rename_profile(profile_id, name)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile {profile_id} not found")
    return {"success": True, "profile": profile}


@app.delete("/api/profiles/{profile_id}")
def remove_profile(profile_id: int):
    """Delete a profile and everything stored in it."""
    _ensure_db()
    if len(db.get_profiles()) <= 1:
        raise HTTPException(status_code=400, detail="Cannot delete the only profile")
    deleted = db.delete_profile(profile_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Profile {profile_id} not found")
    return {"success": True}


# ── API: Habits ───────────────────────────────────────────────────

class HabitCreateRequest(BaseModel):
    name: str


class HabitRenameRequest(BaseModel):
    name: str


class HabitValueRequest(BaseModel):
    value: Optional[float] = None


@app.get("/api/habits")
def list_habits(pid: int = Depends(get_profile_id)):
    """Get all habits of the active profile with their current values."""
    return {"habits": db.get_habits(pid)}


@app.post("/api/habits")
def add_habit(req: HabitCreateRequest, pid: int = Depends(get_profile_id)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Habit name cannot be empty")
    habit = db.create_habit(name, pid)
    return {"success": True, "habit": habit}


@app.patch("/api/habits/{habit_id}")
def rename_habit(habit_id: int, req: HabitRenameRequest, pid: int = Depends(get_profile_id)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Habit name cannot be empty")
    habit = db.rename_habit(habit_id, name, pid)
    if not habit:
        raise HTTPException(status_code=404, detail=f"Habit {habit_id} not found")
    return {"success": True, "habit": habit}


@app.put("/api/habits/{habit_id}/value")
def update_habit_value(habit_id: int, req: HabitValueRequest, pid: int = Depends(get_profile_id)):
    """Set (or clear, with null) a habit's value."""
    habit = db.set_habit_value(habit_id, req.value, pid)
    if not habit:
        raise HTTPException(status_code=404, detail=f"Habit {habit_id} not found")
    return {"success": True, "habit": habit}


@app.delete("/api/habits/{habit_id}")
def remove_habit(habit_id: int, pid: int = Depends(get_profile_id)):
    deleted = db.delete_habit(habit_id, pid)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Habit {habit_id} not found")
    return {"success": True}


@app.post("/api/habits/reset")
def reset_habits(pid: int = Depends(get_profile_id)):
    """Reset all habit values of the active profile (habits list is kept)."""
    count = db.reset_habits(pid)
    return {"success": True, "reset": count}


# ── API: Main trackers (main score) ───────────────────────────────

class MainTrackerCreateRequest(BaseModel):
    name: str


class MainTrackerRenameRequest(BaseModel):
    name: str


class MainTrackerValueRequest(BaseModel):
    value: Optional[float] = None


@app.get("/api/main-trackers")
def list_main_trackers(pid: int = Depends(get_profile_id)):
    """Get all main-score trackers of the active profile with their current values."""
    return {"trackers": db.get_main_trackers(pid)}


@app.post("/api/main-trackers")
def add_main_tracker(req: MainTrackerCreateRequest, pid: int = Depends(get_profile_id)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Tracker name cannot be empty")
    tracker = db.create_main_tracker(name, pid)
    return {"success": True, "tracker": tracker}


@app.patch("/api/main-trackers/{tracker_id}")
def rename_main_tracker(tracker_id: int, req: MainTrackerRenameRequest, pid: int = Depends(get_profile_id)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Tracker name cannot be empty")
    tracker = db.rename_main_tracker(tracker_id, name, pid)
    if not tracker:
        raise HTTPException(status_code=404, detail=f"Tracker {tracker_id} not found")
    return {"success": True, "tracker": tracker}


@app.put("/api/main-trackers/{tracker_id}/value")
def update_main_tracker_value(tracker_id: int, req: MainTrackerValueRequest, pid: int = Depends(get_profile_id)):
    """Set (or clear, with null) a main tracker's value."""
    tracker = db.set_main_tracker_value(tracker_id, req.value, pid)
    if not tracker:
        raise HTTPException(status_code=404, detail=f"Tracker {tracker_id} not found")
    return {"success": True, "tracker": tracker}


@app.delete("/api/main-trackers/{tracker_id}")
def remove_main_tracker(tracker_id: int, pid: int = Depends(get_profile_id)):
    deleted = db.delete_main_tracker(tracker_id, pid)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Tracker {tracker_id} not found")
    return {"success": True}


@app.post("/api/main-trackers/reset")
def reset_main_trackers(pid: int = Depends(get_profile_id)):
    """Reset all main tracker values of the active profile (tracker list is kept)."""
    count = db.reset_main_trackers(pid)
    return {"success": True, "reset": count}


# ── API: Daily total history (logs) ───────────────────────────────

_LOG_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_log_date(date: str) -> bool:
    """True only for a real calendar date in strict YYYY-MM-DD form."""
    if not _LOG_DATE_RE.match(date):
        return False
    try:
        datetime.strptime(date, "%Y-%m-%d")
        return True
    except ValueError:
        return False


class DailyTotalSaveRequest(BaseModel):
    value: float
    date: Optional[str] = None  # YYYY-MM-DD; defaults to server date
    multiplier: Optional[float] = None  # raw multiplier total for that day
    comment: Optional[str] = None


class DailyTotalUpdateRequest(BaseModel):
    value: Optional[float] = None
    date: Optional[str] = None   # YYYY-MM-DD; only send what should change
    multiplier: Optional[float] = None
    comment: Optional[str] = None   # '' clears the stored comment


def _finite(value) -> bool:
    """True when a number is finite (SQLite would happily store inf/nan)."""
    return value is None or math.isfinite(value)


MAX_COMMENT_LENGTH = 500


def _clean_comment(value: Optional[str]) -> Optional[str]:
    """Normalise a comment for storage.

    None means "not sent -> leave the stored comment alone"; '' clears it.
    """
    if value is None:
        return None
    text = value.strip()
    if len(text) > MAX_COMMENT_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Comment is too long (max {MAX_COMMENT_LENGTH} characters)"
        )
    return text


@app.get("/api/state")
def get_profile_state(pid: int = Depends(get_profile_id)):
    """Everything the UI needs for the active profile in ONE request.

    Habits, multiplier trackers, logs, stopwatches, settings and the plan are
    read with a single query, so a page load costs one database round trip
    instead of one per resource.
    """
    return db.get_state(pid)


@app.get("/api/totals")
def list_daily_totals(pid: int = Depends(get_profile_id)):
    """All saved daily scores of the active profile, newest first.

    Every entry carries `value` (the TOTAL), `multiplier` (the raw multiplier
    total, null for entries saved before it was tracked) and `comment`.
    """
    return {"totals": db.get_daily_totals(pid)}


@app.post("/api/totals")
def save_daily_total(req: DailyTotalSaveRequest, pid: int = Depends(get_profile_id)):
    date = (req.date or "").strip() or datetime.now().strftime("%Y-%m-%d")
    if date and (req.date or "").strip() and not _valid_log_date(date):
        raise HTTPException(status_code=400, detail="Date must be in YYYY-MM-DD format")
    if not _finite(req.value) or not _finite(req.multiplier):
        raise HTTPException(status_code=400, detail="Scores must be finite numbers")
    comment = _clean_comment(req.comment)
    entry = db.save_daily_total(date, req.value, pid, multiplier=req.multiplier, comment=comment)
    return {"success": True, "total": entry}


@app.patch("/api/totals/{entry_id}")
def edit_daily_total(entry_id: int, req: DailyTotalUpdateRequest, pid: int = Depends(get_profile_id)):
    """Change a log's value, date, multiplier total and/or comment (one log per day, per profile)."""
    date = (req.date or "").strip() or None
    if req.value is None and date is None and req.multiplier is None and req.comment is None:
        raise HTTPException(status_code=400, detail="Nothing to update")
    if date is not None and not _valid_log_date(date):
        raise HTTPException(status_code=400, detail="Date must be in YYYY-MM-DD format")
    if not _finite(req.value) or not _finite(req.multiplier):
        raise HTTPException(status_code=400, detail="Scores must be finite numbers")
    comment = _clean_comment(req.comment)
    try:
        entry = db.update_daily_total(entry_id, value=req.value, date=date,
                                      multiplier=req.multiplier, comment=comment, profile_id=pid)
    except ValueError:
        raise HTTPException(status_code=409, detail="A log already exists for that date")
    if not entry:
        raise HTTPException(status_code=404, detail=f"Total {entry_id} not found")
    return {"success": True, "total": entry}


@app.delete("/api/totals/{entry_id}")
def remove_daily_total(entry_id: int, pid: int = Depends(get_profile_id)):
    deleted = db.delete_daily_total(entry_id, pid)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Total {entry_id} not found")
    return {"success": True}


# ── API: Settings ─────────────────────────────────────────────────

class SettingRequest(BaseModel):
    value: str


@app.get("/api/settings/multiplier-divisor")
def get_multiplier_divisor(pid: int = Depends(get_profile_id)):
    return {"value": db.get_setting("multiplier_divisor", "20", pid)}


@app.put("/api/settings/multiplier-divisor")
def set_multiplier_divisor(req: SettingRequest, pid: int = Depends(get_profile_id)):
    raw = req.value.strip()
    try:
        val = float(raw)
        if val <= 0:
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="Divisor must be a positive number")
    return {"success": True, "value": db.set_setting("multiplier_divisor", raw, pid)}


@app.get("/api/settings/multiplier-factor")
def get_multiplier_factor(pid: int = Depends(get_profile_id)):
    """Factor applied to the sum of the multiplier tracker list."""
    return {"value": db.get_setting("multiplier_factor", "1", pid)}


@app.put("/api/settings/multiplier-factor")
def set_multiplier_factor(req: SettingRequest, pid: int = Depends(get_profile_id)):
    """Set the factor that multiplies the sum of the multiplier tracker list."""
    raw = req.value.strip() or "1"
    try:
        val = float(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Multiplier must be a number")
    if not math.isfinite(val):
        raise HTTPException(status_code=400, detail="Multiplier must be a finite number")
    return {"success": True, "value": db.set_setting("multiplier_factor", raw, pid)}


# ── API: Daily plan ───────────────────────────────────────────────

class DailyPlanRequest(BaseModel):
    text: str


@app.get("/api/plan")
def get_plan(pid: int = Depends(get_profile_id)):
    """Get the active profile's daily plan text (persists across resets)."""
    return {"text": db.get_daily_plan(pid)}


@app.put("/api/plan")
def save_plan(req: DailyPlanRequest, pid: int = Depends(get_profile_id)):
    """Save the daily plan text."""
    return {"success": True, "text": db.set_daily_plan(req.text, pid)}


# ── API: Stopwatches ──────────────────────────────────────────────

class StopwatchCreateRequest(BaseModel):
    name: str


class StopwatchRenameRequest(BaseModel):
    name: str


@app.get("/api/stopwatches")
def list_stopwatches(pid: int = Depends(get_profile_id)):
    """All stopwatches of the active profile with live-computed elapsed time."""
    return {"stopwatches": db.get_stopwatches(pid)}


@app.post("/api/stopwatches")
def add_stopwatch(req: StopwatchCreateRequest, pid: int = Depends(get_profile_id)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Stopwatch name cannot be empty")
    return {"success": True, "stopwatch": db.create_stopwatch(name, pid)}


@app.patch("/api/stopwatches/{sw_id}")
def rename_sw(sw_id: int, req: StopwatchRenameRequest, pid: int = Depends(get_profile_id)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Stopwatch name cannot be empty")
    sw = db.rename_stopwatch(sw_id, name, pid)
    if not sw:
        raise HTTPException(status_code=404, detail=f"Stopwatch {sw_id} not found")
    return {"success": True, "stopwatch": sw}


@app.post("/api/stopwatches/{sw_id}/start")
def start_sw(sw_id: int, pid: int = Depends(get_profile_id)):
    sw = db.start_stopwatch(sw_id, pid)
    if not sw:
        raise HTTPException(status_code=404, detail=f"Stopwatch {sw_id} not found")
    return {"success": True, "stopwatch": sw}


@app.post("/api/stopwatches/{sw_id}/pause")
def pause_sw(sw_id: int, pid: int = Depends(get_profile_id)):
    sw = db.pause_stopwatch(sw_id, pid)
    if not sw:
        raise HTTPException(status_code=404, detail=f"Stopwatch {sw_id} not found")
    return {"success": True, "stopwatch": sw}


@app.post("/api/stopwatches/{sw_id}/reset")
def reset_sw(sw_id: int, pid: int = Depends(get_profile_id)):
    sw = db.reset_stopwatch(sw_id, pid)
    if not sw:
        raise HTTPException(status_code=404, detail=f"Stopwatch {sw_id} not found")
    return {"success": True, "stopwatch": sw}


@app.delete("/api/stopwatches/{sw_id}")
def remove_stopwatch(sw_id: int, pid: int = Depends(get_profile_id)):
    deleted = db.delete_stopwatch(sw_id, pid)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Stopwatch {sw_id} not found")
    return {"success": True}


# ── API: Notes CRUD ───────────────────────────────────────────────

class NoteCreateRequest(BaseModel):
    title: str
    content: str = ""


class NoteUpdateRequest(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None


@app.get("/api/notes")
def get_notes(search: Optional[str] = None, pid: int = Depends(get_profile_id)):
    """Get all notes of the active profile, or search by query."""
    if search:
        return {"notes": db.search_notes(search, pid)}
    return {"notes": db.get_all_notes(pid)}


@app.post("/api/notes")
def create_note(req: NoteCreateRequest, pid: int = Depends(get_profile_id)):
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Note title cannot be empty")
    note = db.create_note(title, req.content, pid)
    return {"success": True, "note": note}


@app.get("/api/notes/{note_id}")
def get_note(note_id: int, pid: int = Depends(get_profile_id)):
    note = db.get_note(note_id, pid)
    if not note:
        raise HTTPException(status_code=404, detail=f"Note {note_id} not found")
    return {"note": note}


@app.patch("/api/notes/{note_id}")
def update_note(note_id: int, req: NoteUpdateRequest, pid: int = Depends(get_profile_id)):
    title = req.title.strip() if req.title is not None else None
    if title is not None and not title:
        raise HTTPException(status_code=400, detail="Note title cannot be empty")
    note = db.update_note(note_id, title, req.content, pid)
    if not note:
        raise HTTPException(status_code=404, detail=f"Note {note_id} not found")
    return {"success": True, "note": note}


@app.delete("/api/notes/{note_id}")
def delete_note(note_id: int, pid: int = Depends(get_profile_id)):
    deleted = db.delete_note(note_id, pid)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Note {note_id} not found")
    return {"success": True}


# ── Health check ──────────────────────────────────────────────────

@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc):
    """Surface real error text so deployment issues are diagnosable."""
    import traceback
    print("UNHANDLED ERROR:", "".join(traceback.format_exception(exc)))
    return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)


@app.get("/api/health")
def health():
    from . import database as dbmod
    return {
        "status": "ok",
        "turso": dbmod._USE_TURSO,
        "db_path": dbmod._LOCAL_DB if not dbmod._USE_TURSO else "turso",
    }


# ── Static file serving (local dev) ───────────────────────────────

if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def serve_index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return JSONResponse({"error": "index.html not found in static/"}, status_code=404)
