"""
(Dec 23 2026) What the running server knows about itself, for the watchdog's back-end checks
(backend_checks.py): each background job's last good pass, each start of the server, and a count
of the answers it gave. Nothing here may break what it measures: every writer swallows its own
errors, and the request counter only touches memory.
"""
import json
import logging
import time
from typing import Any, Optional

import db

log = logging.getLogger("tracker.vitals")

# --- background jobs ----------------------------------------------------------------
BEAT_KEY = "beat:"
BEAT_SAVE_EVERY = 60                 # a job that runs every 10 s isn't written to the database each time
jobs: dict[str, float] = {}          # name -> seconds it sleeps between passes (worker.start)
started_at = time.time()
_beats: dict[str, dict] = {}
_saved: dict[str, float] = {}


def register(name: str, interval: float) -> None:
    jobs[name] = float(interval)


def beat(name: str, done: Any = None) -> None:
    """A job finished a good pass: when, and how much it did. Never raises."""
    try:
        now = time.time()
        _beats[name] = {"at": now, "done": done}
        if now - _saved.get(name, 0.0) >= BEAT_SAVE_EVERY:
            _saved[name] = now
            db.kv_set(BEAT_KEY + name, json.dumps(_beats[name]))
    except Exception as e:
        log.warning("heartbeat of %s not saved: %s", name, type(e).__name__)


def last_beat(name: str) -> float:
    """When the job last finished a good pass (0.0: none on record)."""
    hit = _beats.get(name)
    if hit:
        return float(hit["at"])
    try:
        return float(json.loads(db.kv_get(BEAT_KEY + name) or "{}").get("at") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


# --- starts of the server -----------------------------------------------------------
BOOT_KEY = "boot_marks"


def boot_marks() -> list[dict]:
    try:
        marks = json.loads(db.kv_get(BOOT_KEY) or "[]")
    except ValueError:
        return []
    return [m for m in marks if isinstance(m, dict) and m.get("at")] if isinstance(marks, list) else []


def mark_boot(commit: str, now: Optional[float] = None) -> None:
    """Note this start and the code it runs. Never raises."""
    try:
        now = time.time() if now is None else now
        marks = [m for m in boot_marks() if now - float(m["at"]) < 7 * 86400]
        marks.append({"at": now, "commit": str(commit or "")[:7]})
        db.kv_set(BOOT_KEY, json.dumps(marks[-100:]))
    except Exception as e:
        log.warning("start not noted: %s", type(e).__name__)


# --- answers given -------------------------------------------------------------------
ERRORS_KEY = "server_answers"
EVENT_PATHS = frozenset(("/collect", "/quiz", "/lp", "/e", "/q", "/l", "/webhooks/shopify",
                         "/evoria/collect", "/evoria/webhooks"))
OK, CLIENT, SERVER, CRASH = range(4)            # a row's columns; CRASH also counts in SERVER
KEEP_HOURS = 48
_hours: dict[int, dict[str, list[int]]] = {}    # hour number -> path group -> counts
_restored = {"db": None}


def path_group(path: Any) -> str:
    path = str(path or "")
    return "events" if path in EVENT_PATHS else "hub" if path.startswith("/hub") else "other"


def note_answer(path: Any, status: Any, crashed: bool = False) -> None:
    """Count one answer. Memory only, and never raises: it runs inside the request."""
    try:
        hour = int(time.time() // 3600)
        rows = _hours.get(hour)
        if rows is None:
            rows = _hours[hour] = {}
            for old in [h for h in _hours if h < hour - KEEP_HOURS]:
                del _hours[old]
        group = path_group(path)
        row = rows.get(group)
        if row is None:
            row = rows[group] = [0, 0, 0, 0]
        status = int(status or 0)
        row[SERVER if status >= 500 else CLIENT if status >= 400 else OK] += 1
        if crashed:
            row[CRASH] += 1
    except Exception:
        pass


def _restore() -> None:
    """Once per database: add the counts saved before the last restart to this start's own."""
    if _restored["db"] == db.DB_PATH:
        return
    saved = json.loads(db.kv_get(ERRORS_KEY) or "{}")
    for hour, groups in saved.items():
        rows = _hours.setdefault(int(hour), {})
        for group, counts in groups.items():
            row = rows.setdefault(group, [0, 0, 0, 0])
            for i in range(4):
                row[i] += int(counts[i])
    _restored["db"] = db.DB_PATH


def answers(since: float) -> dict[str, list[int]]:
    """Counts per path group for the hours since `since`, after saving them all to the database.
    Call it from the event loop (the same thread that counts)."""
    try:
        _restore()
    except Exception as e:
        _restored["db"] = db.DB_PATH            # a bad saved copy costs the old counts only
        log.warning("saved answer counts unreadable: %s", type(e).__name__)
    first = int(time.time() // 3600) - KEEP_HOURS
    for old in [h for h in _hours if h < first]:
        del _hours[old]
    try:
        db.kv_set(ERRORS_KEY, json.dumps(_hours))
    except Exception as e:
        log.warning("answer counts not saved: %s", type(e).__name__)
    out: dict[str, list[int]] = {}
    for hour, groups in _hours.items():
        if (hour + 1) * 3600 <= since:
            continue
        for group, counts in groups.items():
            row = out.setdefault(group, [0, 0, 0, 0])
            for i in range(4):
                row[i] += counts[i]
    return out


class CountAnswers:
    """Pure ASGI: notes the status of each HTTP answer and every exception that got out. It changes
    nothing: the same messages pass through and the same exception is raised again."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def counted(message):
            nonlocal started
            try:
                if message.get("type") == "http.response.start":
                    started = True
                    note_answer(scope.get("path"), message.get("status"))
            except Exception:
                pass
            await send(message)

        try:
            await self.app(scope, receive, counted)
        except Exception as e:
            if type(e).__name__ != "ClientDisconnect" and not started:     # the visitor left: not our error
                note_answer(scope.get("path"), 500, crashed=True)
            raise


def clear() -> None:
    """Tests: forget everything kept in memory."""
    jobs.clear()
    _beats.clear()
    _saved.clear()
    _hours.clear()
    _restored["db"] = None
