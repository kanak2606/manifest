import asyncio
import importlib.util
import json
import shutil
import threading
import time
import urllib.parse
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from ..auth import require_auth
from ..config import BASE_DIR, DATA_DIR
from ..database import query_all, query_one, transaction

router = APIRouter(prefix="/api/agy", tags=["agy"])

_CHECK_PY_PATH = BASE_DIR / "scripts" / "agy" / "Check.py"
_check_mod_lock = threading.Lock()
_check_mod = None

_oauth_lock = threading.Lock()
_oauth_sessions: Dict[str, Dict[str, Any]] = {}

_inflight_lock = threading.Lock()
_inflight_quota: Dict[str, Dict[str, Any]] = {}


def _load_check_module():
    global _check_mod
    if _check_mod is not None:
        return _check_mod
    with _check_mod_lock:
        if _check_mod is not None:
            return _check_mod
        if not _CHECK_PY_PATH.exists():
            raise RuntimeError(f"Local AGY script not found at {_CHECK_PY_PATH}")
        spec = importlib.util.spec_from_file_location("agy_check_local", str(_CHECK_PY_PATH))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Failed to load spec for {_CHECK_PY_PATH}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        profiles_dir = Path(DATA_DIR) / "agy_accounts"
        profiles_dir.mkdir(parents=True, exist_ok=True)
        mod.PROFILES_ROOT = profiles_dir
        mod.CLIENT_CACHE_PATH = profiles_dir / ".oauth_client.json"
        _check_mod = mod
        return mod


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _is_weekly_quota(q: Dict[str, Any]) -> bool:
    win = (q.get("window") or "").lower()
    bid = (q.get("bucketId") or "").lower()
    return "weekly" in win or "weekly" in bid


def _pick_display_quota(acct: Dict[str, Any], prefer_bucket: Optional[str] = None) -> Optional[Dict[str, Any]]:
    quotas = acct.get("quotas") or []
    if not quotas:
        return None
    if prefer_bucket:
        for q in quotas:
            if q.get("bucketId") == prefer_bucket:
                return q
    weekly = [q for q in quotas if _is_weekly_quota(q)]
    non_zero_weekly = [q for q in weekly if float(q.get("percentLeft") or 0.0) > 0.0]
    if non_zero_weekly:
        return min(non_zero_weekly, key=lambda q: float(q.get("percentLeft") or 0.0))
    if weekly:
        return weekly[0]
    return quotas[0]


def _pick_5h_quota(acct: Dict[str, Any], prefer_q: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    quotas = acct.get("quotas") or []
    short = [q for q in quotas if not _is_weekly_quota(q)]
    if not short:
        return None
    if prefer_q and not _is_weekly_quota(prefer_q):
        return prefer_q
    # Prefer matching model family to weekly pool or whichever 5h pool has consumption
    if prefer_q:
        p_grp = (prefer_q.get("group") or "").lower()
        p_bid = (prefer_q.get("bucketId") or "").lower()
        for sq in short:
            sg = (sq.get("group") or "").lower()
            sb = (sq.get("bucketId") or "").lower()
            if ("gemini" in p_grp or "gemini" in p_bid) and ("gemini" in sg or "gemini" in sb):
                return sq
            if ("claude" in p_grp or "claude" in p_bid or "gpt" in p_grp) and ("claude" in sg or "gpt" in sg or "claude" in sb):
                return sq
    consumed = [sq for sq in short if float(sq.get("percentLeft") or 100.0) < 100.0]
    if consumed:
        return min(consumed, key=lambda q: float(q.get("percentLeft") or 100.0))
    return short[0]


def _pick_weekly_quota_for_active(acct: Dict[str, Any], prefer_q: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    if prefer_q and _is_weekly_quota(prefer_q):
        return prefer_q
    weekly = [q for q in (acct.get("quotas") or []) if _is_weekly_quota(q)]
    if not weekly:
        return None
    if prefer_q:
        p_grp = (prefer_q.get("group") or "").lower()
        p_bid = (prefer_q.get("bucketId") or "").lower()
        for wq in weekly:
            wg = (wq.get("group") or "").lower()
            wb = (wq.get("bucketId") or "").lower()
            if ("gemini" in p_grp or "gemini" in p_bid) and ("gemini" in wg or "gemini" in wb):
                return wq
            if ("claude" in p_grp or "claude" in p_bid or "gpt" in p_grp) and ("claude" in wg or "gpt" in wg or "claude" in wb):
                return wq
    non_zero = [wq for wq in weekly if float(wq.get("percentLeft") or 0.0) > 0.0]
    if non_zero:
        return min(non_zero, key=lambda q: float(q.get("percentLeft") or 0.0))
    return weekly[0]


def _build_active_record(acct: Dict[str, Any], q: Optional[Dict[str, Any]], mode: str, detected_at: str) -> Dict[str, Any]:
    q_7d = _pick_weekly_quota_for_active(acct, q) or q
    q_5h = _pick_5h_quota(acct, q)
    pct_7d = round(float(q_7d.get("percentLeft") or 0.0), 1) if q_7d else 0.0
    used_7d = round(max(0.0, min(100.0, 100.0 - pct_7d)), 1)
    has_5h = q_5h is not None
    pct_5h_left = round(float(q_5h.get("percentLeft") or 0.0), 1) if q_5h else None
    pct_5h_used = round(max(0.0, min(100.0, 100.0 - pct_5h_left)), 1) if pct_5h_left is not None else None

    return {
        "workspace": acct.get("workspace"),
        "email": acct.get("email") or acct.get("workspace"),
        "tier": acct.get("tier") or "Free",
        "bucketId": q_7d.get("bucketId") if q_7d else (q.get("bucketId") if q else None),
        "poolGroup": q_7d.get("group") if q_7d else (q.get("group") if q else None),
        "window": q_7d.get("window") if q_7d else (q.get("window") if q else None),
        "percentLeft": pct_7d,
        "sevenDayLeft": pct_7d,
        "sevenDayUsed": used_7d,
        "sevenDayResetIn": q_7d.get("resetIn") if q_7d else None,
        "sevenDayResetAt": q_7d.get("resetAt") if q_7d else None,
        "hasFiveHour": has_5h,
        "fiveHourLeft": pct_5h_left,
        "fiveHourUsed": pct_5h_used,
        "fiveHourGroup": q_5h.get("group") if q_5h else None,
        "fiveHourResetIn": q_5h.get("resetIn") if q_5h else None,
        "fiveHourResetAt": q_5h.get("resetAt") if q_5h else None,
        "mode": mode,
        "detectedAt": detected_at,
    }


def _update_and_get_active_account(accounts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    valid_by_ws = {
        str(a.get("workspace")): a
        for a in accounts
        if "error" not in a and a.get("workspace")
    }
    now_iso = datetime.now(timezone.utc).isoformat()

    raw_row = query_one("SELECT value FROM app_config WHERE key = 'agy_active_tracker'")
    state: Dict[str, Any] = {}
    if raw_row and raw_row.get("value"):
        try:
            state = json.loads(raw_row["value"]) or {}
        except Exception:
            state = {}

    prev_pools: Dict[str, Dict[str, float]] = state.get("lastPools") or {}
    prev_active: Optional[Dict[str, Any]] = state.get("active")

    new_pools: Dict[str, Dict[str, float]] = {}
    best_ws = None
    best_q = None
    best_score = -1.0

    for ws, acct in valid_by_ws.items():
        quotas = acct.get("quotas") or []
        ws_map: Dict[str, float] = {}
        ws_prev = prev_pools.get(ws) or {}
        w_best_q = None
        w_best_drop = 0.0
        s_best_q = None
        s_best_drop = 0.0

        for q in quotas:
            bid = str(q.get("bucketId") or q.get("group") or "")
            if not bid:
                continue
            cur_pct = float(q.get("percentLeft") or 0.0)
            ws_map[bid] = cur_pct
            prev_pct = ws_prev.get(bid)
            if prev_pct is not None:
                drop = float(prev_pct) - cur_pct
                if drop >= 0.05:
                    if _is_weekly_quota(q):
                        if drop > w_best_drop:
                            w_best_drop = drop
                            w_best_q = q
                    else:
                        if drop > s_best_drop:
                            s_best_drop = drop
                            s_best_q = q

        new_pools[ws] = ws_map
        score = w_best_drop * 1.5 + s_best_drop * 0.6
        if score > 0 and score > best_score:
            best_score = score
            best_ws = ws
            best_q = w_best_q or s_best_q or _pick_display_quota(acct)

    new_active: Optional[Dict[str, Any]] = None
    if best_ws and best_ws in valid_by_ws:
        new_active = _build_active_record(valid_by_ws[best_ws], best_q, "depleting", now_iso)
    elif prev_active and str(prev_active.get("workspace") or "") in valid_by_ws:
        ws = str(prev_active["workspace"])
        acct = valid_by_ws[ws]
        pref_bucket = prev_active.get("bucketId")
        matched_q = _pick_display_quota(acct, pref_bucket)
        # If auto-detected previous account just hit 0% and another account is actively partial, switch cleanly
        if (
            prev_active.get("mode") != "manual"
            and matched_q is not None
            and float(matched_q.get("percentLeft") or 0.0) <= 0.0
        ):
            inferred = None
            inferred_q = None
            best_rem = 100.0
            for c_ws, c_acct in valid_by_ws.items():
                for q in c_acct.get("quotas") or []:
                    if _is_weekly_quota(q):
                        p_left = float(q.get("percentLeft") or 0.0)
                        if 0.0 < p_left < 100.0 and p_left < best_rem:
                            best_rem = p_left
                            inferred = c_acct
                            inferred_q = q
            if inferred and inferred_q:
                new_active = _build_active_record(inferred, inferred_q, "inferred", now_iso)
            else:
                new_active = _build_active_record(
                    acct, matched_q, prev_active.get("mode") or "sticky", prev_active.get("detectedAt") or now_iso
                )
        else:
            new_active = _build_active_record(
                acct, matched_q, prev_active.get("mode") or "sticky", prev_active.get("detectedAt") or now_iso
            )
    else:
        # First-run inference heuristic: partially depleted active weekly pool (<100% and >0%), lowest positive first
        best_acct = None
        best_inf_q = None
        best_rem = 100.0
        for acct in valid_by_ws.values():
            for q in acct.get("quotas") or []:
                if _is_weekly_quota(q):
                    p_left = float(q.get("percentLeft") or 0.0)
                    if 0.0 < p_left < 100.0 and p_left < best_rem:
                        best_rem = p_left
                        best_acct = acct
                        best_inf_q = q
        if best_acct and best_inf_q:
            new_active = _build_active_record(best_acct, best_inf_q, "inferred", now_iso)
        else:
            # Fallback to 5h partially consumed pool if all weekly pools are untouched or exhausted
            for acct in valid_by_ws.values():
                for q in acct.get("quotas") or []:
                    if not _is_weekly_quota(q):
                        p_left = float(q.get("percentLeft") or 0.0)
                        if 0.0 < p_left < 100.0:
                            new_active = _build_active_record(acct, q, "inferred", now_iso)
                            break
                if new_active:
                    break

    new_quotas: Dict[str, Any] = {
        ws: {
            "workspace": ws,
            "email": acct.get("email") or ws,
            "tier": acct.get("tier") or "Free",
            "quotas": acct.get("quotas") or [],
        }
        for ws, acct in valid_by_ws.items()
    }

    with transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_config (key, value) VALUES ('agy_active_tracker', ?)",
            (json.dumps({"lastPools": new_pools, "lastQuotas": new_quotas, "active": new_active}),),
        )
    return new_active


def _record_agy_usage(payload: Dict[str, Any]) -> None:
    """Persist per-pool weekly cycle high-water marks and daily fleet snapshots."""
    accounts = payload.get("accounts") or []
    summary = payload.get("summary") or {}
    if not accounts and not summary:
        return

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    today_str = datetime.now().strftime("%Y-%m-%d")

    with transaction() as conn:
        for acct in accounts:
            if "error" in acct:
                continue
            ws = str(acct.get("workspace") or "").strip()
            if not ws:
                continue
            email = acct.get("email") or ws
            tier = acct.get("tier") or "Free"

            existing_rows = conn.execute(
                """
                SELECT id, bucket_id, cycle_key, reset_at_iso,
                       est_tokens_m_low, est_tokens_m, est_tokens_m_high,
                       est_usd_low, est_usd, est_usd_high,
                       est_inr_low, est_inr, est_inr_high, used_percent
                FROM agy_pool_cycles
                WHERE workspace = ?
                """,
                (ws,),
            ).fetchall()

            for q in acct.get("quotas") or []:
                if not _is_weekly_quota(q):
                    continue
                bucket_id = str(q.get("bucketId") or q.get("group") or "weekly")
                pool_group = str(q.get("group") or bucket_id)
                reset_raw = q.get("resetTime") or q.get("resetAt")
                reset_dt = _parse_iso_dt(reset_raw)

                used_pct = float(q.get("usedPercent") or 0.0)
                tok_low = float(q.get("estTokensMLow") or 0.0)
                tok_mid = float(q.get("estTokensM") or 0.0)
                tok_high = float(q.get("estTokensMHigh") or 0.0)
                usd_low = float(q.get("estUsdLow") or 0.0)
                usd_mid = float(q.get("estUsd") or 0.0)
                usd_high = float(q.get("estUsdHigh") or 0.0)
                inr_low = float(q.get("estInrLow") or 0.0)
                inr_mid = float(q.get("estInr") or 0.0)
                inr_high = float(q.get("estInrHigh") or 0.0)

                if used_pct <= 0.0 and usd_mid <= 0.0 and tok_mid <= 0.0:
                    continue

                matched_row = None
                if reset_dt is not None:
                    for row in existing_rows:
                        if row["bucket_id"] != bucket_id:
                            continue
                        row_dt = _parse_iso_dt(row["reset_at_iso"])
                        if row_dt is not None and abs((reset_dt - row_dt).total_seconds()) <= 7200:
                            matched_row = row
                            break
                else:
                    # Fallback cycle key grouped by ISO week when resetTime is unavailable
                    iso_yr, iso_wk, _ = now_dt.isocalendar()
                    fallback_key = f"week:{iso_yr}-W{iso_wk:02d}"
                    for row in existing_rows:
                        if row["bucket_id"] == bucket_id and row["cycle_key"] == fallback_key:
                            matched_row = row
                            break

                if matched_row is not None:
                    conn.execute(
                        """
                        UPDATE agy_pool_cycles
                        SET email = ?,
                            tier = ?,
                            pool_group = ?,
                            reset_at_iso = COALESCE(?, reset_at_iso),
                            used_percent = MAX(used_percent, ?),
                            est_tokens_m_low = MAX(est_tokens_m_low, ?),
                            est_tokens_m = MAX(est_tokens_m, ?),
                            est_tokens_m_high = MAX(est_tokens_m_high, ?),
                            est_usd_low = MAX(est_usd_low, ?),
                            est_usd = MAX(est_usd, ?),
                            est_usd_high = MAX(est_usd_high, ?),
                            est_inr_low = MAX(est_inr_low, ?),
                            est_inr = MAX(est_inr, ?),
                            est_inr_high = MAX(est_inr_high, ?),
                            last_seen_at = ?
                        WHERE id = ?
                        """,
                        (
                            email,
                            tier,
                            pool_group,
                            reset_dt.isoformat() if reset_dt else None,
                            used_pct,
                            tok_low,
                            tok_mid,
                            tok_high,
                            usd_low,
                            usd_mid,
                            usd_high,
                            inr_low,
                            inr_mid,
                            inr_high,
                            now_iso,
                            matched_row["id"],
                        ),
                    )
                else:
                    if reset_dt is not None:
                        cycle_key = f"reset:{reset_dt.strftime('%Y-%m-%dT%H')}"
                        reset_iso = reset_dt.isoformat()
                    else:
                        iso_yr, iso_wk, _ = now_dt.isocalendar()
                        cycle_key = f"week:{iso_yr}-W{iso_wk:02d}"
                        reset_iso = None
                    conn.execute(
                        """
                        INSERT INTO agy_pool_cycles (
                            workspace, email, tier, bucket_id, pool_group, cycle_key, reset_at_iso,
                            used_percent, est_tokens_m_low, est_tokens_m, est_tokens_m_high,
                            est_usd_low, est_usd, est_usd_high,
                            est_inr_low, est_inr, est_inr_high,
                            first_seen_at, last_seen_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(workspace, bucket_id, cycle_key) DO UPDATE SET
                            email = excluded.email,
                            tier = excluded.tier,
                            pool_group = excluded.pool_group,
                            reset_at_iso = COALESCE(excluded.reset_at_iso, agy_pool_cycles.reset_at_iso),
                            used_percent = MAX(agy_pool_cycles.used_percent, excluded.used_percent),
                            est_tokens_m_low = MAX(agy_pool_cycles.est_tokens_m_low, excluded.est_tokens_m_low),
                            est_tokens_m = MAX(agy_pool_cycles.est_tokens_m, excluded.est_tokens_m),
                            est_tokens_m_high = MAX(agy_pool_cycles.est_tokens_m_high, excluded.est_tokens_m_high),
                            est_usd_low = MAX(agy_pool_cycles.est_usd_low, excluded.est_usd_low),
                            est_usd = MAX(agy_pool_cycles.est_usd, excluded.est_usd),
                            est_usd_high = MAX(agy_pool_cycles.est_usd_high, excluded.est_usd_high),
                            est_inr_low = MAX(agy_pool_cycles.est_inr_low, excluded.est_inr_low),
                            est_inr = MAX(agy_pool_cycles.est_inr, excluded.est_inr),
                            est_inr_high = MAX(agy_pool_cycles.est_inr_high, excluded.est_inr_high),
                            last_seen_at = excluded.last_seen_at
                        """,
                        (
                            ws,
                            email,
                            tier,
                            bucket_id,
                            pool_group,
                            cycle_key,
                            reset_iso,
                            used_pct,
                            tok_low,
                            tok_mid,
                            tok_high,
                            usd_low,
                            usd_mid,
                            usd_high,
                            inr_low,
                            inr_mid,
                            inr_high,
                            now_iso,
                            now_iso,
                        ),
                    )

        totals_row = conn.execute(
            """
            SELECT COALESCE(SUM(est_tokens_m), 0.0) AS tot_tok,
                   COALESCE(SUM(est_usd), 0.0) AS tot_usd,
                   COALESCE(SUM(est_inr), 0.0) AS tot_inr
            FROM agy_pool_cycles
            """
        ).fetchone()
        all_tok = round(float(totals_row["tot_tok"] or 0.0), 2) if totals_row else 0.0
        all_usd = round(float(totals_row["tot_usd"] or 0.0), 2) if totals_row else 0.0
        all_inr = round(float(totals_row["tot_inr"] or 0.0), 2) if totals_row else 0.0

        conn.execute(
            """
            INSERT INTO agy_daily_snapshots (
                snapshot_date, total_accounts, active_accounts, exhausted_accounts,
                usd_to_inr, week_tokens_m, week_usd, week_inr,
                all_time_tokens_m, all_time_usd, all_time_inr, avg_percent_left, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(snapshot_date) DO UPDATE SET
                total_accounts = excluded.total_accounts,
                active_accounts = excluded.active_accounts,
                exhausted_accounts = excluded.exhausted_accounts,
                usd_to_inr = excluded.usd_to_inr,
                week_tokens_m = MAX(agy_daily_snapshots.week_tokens_m, excluded.week_tokens_m),
                week_usd = MAX(agy_daily_snapshots.week_usd, excluded.week_usd),
                week_inr = MAX(agy_daily_snapshots.week_inr, excluded.week_inr),
                all_time_tokens_m = MAX(agy_daily_snapshots.all_time_tokens_m, excluded.all_time_tokens_m),
                all_time_usd = MAX(agy_daily_snapshots.all_time_usd, excluded.all_time_usd),
                all_time_inr = MAX(agy_daily_snapshots.all_time_inr, excluded.all_time_inr),
                avg_percent_left = excluded.avg_percent_left,
                updated_at = excluded.updated_at
            """,
            (
                today_str,
                int(summary.get("totalCount") or 0),
                int(summary.get("activeCount") or 0),
                int(summary.get("exhaustedCount") or 0),
                float(summary.get("usdToInr") or 0.0),
                float(summary.get("estTokensM") or 0.0),
                float(summary.get("estUsd") or 0.0),
                float(summary.get("estInr") or 0.0),
                all_tok,
                all_usd,
                all_inr,
                float(summary.get("avgPercentLeft") or 0.0),
                now_iso,
            ),
        )


def _fetch_quota_sync() -> Dict[str, Any]:
    mod = _load_check_module()
    root_key = str(mod.PROFILES_ROOT)
    is_leader = False
    entry = None
    with _inflight_lock:
        existing = _inflight_quota.get(root_key)
        if existing is not None:
            entry = existing
        else:
            entry = {"event": threading.Event(), "result": None, "error": None}
            _inflight_quota[root_key] = entry
            is_leader = True

    if not is_leader:
        entry["event"].wait(timeout=60)
        if entry["error"] is not None:
            raise entry["error"]
        if entry["result"] is not None:
            return entry["result"]

    try:
        res = _fetch_quota_uncached_sync(mod)
        entry["result"] = res
        return res
    except Exception as exc:
        entry["error"] = exc
        raise
    finally:
        if is_leader:
            entry["event"].set()
            with _inflight_lock:
                if _inflight_quota.get(root_key) is entry:
                    _inflight_quota.pop(root_key, None)


def _fetch_quota_uncached_sync(mod) -> Dict[str, Any]:
    workspaces = mod.list_saved_workspaces()
    if not workspaces:
        usd_to_inr, fx_source = mod.fetch_usd_to_inr()
        return {
            "accounts": [],
            "summary": {
                "totalCount": 0,
                "validCount": 0,
                "errorCount": 0,
                "activeCount": 0,
                "exhaustedCount": 0,
                "usdToInr": usd_to_inr,
                "fxSource": fx_source,
                "estTokensMLow": 0.0,
                "estTokensM": 0.0,
                "estTokensMHigh": 0.0,
                "remTokensMLow": 0.0,
                "remTokensM": 0.0,
                "remTokensMHigh": 0.0,
                "fullWeekTokensMLow": 0.0,
                "fullWeekTokensM": 0.0,
                "fullWeekTokensMHigh": 0.0,
                "estUsdLow": 0.0,
                "estUsd": 0.0,
                "estUsdHigh": 0.0,
                "estInrLow": 0.0,
                "estInr": 0.0,
                "estInrHigh": 0.0,
                "fullWeekUsdLow": 0.0,
                "fullWeekUsd": 0.0,
                "fullWeekUsdHigh": 0.0,
                "fullWeekInr": 0.0,
                "remainingUsdLow": 0.0,
                "remainingUsd": 0.0,
                "remainingUsdHigh": 0.0,
                "remainingInrLow": 0.0,
                "remainingInr": 0.0,
                "remainingInrHigh": 0.0,
                "avgPercentLeft": 0.0,
            },
            "fetchedAt": datetime.now(timezone.utc).isoformat(),
        }

    client_id, client_secret = mod.get_primary_oauth_pair()
    with ThreadPoolExecutor(max_workers=min(16, len(workspaces) + 1)) as pool:
        fx_future = pool.submit(mod.fetch_usd_to_inr)
        futures = [
            pool.submit(mod.check_workspace_quota, ws, client_id, client_secret, False)
            for ws in workspaces
        ]
        usd_to_inr, fx_source = fx_future.result()
        results = sorted([f.result() for f in futures], key=mod.account_sort_key)

    for res in results:
        mod.enrich_account_usage(res, usd_to_inr)

    valid_results = [r for r in results if "error" not in r]
    tot_tok_low = round(sum(r["usage"]["estTokensMLow"] for r in valid_results), 1)
    tot_tok_mid = round(sum(r["usage"]["estTokensM"] for r in valid_results), 1)
    tot_tok_high = round(sum(r["usage"]["estTokensMHigh"] for r in valid_results), 1)
    rem_tok_low = round(sum(r["usage"].get("remTokensMLow", 0.0) for r in valid_results), 1)
    rem_tok_mid = round(sum(r["usage"].get("remTokensM", 0.0) for r in valid_results), 1)
    rem_tok_high = round(sum(r["usage"].get("remTokensMHigh", 0.0) for r in valid_results), 1)
    full_tok_low = round(sum(r["usage"].get("fullWeekTokensMLow", 0.0) for r in valid_results), 1)
    full_tok_mid = round(sum(r["usage"].get("fullWeekTokensM", 0.0) for r in valid_results), 1)
    full_tok_high = round(sum(r["usage"].get("fullWeekTokensMHigh", 0.0) for r in valid_results), 1)

    tot_usd_low = round(sum(r["usage"]["estUsdLow"] for r in valid_results), 2)
    tot_usd_mid = round(sum(r["usage"]["estUsd"] for r in valid_results), 2)
    tot_usd_high = round(sum(r["usage"]["estUsdHigh"] for r in valid_results), 2)
    tot_inr_low = round(tot_usd_low * usd_to_inr, 2)
    tot_inr_mid = round(tot_usd_mid * usd_to_inr, 2)
    tot_inr_high = round(tot_usd_high * usd_to_inr, 2)

    full_usd_low = round(sum(r["usage"]["fullWeekUsdLow"] for r in valid_results), 2)
    full_usd_mid = round(sum(r["usage"]["fullWeekUsd"] for r in valid_results), 2)
    full_usd_high = round(sum(r["usage"]["fullWeekUsdHigh"] for r in valid_results), 2)
    full_inr_mid = round(full_usd_mid * usd_to_inr, 2)

    rem_usd_low = round(sum(r["usage"].get("remUsdLow", max(0.0, r["usage"]["fullWeekUsdLow"] - r["usage"]["estUsdLow"])) for r in valid_results), 2)
    rem_usd_mid = round(sum(r["usage"].get("remUsd", max(0.0, r["usage"]["fullWeekUsd"] - r["usage"]["estUsd"])) for r in valid_results), 2)
    rem_usd_high = round(sum(r["usage"].get("remUsdHigh", max(0.0, r["usage"]["fullWeekUsdHigh"] - r["usage"]["estUsdHigh"])) for r in valid_results), 2)
    rem_inr_low = round(rem_usd_low * usd_to_inr, 2)
    rem_inr_mid = round(rem_usd_mid * usd_to_inr, 2)
    rem_inr_high = round(rem_usd_high * usd_to_inr, 2)

    exhausted_accts = sum(
        1
        for r in valid_results
        if r["usage"]["weeklyPools"] > 0
        and r["usage"]["weeklyPoolsExhausted"] == r["usage"]["weeklyPools"]
    )
    active_accts = len(valid_results) - exhausted_accts

    weekly_pcts = []
    for r in valid_results:
        for q in r.get("quotas") or []:
            is_weekly = "weekly" in (q.get("window") or "").lower() or "weekly" in (
                q.get("bucketId") or ""
            ).lower()
            if is_weekly:
                weekly_pcts.append(float(q.get("percentLeft", 0.0)))
    avg_pct_left = round(sum(weekly_pcts) / len(weekly_pcts), 1) if weekly_pcts else 0.0

    payload = {
        "accounts": results,
        "summary": {
            "totalCount": len(results),
            "validCount": len(valid_results),
            "errorCount": len(results) - len(valid_results),
            "activeCount": active_accts,
            "exhaustedCount": exhausted_accts,
            "usdToInr": usd_to_inr,
            "fxSource": fx_source,
            "estTokensMLow": tot_tok_low,
            "estTokensM": tot_tok_mid,
            "estTokensMHigh": tot_tok_high,
            "remTokensMLow": rem_tok_low,
            "remTokensM": rem_tok_mid,
            "remTokensMHigh": rem_tok_high,
            "fullWeekTokensMLow": full_tok_low,
            "fullWeekTokensM": full_tok_mid,
            "fullWeekTokensMHigh": full_tok_high,
            "estUsdLow": tot_usd_low,
            "estUsd": tot_usd_mid,
            "estUsdHigh": tot_usd_high,
            "estInrLow": tot_inr_low,
            "estInr": tot_inr_mid,
            "estInrHigh": tot_inr_high,
            "fullWeekUsdLow": full_usd_low,
            "fullWeekUsd": full_usd_mid,
            "fullWeekUsdHigh": full_usd_high,
            "fullWeekInr": full_inr_mid,
            "remainingUsdLow": rem_usd_low,
            "remainingUsd": rem_usd_mid,
            "remainingUsdHigh": rem_usd_high,
            "remainingInrLow": rem_inr_low,
            "remainingInr": rem_inr_mid,
            "remainingInrHigh": rem_inr_high,
            "avgPercentLeft": avg_pct_left,
            "avgPercentUsed": round(max(0.0, min(100.0, 100.0 - avg_pct_left)), 1),
        },
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
    }
    try:
        _record_agy_usage(payload)
    except Exception:
        pass
    try:
        active_acct = _update_and_get_active_account(results)
        payload["activeAccount"] = active_acct
        payload["summary"]["activeAccount"] = active_acct
    except Exception:
        payload["activeAccount"] = None
    return payload


def _build_agy_analytics_sync(days: int = 30) -> Dict[str, Any]:
    quota_payload = _fetch_quota_sync()
    summary = quota_payload.get("summary") or {}
    accounts = quota_payload.get("accounts") or []
    usd_to_inr = float(summary.get("usdToInr") or 85.0)

    cycle_rows = query_all(
        """
        SELECT workspace,
               MAX(email) AS email,
               MAX(tier) AS tier,
               COUNT(DISTINCT cycle_key) AS cycles_count,
               COALESCE(SUM(est_tokens_m_low), 0.0) AS tot_tok_low,
               COALESCE(SUM(est_tokens_m), 0.0) AS tot_tok,
               COALESCE(SUM(est_tokens_m_high), 0.0) AS tot_tok_high,
               COALESCE(SUM(est_usd_low), 0.0) AS tot_usd_low,
               COALESCE(SUM(est_usd), 0.0) AS tot_usd,
               COALESCE(SUM(est_usd_high), 0.0) AS tot_usd_high,
               COALESCE(SUM(est_inr_low), 0.0) AS tot_inr_low,
               COALESCE(SUM(est_inr), 0.0) AS tot_inr,
               COALESCE(SUM(est_inr_high), 0.0) AS tot_inr_high,
               MIN(first_seen_at) AS first_seen_at,
               MAX(last_seen_at) AS last_seen_at
        FROM agy_pool_cycles
        GROUP BY workspace
        """
    )
    by_ws_history = {r["workspace"]: r for r in cycle_rows}

    pool_totals: Dict[str, Dict[str, Any]] = {
        "gemini": {"key": "gemini", "label": "Gemini 3.1 / 3 Pro", "usedUsd": 0.0, "usedInr": 0.0, "remUsd": 0.0, "remInr": 0.0, "tokensM": 0.0, "remTokensM": 0.0, "fullTokensM": 0.0, "fullWeekUsd": 0.0, "percentLeftSum": 0.0, "poolCount": 0, "exhaustedPools": 0},
        "claude": {"key": "claude", "label": "Claude & GPT-OSS", "usedUsd": 0.0, "usedInr": 0.0, "remUsd": 0.0, "remInr": 0.0, "tokensM": 0.0, "remTokensM": 0.0, "fullTokensM": 0.0, "fullWeekUsd": 0.0, "percentLeftSum": 0.0, "poolCount": 0, "exhaustedPools": 0},
    }
    tier_counts: Dict[str, int] = {}
    account_analytics: List[Dict[str, Any]] = []
    seen_workspaces = set()

    for acct in accounts:
        ws = str(acct.get("workspace") or "")
        seen_workspaces.add(ws)
        hist = by_ws_history.get(ws) or {}
        usage = acct.get("usage") or {}
        tier = acct.get("tier") or "Free"
        tier_counts[tier] = tier_counts.get(tier, 0) + 1

        gem_q = None
        claude_q = None
        five_h_q = None
        gem_used_usd = 0.0
        gem_rem_usd = 0.0
        gem_tok = 0.0
        gem_rem_tok = 0.0
        claude_used_usd = 0.0
        claude_rem_usd = 0.0
        claude_tok = 0.0
        claude_rem_tok = 0.0
        next_reset_in = None
        next_reset_at = None

        for q in acct.get("quotas") or []:
            bid = (q.get("bucketId") or "").lower()
            grp = (q.get("group") or "").lower()
            if _is_weekly_quota(q):
                is_gem = "gemini" in bid or "gemini" in grp
                target_pool = pool_totals["gemini"] if is_gem else pool_totals["claude"]
                usd_val = float(q.get("estUsd") or 0.0)
                inr_val = float(q.get("estInr") or (usd_val * usd_to_inr))
                tok_val = float(q.get("estTokensM") or 0.0)
                pct_used = float(q.get("usedPercent") or 0.0)
                pct_left = float(q.get("percentLeft") or 0.0)
                full_q_usd = float(q.get("fullUsd") or 0.0)
                if full_q_usd <= 0.0:
                    if pct_used > 0.5:
                        full_q_usd = usd_val / (pct_used / 100.0)
                    else:
                        est_acct_cap = float(usage.get("fullWeekUsd") or 0.0)
                        if est_acct_cap > 0:
                            full_q_usd = est_acct_cap / 2.0
                rem_q_usd = float(q.get("remUsd") if q.get("remUsd") is not None else max(0.0, full_q_usd - usd_val))
                rem_q_inr = float(q.get("remInr") if q.get("remInr") is not None else rem_q_usd * usd_to_inr)
                rem_q_tok = float(q.get("remTokensM") or 0.0)
                full_q_tok = float(q.get("fullTokensM") or (tok_val + rem_q_tok))

                target_pool["usedUsd"] += usd_val
                target_pool["usedInr"] += inr_val
                target_pool["remUsd"] += rem_q_usd
                target_pool["remInr"] += rem_q_inr
                target_pool["tokensM"] += tok_val
                target_pool["remTokensM"] += rem_q_tok
                target_pool["fullTokensM"] += full_q_tok
                target_pool["poolCount"] += 1
                if pct_left <= 0.0:
                    target_pool["exhaustedPools"] += 1
                target_pool["percentLeftSum"] += pct_left
                target_pool["fullWeekUsd"] += full_q_usd

                if is_gem:
                    gem_q = q
                    gem_used_usd += usd_val
                    gem_rem_usd += rem_q_usd
                    gem_tok += tok_val
                    gem_rem_tok += rem_q_tok
                else:
                    claude_q = q
                    claude_used_usd += usd_val
                    claude_rem_usd += rem_q_usd
                    claude_tok += tok_val
                    claude_rem_tok += rem_q_tok

                if not next_reset_in and q.get("resetIn"):
                    next_reset_in = q.get("resetIn")
                    next_reset_at = q.get("resetAt")
            else:
                five_h_q = q

        week_tok = float(usage.get("estTokensM") or 0.0)
        week_usd = float(usage.get("estUsd") or 0.0)
        week_inr = float(usage.get("estInr") or 0.0)
        full_week_usd = float(usage.get("fullWeekUsd") or 0.0)
        full_week_inr = round(full_week_usd * usd_to_inr, 2)
        rem_usd = round(max(0.0, full_week_usd - week_usd), 2)
        rem_inr = round(max(0.0, full_week_inr - week_inr), 2)

        all_tok = max(week_tok, float(hist.get("tot_tok") or 0.0))
        all_usd = max(week_usd, float(hist.get("tot_usd") or 0.0))
        all_inr = max(week_inr, float(hist.get("tot_inr") or 0.0))
        cycles_cnt = max(1 if week_usd > 0 or week_tok > 0 else 0, int(hist.get("cycles_count") or 0))

        is_exhausted = bool(
            usage.get("weeklyPools", 0) > 0
            and usage.get("weeklyPoolsExhausted", 0) == usage.get("weeklyPools", 0)
        )

        account_analytics.append(
            {
                "workspace": ws,
                "email": acct.get("email") or ws,
                "tier": tier,
                "isPaid": bool(acct.get("isPaid")),
                "hasError": "error" in acct,
                "error": acct.get("error"),
                "isExhausted": is_exhausted,
                "thisWeekTokensMLow": float(usage.get("estTokensMLow") or 0.0),
                "thisWeekTokensM": round(week_tok, 2),
                "thisWeekTokensMHigh": float(usage.get("estTokensMHigh") or 0.0),
                "thisWeekUsdLow": float(usage.get("estUsdLow") or 0.0),
                "thisWeekUsd": round(week_usd, 2),
                "thisWeekUsdHigh": float(usage.get("estUsdHigh") or 0.0),
                "thisWeekInr": round(week_inr, 2),
                "totalTokensMTillNow": round(all_tok, 2),
                "totalUsdTillNow": round(all_usd, 2),
                "totalInrTillNow": round(all_inr, 2),
                "cyclesCount": cycles_cnt,
                "firstSeenAt": hist.get("first_seen_at"),
                "lastSeenAt": hist.get("last_seen_at"),
                "fullWeekUsd": round(full_week_usd, 2),
                "fullWeekInr": full_week_inr,
                "fullWeekTokensM": round(float(usage.get("fullWeekTokensM") or 0.0), 2),
                "remainingUsd": rem_usd,
                "remainingInr": rem_inr,
                "remainingTokensMLow": round(float(usage.get("remTokensMLow") or 0.0), 2),
                "remainingTokensM": round(float(usage.get("remTokensM") or 0.0), 2),
                "remainingTokensMHigh": round(float(usage.get("remTokensMHigh") or 0.0), 2),
                "geminiLeftPct": float(gem_q.get("percentLeft")) if gem_q else None,
                "geminiUsedUsd": round(gem_used_usd, 2),
                "geminiRemUsd": round(gem_rem_usd, 2),
                "geminiTokensM": round(gem_tok, 2),
                "geminiRemTokensM": round(gem_rem_tok, 2),
                "geminiResetIn": gem_q.get("resetIn") if gem_q else None,
                "claudeLeftPct": float(claude_q.get("percentLeft")) if claude_q else None,
                "claudeUsedUsd": round(claude_used_usd, 2),
                "claudeRemUsd": round(claude_rem_usd, 2),
                "claudeTokensM": round(claude_tok, 2),
                "claudeRemTokensM": round(claude_rem_tok, 2),
                "claudeResetIn": claude_q.get("resetIn") if claude_q else None,
                "fiveHourLeftPct": float(five_h_q.get("percentLeft")) if five_h_q else None,
                "fiveHourResetIn": five_h_q.get("resetIn") if five_h_q else None,
                "nextResetIn": next_reset_in,
                "nextResetAt": next_reset_at,
            }
        )

    # Include any historically tracked accounts even if later removed from workspace
    for ws, hist in by_ws_history.items():
        if ws in seen_workspaces:
            continue
        account_analytics.append(
            {
                "workspace": ws,
                "email": hist.get("email") or ws,
                "tier": hist.get("tier") or "Free",
                "isPaid": "pro" in (hist.get("tier") or "").lower(),
                "hasError": False,
                "error": None,
                "isExhausted": False,
                "archived": True,
                "thisWeekTokensMLow": 0.0,
                "thisWeekTokensM": 0.0,
                "thisWeekTokensMHigh": 0.0,
                "thisWeekUsdLow": 0.0,
                "thisWeekUsd": 0.0,
                "thisWeekUsdHigh": 0.0,
                "thisWeekInr": 0.0,
                "totalTokensMTillNow": round(float(hist.get("tot_tok") or 0.0), 2),
                "totalUsdTillNow": round(float(hist.get("tot_usd") or 0.0), 2),
                "totalInrTillNow": round(float(hist.get("tot_inr") or 0.0), 2),
                "cyclesCount": int(hist.get("cycles_count") or 0),
                "firstSeenAt": hist.get("first_seen_at"),
                "lastSeenAt": hist.get("last_seen_at"),
                "fullWeekUsd": 0.0,
                "fullWeekInr": 0.0,
                "fullWeekTokensM": 0.0,
                "remainingUsd": 0.0,
                "remainingInr": 0.0,
                "remainingTokensMLow": 0.0,
                "remainingTokensM": 0.0,
                "remainingTokensMHigh": 0.0,
                "geminiLeftPct": None,
                "geminiUsedUsd": 0.0,
                "geminiRemUsd": 0.0,
                "geminiTokensM": 0.0,
                "geminiRemTokensM": 0.0,
                "geminiResetIn": None,
                "claudeLeftPct": None,
                "claudeUsedUsd": 0.0,
                "claudeRemUsd": 0.0,
                "claudeTokensM": 0.0,
                "claudeRemTokensM": 0.0,
                "claudeResetIn": None,
                "fiveHourLeftPct": None,
                "fiveHourResetIn": None,
                "nextResetIn": None,
                "nextResetAt": None,
            }
        )

    # Compute fleet all-time totals from cycle ledger (minimum bounded by current week live)
    tot_all_tok = round(max(float(summary.get("estTokensM") or 0.0), sum(a["totalTokensMTillNow"] for a in account_analytics)), 2)
    tot_all_usd = round(max(float(summary.get("estUsd") or 0.0), sum(a["totalUsdTillNow"] for a in account_analytics)), 2)
    tot_all_inr = round(max(float(summary.get("estInr") or 0.0), sum(a["totalInrTillNow"] for a in account_analytics)), 2)
    total_cycles = int(
        (query_one("SELECT COUNT(DISTINCT workspace || '::' || cycle_key) AS c FROM agy_pool_cycles") or {}).get("c") or 0
    )
    earliest_seen = (query_one("SELECT MIN(first_seen_at) AS f FROM agy_pool_cycles") or {}).get("f")

    pools_list = []
    for p in pool_totals.values():
        cnt = p["poolCount"] or 1
        avg_left = round(p["percentLeftSum"] / cnt, 1) if p["poolCount"] else 0.0
        pools_list.append(
            {
                "key": p["key"],
                "label": p["label"],
                "usedUsd": round(p["usedUsd"], 2),
                "usedInr": round(p["usedInr"], 2),
                "remUsd": round(p["remUsd"], 2),
                "remInr": round(p["remInr"], 2),
                "tokensM": round(p["tokensM"], 2),
                "remTokensM": round(p["remTokensM"], 2),
                "fullTokensM": round(p["fullTokensM"], 2),
                "fullWeekUsd": round(p["fullWeekUsd"], 2),
                "fullWeekInr": round(p["fullWeekUsd"] * usd_to_inr, 2),
                "avgPercentLeft": avg_left,
                "avgPercentUsed": round(max(0.0, 100.0 - avg_left), 1) if p["poolCount"] else 0.0,
                "poolCount": p["poolCount"],
                "activePools": max(0, p["poolCount"] - p["exhaustedPools"]),
                "exhaustedPools": p["exhaustedPools"],
            }
        )

    # Daily history padded over last N days so charts always show clean x-axis
    snapshot_rows = query_all(
        """
        SELECT snapshot_date, total_accounts, active_accounts, exhausted_accounts,
               usd_to_inr, week_tokens_m, week_usd, week_inr,
               all_time_tokens_m, all_time_usd, all_time_inr, avg_percent_left
        FROM agy_daily_snapshots
        ORDER BY snapshot_date DESC
        LIMIT ?
        """,
        (max(7, min(90, days)),),
    )
    snap_by_date = {r["snapshot_date"]: r for r in snapshot_rows}
    today_local = datetime.now().date()
    daily_history = []
    for offset in range(max(7, min(90, days)) - 1, -1, -1):
        d = today_local - timedelta(days=offset)
        ds = d.isoformat()
        snap = snap_by_date.get(ds)
        daily_history.append(
            {
                "date": ds,
                "label": d.strftime("%b %d"),
                "shortLabel": d.strftime("%d"),
                "hasSnapshot": snap is not None,
                "weekTokensM": round(float(snap["week_tokens_m"]), 2) if snap else 0.0,
                "weekUsd": round(float(snap["week_usd"]), 2) if snap else 0.0,
                "weekInr": round(float(snap["week_inr"]), 2) if snap else 0.0,
                "allTimeTokensM": round(float(snap["all_time_tokens_m"]), 2) if snap else 0.0,
                "allTimeUsd": round(float(snap["all_time_usd"]), 2) if snap else 0.0,
                "allTimeInr": round(float(snap["all_time_inr"]), 2) if snap else 0.0,
                "activeAccounts": int(snap["active_accounts"]) if snap else 0,
                "exhaustedAccounts": int(snap["exhausted_accounts"]) if snap else 0,
                "avgPercentLeft": float(snap["avg_percent_left"]) if snap else 0.0,
            }
        )

    return {
        "summary": summary,
        "allTime": {
            "totalTokensMTillNow": tot_all_tok,
            "totalUsdTillNow": tot_all_usd,
            "totalInrTillNow": tot_all_inr,
            "cyclesCount": total_cycles,
            "trackingSince": earliest_seen,
        },
        "poolBreakdown": pools_list,
        "tierCounts": tier_counts,
        "accounts": account_analytics,
        "dailyHistory": daily_history,
        "fetchedAt": quota_payload.get("fetchedAt"),
    }


@router.get("/quota")
async def get_agy_quota(user: Dict[str, Any] = Depends(require_auth)):
    try:
        return await asyncio.to_thread(_fetch_quota_sync)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch AGY quota: {e}",
        )


@router.get("/analytics")
async def get_agy_analytics(
    days: int = Query(30, ge=7, le=90),
    user: Dict[str, Any] = Depends(require_auth),
):
    try:
        return await asyncio.to_thread(_build_agy_analytics_sync, days)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to build AGY analytics: {e}",
        )


def _cleanup_old_sessions():
    now = time.time()
    stale = [
        sid
        for sid, s in _oauth_sessions.items()
        if now - s.get("createdAt", now) > 600
    ]
    for sid in stale:
        s = _oauth_sessions.pop(sid, None)
        srv = s.get("server") if s else None
        if srv:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass


def _start_oauth_session_sync(open_browser: bool = True) -> Dict[str, Any]:
    mod = _load_check_module()
    client_id, _ = mod.get_primary_oauth_pair()

    session_id = uuid.uuid4().hex[:12]
    done_event = threading.Event()
    auth_result: Dict[str, str] = {}

    class OAuthCallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            if "code" in params:
                auth_result["code"] = params["code"][0]
                body = (
                    "<html><body style='font-family:system-ui,sans-serif;text-align:center;margin-top:60px;"
                    "background:#0f111a;color:#f3f4f6'>"
                    "<h2>Antigravity Account Connected</h2>"
                    "<p>You can close this tab and return to Manifest.</p>"
                    "</body></html>"
                )
                self.send_response(200)
            else:
                auth_result["error"] = params.get("error", ["unknown_error"])[0]
                body = (
                    "<html><body style='font-family:system-ui,sans-serif;text-align:center;margin-top:60px;"
                    "background:#0f111a;color:#f3f4f6'>"
                    f"<h2>Login Failed: {auth_result['error']}</h2>"
                    "<p>Return to Manifest and try again.</p>"
                    "</body></html>"
                )
                self.send_response(400)

            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))
            done_event.set()

        def log_message(self, format: str, *args) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), OAuthCallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://localhost:{port}"

    query = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(mod.SCOPES),
        "access_type": "offline",
        "prompt": "select_account consent",
    })
    login_url = f"{mod.AUTH_URL}?{query}"

    session_state: Dict[str, Any] = {
        "sessionId": session_id,
        "status": "pending",
        "loginUrl": login_url,
        "redirectUri": redirect_uri,
        "error": None,
        "createdAt": time.time(),
        "server": server,
        "doneEvent": done_event,
        "cancelled": False,
    }

    with _oauth_lock:
        _cleanup_old_sessions()
        _oauth_sessions[session_id] = session_state

    def _run_waiter():
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            completed = done_event.wait(timeout=120)
        finally:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
            session_state["server"] = None

        if session_state.get("cancelled"):
            return

        if completed and "code" in auth_result:
            try:
                ok = mod.exchange_code_and_save_workspace(
                    auth_result["code"], redirect_uri, preferred_client_id=client_id
                )
                if ok:
                    session_state["status"] = "completed"
                else:
                    session_state["status"] = "error"
                    session_state["error"] = "Token exchange failed. Try pasting the redirect URL or re-adding."
            except Exception as exc:
                session_state["status"] = "error"
                session_state["error"] = str(exc)
        elif "error" in auth_result:
            session_state["status"] = "error"
            session_state["error"] = f"OAuth error: {auth_result['error']}"
        elif session_state["status"] == "pending":
            session_state["status"] = "expired"
            session_state["error"] = "Timed out waiting for Google sign-in. You can paste the redirect URL below or try again."

    threading.Thread(target=_run_waiter, daemon=True).start()

    browser_opened = False
    if open_browser:
        try:
            browser_opened = bool(webbrowser.open(login_url))
        except Exception:
            browser_opened = False

    return {
        "sessionId": session_id,
        "status": "pending",
        "loginUrl": login_url,
        "redirectUri": redirect_uri,
        "browserOpened": browser_opened,
    }


class AddAccountRequest(BaseModel):
    open_browser: bool = True


@router.post("/accounts/add")
async def start_add_agy_account(
    req: Optional[AddAccountRequest] = None,
    user: Dict[str, Any] = Depends(require_auth),
):
    open_browser = req.open_browser if req is not None else True
    try:
        return await asyncio.to_thread(_start_oauth_session_sync, open_browser)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to start account sign-in: {e}",
        )


@router.get("/accounts/add/{session_id}")
def get_add_agy_account_status(session_id: str, user: Dict[str, Any] = Depends(require_auth)):
    with _oauth_lock:
        s = _oauth_sessions.get(session_id)
        if not s:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="OAuth session not found")
        return {
            "sessionId": s["sessionId"],
            "status": s["status"],
            "error": s.get("error"),
            "loginUrl": s.get("loginUrl"),
        }


@router.post("/accounts/add/{session_id}/cancel")
def cancel_add_agy_account(session_id: str, user: Dict[str, Any] = Depends(require_auth)):
    with _oauth_lock:
        s = _oauth_sessions.get(session_id)
        if not s:
            return {"ok": True}
        s["cancelled"] = True
        s["status"] = "cancelled"
        s["doneEvent"].set()
        srv = s.get("server")
        if srv:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
            s["server"] = None
    return {"ok": True}


class PasteUrlRequest(BaseModel):
    url: str
    session_id: Optional[str] = None


def _paste_url_sync(url: str) -> bool:
    mod = _load_check_module()
    auth_code, redirect_uri = mod.parse_redirect_url(url)
    return bool(mod.exchange_code_and_save_workspace(auth_code, redirect_uri))


@router.post("/accounts/paste-url")
async def paste_agy_redirect_url(
    req: PasteUrlRequest,
    user: Dict[str, Any] = Depends(require_auth),
):
    if not req.url or not req.url.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Redirect URL is required")

    if req.session_id:
        cancel_add_agy_account(req.session_id, user=user)

    try:
        ok = await asyncio.to_thread(_paste_url_sync, req.url)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to exchange redirect URL: {e}",
        )

    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token exchange failed. Ensure the URL has a fresh authorization code and try again.",
        )
    return {"ok": True}


@router.delete("/accounts/{workspace}")
def remove_agy_account(workspace: str, user: Dict[str, Any] = Depends(require_auth)):
    mod = _load_check_module()
    clean = (workspace or "").strip()
    if not clean or clean in (".", "..") or "/" in clean or "\\" in clean or clean.startswith("."):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid workspace name")

    root = mod.PROFILES_ROOT.resolve()
    target = (root / clean).resolve()
    if target.parent != root or not target.exists() or not target.is_dir():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account workspace not found")

    shutil.rmtree(target, ignore_errors=False)
    return {"ok": True, "workspace": clean}


class ActiveAccountRequest(BaseModel):
    workspace: Optional[str] = None
    bucket_id: Optional[str] = None


@router.post("/active")
def set_active_agy_account(
    req: ActiveAccountRequest,
    user: Dict[str, Any] = Depends(require_auth),
):
    raw_row = query_one("SELECT value FROM app_config WHERE key = 'agy_active_tracker'")
    state: Dict[str, Any] = {}
    if raw_row and raw_row.get("value"):
        try:
            state = json.loads(raw_row["value"]) or {}
        except Exception:
            state = {}

    if not req.workspace:
        state["active"] = None
        with transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_config (key, value) VALUES ('agy_active_tracker', ?)",
                (json.dumps(state),),
            )
        return {"ok": True, "activeAccount": None}

    ws = req.workspace.strip()
    last_quotas = state.get("lastQuotas") or {}
    cached_acct = last_quotas.get(ws)
    now_iso = datetime.now(timezone.utc).isoformat()

    if cached_acct:
        pref_q = None
        if req.bucket_id:
            for q in cached_acct.get("quotas") or []:
                if q.get("bucketId") == req.bucket_id:
                    pref_q = q
                    break
        if pref_q is None:
            pref_q = _pick_display_quota(cached_acct)
        active_rec = _build_active_record(cached_acct, pref_q, "manual", now_iso)
    else:
        last_pools = state.get("lastPools") or {}
        ws_pools = last_pools.get(ws) or {}
        bucket_id = req.bucket_id
        pct_left = None
        if bucket_id and bucket_id in ws_pools:
            pct_left = float(ws_pools[bucket_id])
        elif ws_pools:
            weekly_candidates = [(bid, float(pct)) for bid, pct in ws_pools.items() if "weekly" in bid.lower()]
            pool_list = weekly_candidates or [(bid, float(pct)) for bid, pct in ws_pools.items()]
            non_zero = [(b, p) for b, p in pool_list if p > 0.0]
            chosen = non_zero[0] if non_zero else pool_list[0]
            bucket_id, pct_left = chosen

        p_val = round(pct_left, 1) if pct_left is not None else 0.0
        active_rec = {
            "workspace": ws,
            "email": ws,
            "tier": "",
            "bucketId": bucket_id,
            "poolGroup": None,
            "window": None,
            "percentLeft": p_val,
            "sevenDayLeft": p_val,
            "sevenDayUsed": round(100.0 - p_val, 1),
            "hasFiveHour": False,
            "fiveHourLeft": None,
            "fiveHourUsed": None,
            "mode": "manual",
            "detectedAt": now_iso,
        }
    state["active"] = active_rec
    with transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_config (key, value) VALUES ('agy_active_tracker', ?)",
            (json.dumps(state),),
        )
    return {"ok": True, "activeAccount": active_rec}
