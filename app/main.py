"""
FastAPI app — serves the API routes and static frontend.

Local dev:  python run.py
Vercel:     api/index.py imports `app` from here
"""

import os
from datetime import datetime
from fastapi import FastAPI, HTTPException
import os
from fastapi import FastAPI, HTTPException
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


# ── API: Habits ───────────────────────────────────────────────────

class HabitCreateRequest(BaseModel):
    name: str


class HabitRenameRequest(BaseModel):
    name: str


class HabitValueRequest(BaseModel):
    value: Optional[float] = None


@app.get("/api/habits")
def list_habits():
    """Get all habits with their current values."""
    return {"habits": db.get_habits()}


@app.post("/api/habits")
def add_habit(req: HabitCreateRequest):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Habit name cannot be empty")
    habit = db.create_habit(name)
    return {"success": True, "habit": habit}


@app.patch("/api/habits/{habit_id}")
def rename_habit(habit_id: int, req: HabitRenameRequest):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Habit name cannot be empty")
    habit = db.rename_habit(habit_id, name)
    if not habit:
        raise HTTPException(status_code=404, detail=f"Habit {habit_id} not found")
    return {"success": True, "habit": habit}


@app.put("/api/habits/{habit_id}/value")
def update_habit_value(habit_id: int, req: HabitValueRequest):
    """Set (or clear, with null) a habit's value."""
    habit = db.set_habit_value(habit_id, req.value)
    if not habit:
        raise HTTPException(status_code=404, detail=f"Habit {habit_id} not found")
    return {"success": True, "habit": habit}


@app.delete("/api/habits/{habit_id}")
def remove_habit(habit_id: int):
    deleted = db.delete_habit(habit_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Habit {habit_id} not found")
    return {"success": True}


@app.post("/api/habits/reset")
def reset_habits():
    """Reset all habit values (habits list is kept)."""
    count = db.reset_habits()
    return {"success": True, "reset": count}


# ── API: Main trackers (main score) ───────────────────────────────

class MainTrackerCreateRequest(BaseModel):
    name: str


class MainTrackerRenameRequest(BaseModel):
    name: str


class MainTrackerValueRequest(BaseModel):
    value: Optional[float] = None


@app.get("/api/main-trackers")
def list_main_trackers():
    """Get all main-score trackers with their current values."""
    return {"trackers": db.get_main_trackers()}


@app.post("/api/main-trackers")
def add_main_tracker(req: MainTrackerCreateRequest):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Tracker name cannot be empty")
    tracker = db.create_main_tracker(name)
    return {"success": True, "tracker": tracker}


@app.patch("/api/main-trackers/{tracker_id}")
def rename_main_tracker(tracker_id: int, req: MainTrackerRenameRequest):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Tracker name cannot be empty")
    tracker = db.rename_main_tracker(tracker_id, name)
    if not tracker:
        raise HTTPException(status_code=404, detail=f"Tracker {tracker_id} not found")
    return {"success": True, "tracker": tracker}


@app.put("/api/main-trackers/{tracker_id}/value")
def update_main_tracker_value(tracker_id: int, req: MainTrackerValueRequest):
    """Set (or clear, with null) a main tracker's value."""
    tracker = db.set_main_tracker_value(tracker_id, req.value)
    if not tracker:
        raise HTTPException(status_code=404, detail=f"Tracker {tracker_id} not found")
    return {"success": True, "tracker": tracker}


@app.delete("/api/main-trackers/{tracker_id}")
def remove_main_tracker(tracker_id: int):
    deleted = db.delete_main_tracker(tracker_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Tracker {tracker_id} not found")
    return {"success": True}


@app.post("/api/main-trackers/reset")
def reset_main_trackers():
    """Reset all main tracker values (tracker list is kept)."""
    count = db.reset_main_trackers()
    return {"success": True, "reset": count}


# ── API: Daily total history (logs) ───────────────────────────────

class DailyTotalSaveRequest(BaseModel):
    value: float
    date: Optional[str] = None  # YYYY-MM-DD; defaults to server date


class DailyTotalUpdateRequest(BaseModel):
    value: float


@app.get("/api/totals")
def list_daily_totals():
    """All saved daily TOTAL scores, newest first."""
    return {"totals": db.get_daily_totals()}


@app.post("/api/totals")
def save_daily_total(req: DailyTotalSaveRequest):
    date = (req.date or "").strip() or datetime.now().strftime("%Y-%m-%d")
    entry = db.save_daily_total(date, req.value)
    return {"success": True, "total": entry}


@app.patch("/api/totals/{entry_id}")
def edit_daily_total(entry_id: int, req: DailyTotalUpdateRequest):
    entry = db.update_daily_total(entry_id, req.value)
    if not entry:
        raise HTTPException(status_code=404, detail=f"Total {entry_id} not found")
    return {"success": True, "total": entry}


@app.delete("/api/totals/{entry_id}")
def remove_daily_total(entry_id: int):
    deleted = db.delete_daily_total(entry_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Total {entry_id} not found")
    return {"success": True}


# ── API: Settings ─────────────────────────────────────────────────
# ── API: Settings ─────────────────────────────────────────────────

class SettingRequest(BaseModel):
    value: str


@app.get("/api/settings/multiplier-divisor")
def get_multiplier_divisor():
    return {"value": db.get_setting("multiplier_divisor", "20")}


@app.put("/api/settings/multiplier-divisor")
def set_multiplier_divisor(req: SettingRequest):
    raw = req.value.strip()
    try:
        val = float(raw)
        if val <= 0:
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="Divisor must be a positive number")
    return {"success": True, "value": db.set_setting("multiplier_divisor", raw)}


# ── API: Daily plan ───────────────────────────────────────────────

class DailyPlanRequest(BaseModel):
    text: str


@app.get("/api/plan")
def get_plan():
    """Get the saved daily plan text (persists across resets)."""
    return {"text": db.get_daily_plan()}


@app.put("/api/plan")
def save_plan(req: DailyPlanRequest):
    """Save the daily plan text."""
    return {"success": True, "text": db.set_daily_plan(req.text)}


# ── API: Stopwatches ──────────────────────────────────────────────

class StopwatchCreateRequest(BaseModel):
    name: str


class StopwatchRenameRequest(BaseModel):
    name: str


@app.get("/api/stopwatches")
def list_stopwatches():
    """All stopwatches with live-computed elapsed time."""
    return {"stopwatches": db.get_stopwatches()}


@app.post("/api/stopwatches")
def add_stopwatch(req: StopwatchCreateRequest):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Stopwatch name cannot be empty")
    return {"success": True, "stopwatch": db.create_stopwatch(name)}


@app.patch("/api/stopwatches/{sw_id}")
def rename_sw(sw_id: int, req: StopwatchRenameRequest):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Stopwatch name cannot be empty")
    sw = db.rename_stopwatch(sw_id, name)
    if not sw:
        raise HTTPException(status_code=404, detail=f"Stopwatch {sw_id} not found")
    return {"success": True, "stopwatch": sw}


@app.post("/api/stopwatches/{sw_id}/start")
def start_sw(sw_id: int):
    sw = db.start_stopwatch(sw_id)
    if not sw:
        raise HTTPException(status_code=404, detail=f"Stopwatch {sw_id} not found")
    return {"success": True, "stopwatch": sw}


@app.post("/api/stopwatches/{sw_id}/pause")
def pause_sw(sw_id: int):
    sw = db.pause_stopwatch(sw_id)
    if not sw:
        raise HTTPException(status_code=404, detail=f"Stopwatch {sw_id} not found")
    return {"success": True, "stopwatch": sw}


@app.post("/api/stopwatches/{sw_id}/reset")
def reset_sw(sw_id: int):
    sw = db.reset_stopwatch(sw_id)
    if not sw:
        raise HTTPException(status_code=404, detail=f"Stopwatch {sw_id} not found")
    return {"success": True, "stopwatch": sw}


@app.delete("/api/stopwatches/{sw_id}")
def remove_stopwatch(sw_id: int):
    deleted = db.delete_stopwatch(sw_id)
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
def get_notes(search: Optional[str] = None):
    """Get all notes, or search by query."""
    if search:
        return {"notes": db.search_notes(search)}
    return {"notes": db.get_all_notes()}


@app.post("/api/notes")
def create_note(req: NoteCreateRequest):
    note = db.create_note(req.title, req.content)
    return {"success": True, "note": note}


@app.get("/api/notes/{note_id}")
def get_note(note_id: int):
    note = db.get_note(note_id)
    if not note:
        raise HTTPException(status_code=404, detail=f"Note {note_id} not found")
    return {"note": note}


@app.patch("/api/notes/{note_id}")
def update_note(note_id: int, req: NoteUpdateRequest):
    note = db.update_note(note_id, req.title, req.content)
    if not note:
        raise HTTPException(status_code=404, detail=f"Note {note_id} not found")
    return {"success": True, "note": note}


@app.delete("/api/notes/{note_id}")
def delete_note(note_id: int):
    deleted = db.delete_note(note_id)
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
