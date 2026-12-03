import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from ..auth import require_auth
from ..database import execute, execute_count, query_all, query_one, transaction
from ..events import notify_update

router = APIRouter(prefix="/api/focus", tags=["focus"])

def get_uid(user: Dict[str, Any]) -> int:
    return user.get("id") or 0

def parse_iso(ts_str: str) -> datetime:
    s = ts_str.replace("Z", "+00:00")
    if "+" not in s and "-" not in s[10:]:
        s += "+00:00"
    return datetime.fromisoformat(s)

def _target_config_key(uid: int) -> str:
    return f"focus_selected_target_{uid}"

def _preset_config_key(uid: int) -> str:
    return f"focus_selected_preset_{uid}"

def _cycle_config_key(uid: int) -> str:
    return f"focus_cycle_count_{uid}"

def _get_selected_target(uid: int) -> Optional[Dict[str, Any]]:
    row = query_one("SELECT value FROM app_config WHERE key = ?", (_target_config_key(uid),))
    if not row or not row.get("value"):
        return None
    try:
        data = json.loads(row["value"])
        if isinstance(data, dict) and (data.get("text") or data.get("item_uuid") or data.get("note_id")):
            return data
    except Exception:
        pass
    return None

def _set_selected_target(uid: int, target: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    key = _target_config_key(uid)
    if target and (target.get("text") or target.get("item_uuid") or target.get("note_id")):
        clean = {
            "note_id": target.get("note_id"),
            "item_uuid": target.get("item_uuid"),
            "text": str(target.get("text") or "").strip(),
            "note_title": str(target.get("note_title") or ""),
            "type": target.get("type") or ("task" if target.get("item_uuid") else ("note" if target.get("note_id") else "custom")),
            "checked": bool(target.get("checked", False)),
        }
        execute(
            """INSERT INTO app_config (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, json.dumps(clean)),
        )
        return clean
    execute("DELETE FROM app_config WHERE key = ?", (key,))
    return None

def _get_cycle_count(uid: int) -> int:
    row = query_one("SELECT value FROM app_config WHERE key = ?", (_cycle_config_key(uid),))
    if not row or row.get("value") is None:
        return 0
    try:
        return max(0, int(row["value"]))
    except Exception:
        return 0

def _set_cycle_count(uid: int, count: int) -> int:
    val = max(0, int(count))
    execute(
        """INSERT INTO app_config (key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
        (_cycle_config_key(uid), str(val)),
    )
    return val

def _get_selected_preset(uid: int) -> Optional[Dict[str, Any]]:
    row = query_one("SELECT value FROM app_config WHERE key = ?", (_preset_config_key(uid),))
    if not row or not row.get("value"):
        return None
    try:
        data = json.loads(row["value"])
        if isinstance(data, dict) and data.get("preset_key"):
            return data
    except Exception:
        pass
    return None

def _set_selected_preset(uid: int, preset_key: str, session_type: str, duration_min: int) -> Dict[str, Any]:
    clean = {
        "preset_key": str(preset_key or "focus"),
        "session_type": str(session_type or "focus"),
        "duration_min": max(1, min(180, int(duration_min or 25))),
    }
    execute(
        """INSERT INTO app_config (key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
        (_preset_config_key(uid), json.dumps(clean)),
    )
    return clean

def _hydrate_session(session_id: int) -> Optional[Dict[str, Any]]:
    return query_one(
        """SELECT fs.*, n.title as note_title, n.color as note_color, ci.text as item_text, ci.checked as item_checked
           FROM focus_sessions fs
           LEFT JOIN notes n ON n.id = fs.note_id AND n.deleted_at IS NULL
           LEFT JOIN checklist_items ci ON ci.uuid = fs.item_uuid AND ci.deleted_at IS NULL
           WHERE fs.id = ?""",
        (session_id,),
    )

def _target_from_session(s: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not s:
        return None
    text = (s.get("item_text") or s.get("notes") or s.get("note_title") or "").strip()
    if not (text or s.get("item_uuid") or s.get("note_id")):
        return None
    return {
        "note_id": s.get("note_id"),
        "item_uuid": s.get("item_uuid"),
        "text": text,
        "note_title": s.get("note_title") or "",
        "type": "task" if s.get("item_uuid") else ("note" if s.get("note_id") else "custom"),
        "checked": bool(s.get("item_checked")),
    }

def _query_active_session(uid: int) -> Optional[Dict[str, Any]]:
    row = query_one(
        """SELECT fs.*, n.title as note_title, n.color as note_color, ci.text as item_text, ci.checked as item_checked
           FROM focus_sessions fs
           LEFT JOIN notes n ON n.id = fs.note_id AND n.deleted_at IS NULL
           LEFT JOIN checklist_items ci ON ci.uuid = fs.item_uuid AND ci.deleted_at IS NULL
           WHERE fs.user_id = ? AND fs.status IN ('active', 'paused')
           ORDER BY fs.id DESC LIMIT 1""",
        (uid,),
    )
    if not row:
        return None
    now = datetime.now(timezone.utc)
    if row["status"] == "active" and row.get("target_end_at"):
        try:
            target = parse_iso(row["target_end_at"])
            rem = int((target - now).total_seconds())
            row["remaining_sec"] = max(0, rem)
        except Exception:
            pass
    return row

class StartFocusRequest(BaseModel):
    session_type: str = "focus"  # 'focus', 'short_break', 'long_break'
    duration_min: int = 25
    preset_key: Optional[str] = None
    note_id: Optional[int] = None
    item_uuid: Optional[str] = None
    notes: Optional[str] = None
    reset_cycle: bool = False

class FocusPresetRequest(BaseModel):
    preset_key: str = "focus"  # 'focus', 'deep', 'break1', 'break2', 'custom'
    session_type: str = "focus"
    duration_min: int = 25

class FocusTargetRequest(BaseModel):
    note_id: Optional[int] = None
    item_uuid: Optional[str] = None
    text: Optional[str] = None
    note_title: Optional[str] = None
    type: Optional[str] = None
    checked: bool = False
    clear: bool = False
    reset_cycle: bool = False

class AdvanceFocusRequest(BaseModel):
    session_id: int
    focus_min: int = 25
    break1_min: int = 5
    break2_min: int = 15
    long_break_interval: int = 4

class AssignFocusTaskRequest(BaseModel):
    session_id: Optional[int] = None
    note_id: Optional[int] = None
    item_uuid: Optional[str] = None
    notes: Optional[str] = None

class CompleteFocusRequest(BaseModel):
    session_id: Optional[int] = None
    actual_sec: Optional[int] = None
    notes: Optional[str] = None

class StopFocusRequest(BaseModel):
    actual_sec: Optional[int] = None
    save_time: bool = True

@router.get("/active")
def get_active_focus_session(user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    row = _query_active_session(uid)
    cycle_count = _get_cycle_count(uid)
    selected_target = _get_selected_target(uid)
    selected_preset = _get_selected_preset(uid)
    if not row:
        return {
            "active": False,
            "session": None,
            "selected_target": selected_target,
            "selected_preset": selected_preset,
            "cycle_count": cycle_count,
        }

    session_target = _target_from_session(row)
    return {
        "active": True,
        "session": row,
        "selected_target": session_target or selected_target,
        "selected_preset": selected_preset,
        "cycle_count": cycle_count,
    }

@router.put("/preset")
@router.post("/preset")
def set_focus_preset(req: FocusPresetRequest, user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    with transaction():
        saved = _set_selected_preset(uid, req.preset_key, req.session_type, req.duration_min)
    notify_update("focus_updated", {
        "action": "preset_updated",
        "selected_preset": saved,
    })
    return {"ok": True, "selected_preset": saved}

@router.put("/target")
@router.post("/target")
def set_focus_target(req: FocusTargetRequest, user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    with transaction():
        if req.clear or not (req.text or req.item_uuid or req.note_id):
            saved = _set_selected_target(uid, None)
        else:
            saved = _set_selected_target(uid, {
                "note_id": req.note_id,
                "item_uuid": req.item_uuid,
                "text": req.text,
                "note_title": req.note_title,
                "type": req.type,
                "checked": req.checked,
            })
        cycle_count = _set_cycle_count(uid, 0) if req.reset_cycle else _get_cycle_count(uid)

    notify_update("focus_updated", {
        "action": "target_updated",
        "selected_target": saved,
        "cycle_count": cycle_count,
    })
    return {"ok": True, "selected_target": saved, "cycle_count": cycle_count}

@router.post("/start")
def start_focus_session(req: StartFocusRequest, user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    now = datetime.now(timezone.utc)
    dur = max(1, min(180, req.duration_min))
    target_end = now + timedelta(minutes=dur)
    started_iso = now.isoformat()
    target_iso = target_end.isoformat()

    with transaction():
        # Automatically save elapsed time on any lingering active/paused sessions so time is never lost
        lingering = query_all(
            "SELECT * FROM focus_sessions WHERE user_id = ? AND status IN ('active', 'paused')",
            (uid,),
        )
        for old in lingering:
            total_sec = (old.get("duration_min") or 25) * 60
            rem = old.get("remaining_sec")
            if old.get("status") == "active" and old.get("target_end_at"):
                try:
                    target = parse_iso(old["target_end_at"])
                    rem = max(0, int((target - now).total_seconds()))
                except Exception:
                    rem = 0
            elif rem is None:
                rem = 0
            elapsed = max(0, total_sec - rem)
            if elapsed >= 1:
                execute(
                    """UPDATE focus_sessions
                       SET status = 'completed', actual_sec = ?, remaining_sec = 0, completed_at = ?
                       WHERE id = ?""",
                    (elapsed, now.isoformat(), old["id"]),
                )
            else:
                execute("UPDATE focus_sessions SET status = 'cancelled' WHERE id = ?", (old["id"],))

        new_id = execute(
            """INSERT INTO focus_sessions
               (user_id, note_id, item_uuid, session_type, duration_min, actual_sec, status, started_at, target_end_at, remaining_sec, notes)
               VALUES (?, ?, ?, ?, ?, 0, 'active', ?, ?, ?, ?)""",
            (uid, req.note_id, req.item_uuid, req.session_type, dur, started_iso, target_iso, dur * 60, req.notes),
        )
        new_session = _hydrate_session(new_id)
        session_target = _target_from_session(new_session)
        if session_target:
            selected_target = _set_selected_target(uid, session_target)
        else:
            selected_target = _get_selected_target(uid)
        if req.preset_key:
            selected_preset = _set_selected_preset(uid, req.preset_key, req.session_type, dur)
        else:
            selected_preset = _get_selected_preset(uid)
        cycle_count = _set_cycle_count(uid, 0) if req.reset_cycle else _get_cycle_count(uid)

    notify_update("focus_updated", {
        "action": "started",
        "session_type": req.session_type,
        "note_id": req.note_id,
        "session": new_session,
        "selected_target": selected_target,
        "selected_preset": selected_preset,
        "cycle_count": cycle_count,
    })

    return {
        "active": True,
        "session": new_session,
        "selected_target": selected_target,
        "selected_preset": selected_preset,
        "cycle_count": cycle_count,
    }

@router.post("/advance")
def advance_focus_session(req: AdvanceFocusRequest, user: Dict[str, Any] = Depends(require_auth)):
    """Atomically complete an expired active session and start the next auto-cycle session.

    Guarantees that when multiple tabs or devices hit 00:00 (or wake from sleep later),
    exactly one wins the transition and carries forward the server's authoritative task/note.
    """
    uid = get_uid(user)
    now = datetime.now(timezone.utc)

    with transaction():
        row = query_one(
            "SELECT * FROM focus_sessions WHERE id = ? AND user_id = ? AND status = 'active'",
            (req.session_id, uid),
        )
        if not row:
            cur = _query_active_session(uid)
            return {
                "advanced": False,
                "already_handled": True,
                "active": bool(cur),
                "session": cur,
                "selected_target": _target_from_session(cur) or _get_selected_target(uid),
                "cycle_count": _get_cycle_count(uid),
            }

        # Guard against a device with a fast clock trying to advance before the session actually ends
        if row.get("target_end_at"):
            try:
                target_dt = parse_iso(row["target_end_at"])
                rem_sec = (target_dt - now).total_seconds()
                if rem_sec > 3:
                    hydrated = _hydrate_session(row["id"])
                    if hydrated:
                        hydrated["remaining_sec"] = max(0, int(rem_sec))
                    return {
                        "advanced": False,
                        "too_early": True,
                        "active": True,
                        "session": hydrated,
                        "selected_target": _target_from_session(hydrated) or _get_selected_target(uid),
                        "cycle_count": _get_cycle_count(uid),
                    }
            except Exception:
                pass

        total_sec = (row.get("duration_min") or 25) * 60
        updated_rows = execute_count(
            """UPDATE focus_sessions
               SET status = 'completed', completed_at = ?, actual_sec = ?, remaining_sec = 0
               WHERE id = ? AND user_id = ? AND status = 'active'""",
            (now.isoformat(), max(1, total_sec), row["id"], uid),
        )
        if updated_rows == 0:
            cur = _query_active_session(uid)
            return {
                "advanced": False,
                "already_handled": True,
                "active": bool(cur),
                "session": cur,
                "selected_target": _target_from_session(cur) or _get_selected_target(uid),
                "cycle_count": _get_cycle_count(uid),
            }

        completed_session = _hydrate_session(row["id"])

        prev_type = row.get("session_type") or "focus"
        interval = max(2, min(12, int(req.long_break_interval or 4)))
        cycle_count = _get_cycle_count(uid)

        if prev_type == "focus":
            cycle_count = _set_cycle_count(uid, cycle_count + 1)
            if (cycle_count % interval) == 0:
                next_type = "long_break"
                next_dur = max(1, min(180, int(req.break2_min or 15)))
            else:
                next_type = "short_break"
                next_dur = max(1, min(180, int(req.break1_min or 5)))
        else:
            next_type = "focus"
            next_dur = max(1, min(180, int(req.focus_min or 25)))

        # Carry over the authoritative target from the finished session row itself
        carry_note_id = row.get("note_id")
        carry_item_uuid = row.get("item_uuid")
        carry_notes = row.get("notes")

        target_end = now + timedelta(minutes=next_dur)
        new_id = execute(
            """INSERT INTO focus_sessions
               (user_id, note_id, item_uuid, session_type, duration_min, actual_sec, status, started_at, target_end_at, remaining_sec, notes)
               VALUES (?, ?, ?, ?, ?, 0, 'active', ?, ?, ?, ?)""",
            (uid, carry_note_id, carry_item_uuid, next_type, next_dur, now.isoformat(), target_end.isoformat(), next_dur * 60, carry_notes),
        )
        new_session = _hydrate_session(new_id)
        session_target = _target_from_session(new_session)
        selected_target = _set_selected_target(uid, session_target) if session_target else _get_selected_target(uid)

    notify_update("focus_updated", {
        "action": "advanced",
        "prev_session_id": row["id"],
        "prev_type": prev_type,
        "next_type": next_type,
        "session": new_session,
        "selected_target": selected_target,
        "cycle_count": cycle_count,
    })
    notify_update("analytics_updated", {})

    return {
        "advanced": True,
        "already_handled": False,
        "prev_type": prev_type,
        "next_type": next_type,
        "next_duration": next_dur,
        "cycle_count": cycle_count,
        "completed_session": completed_session,
        "active": True,
        "session": new_session,
        "selected_target": selected_target,
    }

@router.post("/pause")
def pause_focus_session(user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    row = query_one(
        "SELECT * FROM focus_sessions WHERE user_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
        (uid,)
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No active focus session to pause")

    now = datetime.now(timezone.utc)
    remaining_sec = row.get("remaining_sec") or (row["duration_min"] * 60)
    if row.get("target_end_at"):
        try:
            target = parse_iso(row["target_end_at"])
            remaining_sec = max(0, int((target - now).total_seconds()))
        except Exception:
            pass

    execute(
        "UPDATE focus_sessions SET status = 'paused', remaining_sec = ? WHERE id = ?",
        (remaining_sec, row["id"])
    )

    notify_update("focus_updated", {
        "action": "paused",
        "session_id": row["id"],
        "remaining_sec": remaining_sec
    })

    return {"ok": True, "remaining_sec": remaining_sec}

@router.post("/resume")
def resume_focus_session(user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    row = query_one(
        "SELECT * FROM focus_sessions WHERE user_id = ? AND status = 'paused' ORDER BY id DESC LIMIT 1",
        (uid,)
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No paused focus session to resume")

    now = datetime.now(timezone.utc)
    rem_sec = row.get("remaining_sec") or (row["duration_min"] * 60)
    target_end = now + timedelta(seconds=rem_sec)
    target_iso = target_end.isoformat()

    execute(
        "UPDATE focus_sessions SET status = 'active', target_end_at = ? WHERE id = ?",
        (target_iso, row["id"])
    )

    notify_update("focus_updated", {
        "action": "resumed",
        "session_id": row["id"],
        "target_end_at": target_iso,
        "remaining_sec": rem_sec
    })

    return {"ok": True, "target_end_at": target_iso, "remaining_sec": rem_sec}

@router.post("/stop")
def stop_focus_session(req: Optional[StopFocusRequest] = None, user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    now = datetime.now(timezone.utc)
    save_time = req.save_time if req else True
    explicit_sec = req.actual_sec if req else None

    row = query_one(
        "SELECT * FROM focus_sessions WHERE user_id = ? AND status IN ('active', 'paused') ORDER BY id DESC LIMIT 1",
        (uid,)
    )
    if not row:
        return {"ok": True, "actual_sec": 0}

    actual_sec = 0
    if save_time:
        if explicit_sec is not None:
            actual_sec = max(0, explicit_sec)
        else:
            total_sec = (row.get("duration_min") or 25) * 60
            rem = row.get("remaining_sec")
            if row["status"] == "active" and row.get("target_end_at"):
                try:
                    target = parse_iso(row["target_end_at"])
                    rem = max(0, int((target - now).total_seconds()))
                except Exception:
                    rem = 0
            elif rem is None:
                rem = 0
            actual_sec = max(0, total_sec - rem)

    if save_time and actual_sec >= 1:
        execute(
            """UPDATE focus_sessions
               SET status = 'completed', completed_at = ?, actual_sec = ?, remaining_sec = 0
               WHERE id = ?""",
            (now.isoformat(), actual_sec, row["id"])
        )
    else:
        execute(
            "UPDATE focus_sessions SET status = 'cancelled', remaining_sec = 0 WHERE id = ?",
            (row["id"],)
        )

    notify_update("focus_updated", {
        "action": "stopped",
        "session_id": row["id"],
        "saved_as_completed": (save_time and actual_sec >= 1),
        "actual_sec": actual_sec
    })
    notify_update("analytics_updated", {})
    return {"ok": True, "saved_as_completed": (save_time and actual_sec >= 1), "actual_sec": actual_sec, "session_id": row["id"]}

@router.post("/assign")
def assign_focus_task(req: AssignFocusTaskRequest, user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)

    target_session = None
    if req.session_id:
        target_session = query_one(
            "SELECT * FROM focus_sessions WHERE id = ? AND user_id = ?",
            (req.session_id, uid)
        )
        if not target_session:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Focus session {req.session_id} not found")
    else:
        # 1. Try active or paused session
        target_session = query_one(
            "SELECT * FROM focus_sessions WHERE user_id = ? AND status IN ('active', 'paused') ORDER BY id DESC LIMIT 1",
            (uid,)
        )
        # 2. Fall back to most recent completed session (allows assigning right after completing)
        if not target_session:
            target_session = query_one(
                "SELECT * FROM focus_sessions WHERE user_id = ? AND status = 'completed' ORDER BY id DESC LIMIT 1",
                (uid,)
            )

    if not target_session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No focus session found to assign")

    execute(
        "UPDATE focus_sessions SET note_id = ?, item_uuid = ?, notes = ? WHERE id = ?",
        (req.note_id, req.item_uuid, req.notes, target_session["id"])
    )

    updated = _hydrate_session(target_session["id"])

    # Only update the synced selected target when modifying an active/paused session
    if target_session.get("status") in ("active", "paused"):
        _set_selected_target(uid, _target_from_session(updated))

    notify_update("focus_updated", {
        "action": "assigned",
        "session_id": target_session["id"],
        "note_id": req.note_id,
        "item_uuid": req.item_uuid,
        "notes": req.notes,
        "session": updated
    })
    notify_update("analytics_updated", {})
    return {"ok": True, "session": updated}

@router.post("/sessions/{session_id}/assign")
def assign_specific_focus_session(session_id: int, req: AssignFocusTaskRequest, user: Dict[str, Any] = Depends(require_auth)):
    req.session_id = session_id
    return assign_focus_task(req, user)

@router.delete("/sessions/{session_id}")
def delete_focus_session(session_id: int, user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    row = query_one("SELECT id FROM focus_sessions WHERE id = ? AND user_id = ?", (session_id, uid))
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Focus session {session_id} not found")
    execute("DELETE FROM focus_sessions WHERE id = ? AND user_id = ?", (session_id, uid))
    notify_update("focus_updated", {"action": "deleted", "session_id": session_id})
    notify_update("analytics_updated", {})
    return {"ok": True, "deleted_id": session_id}

@router.post("/complete")
def complete_focus_session(req: CompleteFocusRequest, user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    now = datetime.now(timezone.utc)

    with transaction():
        if req.session_id:
            row = query_one(
                "SELECT * FROM focus_sessions WHERE id = ? AND user_id = ?",
                (req.session_id, uid)
            )
            if not row:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No active or paused session to complete")
            if row["status"] not in ("active", "paused"):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Focus session is already completed or no longer active")
        else:
            row = query_one(
                "SELECT * FROM focus_sessions WHERE user_id = ? AND status IN ('active', 'paused') ORDER BY id DESC LIMIT 1",
                (uid,)
            )
            if not row:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No active or paused session to complete")

        total_sec = (row.get("duration_min") or 25) * 60
        rem = row.get("remaining_sec") if row["status"] == "paused" else 0
        actual_sec = req.actual_sec if req.actual_sec is not None else max(1, total_sec - rem)

        updated_rows = execute_count(
            """UPDATE focus_sessions
               SET status = 'completed', completed_at = ?, actual_sec = ?, remaining_sec = 0, notes = COALESCE(?, notes)
               WHERE id = ? AND user_id = ? AND status IN ('active', 'paused')""",
            (now.isoformat(), actual_sec, req.notes, row["id"], uid)
        )
        if updated_rows == 0:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Focus session is already completed or no longer active")

        completed_session = _hydrate_session(row["id"])

    notify_update("focus_updated", {
        "action": "completed",
        "session_id": row["id"],
        "session_type": row["session_type"],
        "actual_sec": actual_sec,
        "session": completed_session
    })
    notify_update("analytics_updated", {})

    return {"ok": True, "actual_sec": actual_sec, "session": completed_session}

@router.get("/unassigned")
def get_unassigned_sessions(user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    rows = query_all(
        """SELECT fs.*, n.title as note_title, ci.text as item_text
           FROM focus_sessions fs
           LEFT JOIN notes n ON n.id = fs.note_id
           LEFT JOIN checklist_items ci ON ci.uuid = fs.item_uuid
           WHERE fs.user_id = ? AND fs.status = 'completed'
             AND (fs.note_id IS NULL AND fs.item_uuid IS NULL AND (fs.notes IS NULL OR trim(fs.notes) = ''))
           ORDER BY fs.id DESC""",
        (uid,)
    )
    total_sec = sum(r.get("actual_sec") or 0 for r in rows)
    return {
        "unassigned": rows,
        "count": len(rows),
        "total_unassigned_sec": total_sec,
        "total_unassigned_min": round(total_sec / 60, 1)
    }

@router.get("/summary")
def get_focus_summary(user: Dict[str, Any] = Depends(require_auth)):
    uid = get_uid(user)
    total_row = query_one(
        "SELECT COALESCE(SUM(actual_sec), 0) as total_sec, COUNT(*) as count FROM focus_sessions WHERE user_id = ? AND status = 'completed'",
        (uid,)
    )
    unassigned_row = query_one(
        """SELECT COALESCE(SUM(actual_sec), 0) as total_sec, COUNT(*) as count FROM focus_sessions
           WHERE user_id = ? AND status = 'completed'
             AND (note_id IS NULL AND item_uuid IS NULL AND (notes IS NULL OR trim(notes) = ''))""",
        (uid,)
    )
    item_rows = query_all(
        """SELECT fs.item_uuid, ci.text as item_text, ci.note_id, n.title as note_title,
                  COALESCE(SUM(fs.actual_sec), 0) as total_sec, COUNT(fs.id) as session_count
           FROM focus_sessions fs
           JOIN checklist_items ci ON ci.uuid = fs.item_uuid
           LEFT JOIN notes n ON n.id = ci.note_id
           WHERE fs.user_id = ? AND fs.status = 'completed' AND fs.item_uuid IS NOT NULL
           GROUP BY fs.item_uuid, ci.text, ci.note_id, n.title""",
        (uid,)
    )
    note_rows = query_all(
        """SELECT fs.note_id, n.title as note_title, n.color as note_color,
                  COALESCE(SUM(fs.actual_sec), 0) as total_sec, COUNT(fs.id) as session_count
           FROM focus_sessions fs
           JOIN notes n ON n.id = fs.note_id
           WHERE fs.user_id = ? AND fs.status = 'completed' AND fs.note_id IS NOT NULL
           GROUP BY fs.note_id, n.title, n.color""",
        (uid,)
    )
    items_map = {
        r["item_uuid"]: {
            "total_sec": r["total_sec"],
            "total_min": round(r["total_sec"] / 60, 1),
            "session_count": r["session_count"],
            "text": r["item_text"],
            "note_title": r["note_title"]
        }
        for r in item_rows
    }
    notes_map = {
        r["note_id"]: {
            "total_sec": r["total_sec"],
            "total_min": round(r["total_sec"] / 60, 1),
            "session_count": r["session_count"],
            "title": r["note_title"],
            "color": r["note_color"]
        }
        for r in note_rows
    }

    total_sec = total_row["total_sec"] if total_row else 0
    unassigned_sec = unassigned_row["total_sec"] if unassigned_row else 0

    return {
        "total_sec": total_sec,
        "total_min": round(total_sec / 60, 1),
        "total_count": total_row["count"] if total_row else 0,
        "unassigned_sec": unassigned_sec,
        "unassigned_min": round(unassigned_sec / 60, 1),
        "unassigned_count": unassigned_row["count"] if unassigned_row else 0,
        "assigned_sec": max(0, total_sec - unassigned_sec),
        "assigned_min": round(max(0, total_sec - unassigned_sec) / 60, 1),
        "by_item": items_map,
        "by_note": notes_map
    }

@router.get("/history")
def get_focus_history(user: Dict[str, Any] = Depends(require_auth), unassigned_only: bool = Query(False), limit: int = Query(100)):
    uid = get_uid(user)
    where_extra = ""
    if unassigned_only:
        where_extra = " AND (fs.note_id IS NULL AND fs.item_uuid IS NULL AND (fs.notes IS NULL OR trim(fs.notes) = ''))"

    lim = max(1, min(200, limit))
    rows = query_all(
        f"""SELECT fs.*, n.title as note_title, n.color as note_color, ci.text as item_text, ci.checked as item_checked
           FROM focus_sessions fs
           LEFT JOIN notes n ON n.id = fs.note_id
           LEFT JOIN checklist_items ci ON ci.uuid = fs.item_uuid
           WHERE fs.user_id = ? AND fs.status = 'completed'{where_extra}
           ORDER BY fs.id DESC LIMIT ?""",
        (uid, lim)
    )
    for r in rows:
        is_assigned = bool(r.get("note_id") or r.get("item_uuid") or (r.get("notes") and str(r["notes"]).strip()))
        r["is_assigned"] = is_assigned

    return {"history": rows}

