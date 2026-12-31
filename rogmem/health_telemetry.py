"""Hub-side runtime health telemetry (Phase 1): 5 metric groups + host incident log.

Design constraints:
- Strictly zero high-frequency synchronous SQLite writes on hot /mcp or /admin/* paths.
- Request latency and recall proxy stats live in bounded in-memory deques guarded by tiny locks.
- Read-only aggregation queries over rogmem.sqlite and cost.sqlite finish in <1s and never return
  unrelated private conversation/document text.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import math
import sqlite3
import statistics
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any

from rogmem.host_incidents import VALID_CATEGORIES, sanitize_detail, sanitize_url

DISTILL_WORKERS = ("草稿", "并页", "速写", "专名核对", "身份合并")
WINDOW_HOURS: dict[str, int] = {"24h": 24, "7d": 168}
LOG_WINDOW_HOURS: dict[str, int | None] = {"24h": 24, "7d": 168, "30d": 720, "all": None}
_MAX_INCIDENT_BATCH = 200
_MAX_INCIDENT_ROWS = 50_000
_RING_MAX = 2000
_REFORMULATION_WINDOW_S = 60.0
_SHRINKAGE_MIN_PREV_CHARS = 200
_SHRINKAGE_DROP_THRESHOLD = 0.30
_ABSENT_ACTIVE_S = 24 * 3600
_ABSENT_SILENT_S = 24 * 3600

# In-memory bounded ring buffers (zero SQLite writes on hot paths).
_LATENCY_LOCK = threading.Lock()
_LATENCY_SAMPLES: deque[tuple[float, str, float]] = deque(maxlen=_RING_MAX)

_RECALL_LOCK = threading.Lock()
# (wall_ts, session_key, query_hash, crystal_hits, raw_hits)
_RECALL_SAMPLES: deque[tuple[float, str, str, int, int]] = deque(maxlen=_RING_MAX)
CURRENT_SEARCH_CALLER: contextvars.ContextVar[str] = contextvars.ContextVar(
    "rogmem_health_search_caller", default=""
)


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_timestamp(text: str | None) -> float | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _cutoff_iso(hours: int, *, now: float | None = None) -> str:
    now_ts = time.time() if now is None else float(now)
    dt = datetime.fromtimestamp(now_ts - hours * 3600, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def reset_runtime_buffers() -> None:
    """Clear in-memory telemetry rings (used by unit tests)."""
    with _LATENCY_LOCK:
        _LATENCY_SAMPLES.clear()
    with _RECALL_LOCK:
        _RECALL_SAMPLES.clear()


def classify_route_group(path: str) -> str | None:
    """Map an HTTP path to a tracked latency group, or None to skip."""
    p = str(path or "")
    if p == "/mcp":
        return "mcp"
    if p == "/admin/crystals" or p.startswith("/admin/crystals/"):
        return "admin_crystals"
    if p.startswith("/admin/settings"):
        return "admin_settings"
    if p.startswith("/admin/sources") or p.startswith("/admin/api/sources"):
        return "admin_sources"
    if p == "/admin" or p.startswith("/admin/"):
        return "admin_other"
    return None


def record_request_latency(route_group: str, duration_ms: float, *, now: float | None = None) -> None:
    """Record one request latency sample in memory (never touches SQLite)."""
    group = str(route_group or "").strip()
    if not group:
        return
    ts = time.time() if now is None else float(now)
    ms = max(0.0, float(duration_ms))
    with _LATENCY_LOCK:
        _LATENCY_SAMPLES.append((ts, group, ms))


def record_search_outcome(
    query: str,
    *,
    session_key: str = "",
    crystal_hits: int = 0,
    raw_hits: int = 0,
    now: float | None = None,
) -> None:
    """Record one search outcome in memory (stores query hash only, never raw query text)."""
    ts = time.time() if now is None else float(now)
    q_norm = " ".join(str(query or "").strip().lower().split())
    q_hash = hashlib.sha256(q_norm.encode("utf-8")).hexdigest()[:16] if q_norm else ""
    s_key = str(session_key or CURRENT_SEARCH_CALLER.get() or "anon").strip()[:64] or "anon"
    c_hits = max(0, int(crystal_hits or 0))
    r_hits = max(0, int(raw_hits or 0))
    with _RECALL_LOCK:
        _RECALL_SAMPLES.append((ts, s_key, q_hash, c_hits, r_hits))


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    idx = (len(sorted_vals) - 1) * p
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return round(sorted_vals[lo], 2)
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)
    return round(val, 2)


def _summarize_latencies(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50_ms": 0.0, "p95_ms": 0.0, "over_3s": 0, "over_8s": 0}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "p50_ms": _percentile(ordered, 0.50),
        "p95_ms": _percentile(ordered, 0.95),
        "over_3s": sum(1 for v in ordered if v >= 3000.0),
        "over_8s": sum(1 for v in ordered if v >= 8000.0),
    }


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def ensure_host_incidents_table(con: sqlite3.Connection) -> None:
    """Idempotent table creation for tests or older DB connections."""
    con.execute(
        """CREATE TABLE IF NOT EXISTS host_incidents (
             event_id TEXT PRIMARY KEY,
             occurred_at TEXT NOT NULL,
             received_at TEXT NOT NULL,
             device_id TEXT NOT NULL DEFAULT '',
             host_name TEXT NOT NULL DEFAULT '',
             plugin_version TEXT NOT NULL DEFAULT '',
             target_url TEXT NOT NULL DEFAULT '',
             error_category TEXT NOT NULL DEFAULT '',
             error_code TEXT NOT NULL DEFAULT '',
             stale_age_seconds INTEGER,
             detail TEXT NOT NULL DEFAULT '',
             reporter_agent_id TEXT NOT NULL DEFAULT ''
           )"""
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS host_incidents_occurred ON host_incidents(occurred_at DESC, event_id)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS host_incidents_device_host ON host_incidents(device_id, host_name, occurred_at DESC)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS host_incidents_category ON host_incidents(error_category, occurred_at DESC)"
    )


def ingest_host_incidents(
    con: sqlite3.Connection,
    events: list[dict[str, Any]],
    *,
    reporter_agent_id: str = "",
    default_device_id: str = "",
) -> dict[str, Any]:
    """Idempotently store a batch of host black-box incidents (deduped by event_id)."""
    ensure_host_incidents_table(con)
    now = utcnow()
    accepted_ids: list[str] = []
    inserted = 0
    duplicates = 0
    for raw in (events or [])[:_MAX_INCIDENT_BATCH]:
        if not isinstance(raw, dict):
            continue
        eid = str(raw.get("event_id") or "").strip()[:64]
        if not eid:
            continue
        occ = str(raw.get("occurred_at") or "").strip()[:40] or now
        dev = str(raw.get("device_id") or default_device_id or "").strip()[:128]
        host = str(raw.get("host_name") or "").strip()[:64]
        pver = str(raw.get("plugin_version") or "").strip()[:64]
        turl = sanitize_url(str(raw.get("target_url") or ""))
        cat = str(raw.get("error_category") or "unknown").strip().lower()
        if cat not in VALID_CATEGORIES:
            cat = "unknown"
        ecode = str(raw.get("error_code") or "").strip()[:64]
        stale_raw = raw.get("stale_age_seconds")
        stale_val: int | None
        if stale_raw is None or stale_raw == "":
            stale_val = None
        else:
            try:
                stale_val = max(0, int(stale_raw))
            except (TypeError, ValueError):
                stale_val = None
        detail = sanitize_detail(str(raw.get("detail") or ""))
        cur = con.execute(
            """INSERT OR IGNORE INTO host_incidents(
                 event_id, occurred_at, received_at, device_id, host_name,
                 plugin_version, target_url, error_category, error_code,
                 stale_age_seconds, detail, reporter_agent_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                eid,
                occ,
                now,
                dev,
                host,
                pver,
                turl,
                cat,
                ecode,
                stale_val,
                detail,
                str(reporter_agent_id or "")[:64],
            ),
        )
        accepted_ids.append(eid)
        if (cur.rowcount or 0) > 0:
            inserted += 1
        else:
            duplicates += 1
    if inserted > 0:
        # Opportunistic retention cap so host_incidents can never grow unbounded.
        total_row = con.execute("SELECT COUNT(*) FROM host_incidents").fetchone()
        total = int(total_row[0]) if total_row else 0
        if total > _MAX_INCIDENT_ROWS:
            overflow = total - _MAX_INCIDENT_ROWS
            con.execute(
                """DELETE FROM host_incidents
                   WHERE event_id IN (
                     SELECT event_id FROM host_incidents
                     ORDER BY occurred_at ASC, event_id ASC
                     LIMIT ?
                   )""",
                (overflow,),
            )
    con.commit()
    return {
        "ok": True,
        "accepted_ids": accepted_ids,
        "inserted": inserted,
        "duplicates": duplicates,
    }


def query_host_incidents(
    con: sqlite3.Connection,
    *,
    device_id: str = "",
    host_name: str = "",
    error_category: str = "",
    window: str = "7d",
    page: int = 1,
    page_size: int = 20,
    now: float | None = None,
) -> dict[str, Any]:
    """Read-only paginated query of uploaded host exception logs."""
    win = window if window in LOG_WINDOW_HOURS else "7d"
    pg = max(1, int(page or 1))
    ps = max(1, min(100, int(page_size or 20)))
    if not _table_exists(con, "host_incidents"):
        return {
            "ok": True,
            "window": win,
            "page": pg,
            "page_size": ps,
            "total": 0,
            "has_more": False,
            "items": [],
        }
    clauses: list[str] = []
    params: list[Any] = []
    hours = LOG_WINDOW_HOURS[win]
    if hours is not None:
        clauses.append("occurred_at >= ?")
        params.append(_cutoff_iso(hours, now=now))
    if str(device_id or "").strip():
        clauses.append("device_id = ?")
        params.append(str(device_id).strip())
    if str(host_name or "").strip():
        clauses.append("host_name = ?")
        params.append(str(host_name).strip())
    if str(error_category or "").strip():
        clauses.append("error_category = ?")
        params.append(str(error_category).strip().lower())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    total_row = con.execute(f"SELECT COUNT(*) FROM host_incidents {where}", params).fetchone()
    total = int(total_row[0]) if total_row else 0
    offset = (pg - 1) * ps
    rows = con.execute(
        f"""SELECT event_id, occurred_at, received_at, device_id, host_name,
                   plugin_version, target_url, error_category, error_code,
                   stale_age_seconds, detail
            FROM host_incidents {where}
            ORDER BY occurred_at DESC, event_id DESC
            LIMIT ? OFFSET ?""",
        [*params, ps, offset],
    ).fetchall()
    items = [
        {
            "event_id": row["event_id"],
            "occurred_at": row["occurred_at"],
            "received_at": row["received_at"],
            "device_id": row["device_id"],
            "host_name": row["host_name"],
            "plugin_version": row["plugin_version"],
            "target_url": row["target_url"],
            "error_category": row["error_category"],
            "error_code": row["error_code"],
            "stale_age_seconds": row["stale_age_seconds"],
            "detail": row["detail"],
        }
        for row in rows
    ]
    return {
        "ok": True,
        "window": win,
        "page": pg,
        "page_size": ps,
        "total": total,
        "has_more": (offset + len(items)) < total,
        "items": items,
    }


def _open_cost_ro(cost_con: sqlite3.Connection | None) -> tuple[sqlite3.Connection | None, bool]:
    if cost_con is not None:
        return cost_con, False
    try:
        from rogmem import cost

        path = cost._store_path()
        if path is None or not path.is_file():
            return None, False
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        c.row_factory = sqlite3.Row
        return c, True
    except Exception:
        return None, False


def _group_token_efficiency(
    con: sqlite3.Connection,
    cost_con: sqlite3.Connection | None,
    *,
    cutoff: str,
    now_ts: float,
) -> dict[str, Any]:
    ingested_row = con.execute(
        """SELECT COALESCE(SUM(CASE WHEN body_chars > 0 THEN body_chars ELSE length(body) END), 0) AS chars,
                  COUNT(*) AS cnt
           FROM sources
           WHERE redacted = 0 AND ingested_at >= ?""",
        (cutoff,),
    ).fetchone()
    ingested_chars = int(ingested_row["chars"] if ingested_row else 0)
    ingested_sources = int(ingested_row["cnt"] if ingested_row else 0)

    queue_retry_dist = {"0": 0, "1": 0, "2": 0, "3+": 0}
    if _table_exists(con, "queue"):
        for row in con.execute(
            """SELECT attempts, COUNT(*) AS cnt
               FROM queue
               WHERE COALESCE(enqueued_at, finished_at, '') >= ?
               GROUP BY attempts""",
            (cutoff,),
        ).fetchall():
            att = int(row["attempts"] or 0)
            cnt = int(row["cnt"] or 0)
            if att <= 0:
                queue_retry_dist["0"] += cnt
            elif att == 1:
                queue_retry_dist["1"] += cnt
            elif att == 2:
                queue_retry_dist["2"] += cnt
            else:
                queue_retry_dist["3+"] += cnt

    distill_tokens = 0
    call_retry_dist = {"1": 0, "2": 0, "3+": 0}
    retried_sources = 0
    max_calls_per_source = 0
    last_24h_tokens = 0
    median_7d_daily_tokens: float | None = None
    daily_ratio: float | None = None

    ccon, should_close = _open_cost_ro(cost_con)
    try:
        if ccon is not None and _table_exists(ccon, "model_calls"):
            placeholders = ",".join("?" for _ in DISTILL_WORKERS)
            row = ccon.execute(
                f"""SELECT COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0) AS toks
                    FROM model_calls
                    WHERE at >= ? AND worker IN ({placeholders})""",
                (cutoff, *DISTILL_WORKERS),
            ).fetchone()
            distill_tokens = int(row["toks"] if row else 0)

            for r in ccon.execute(
                """SELECT source_id, COUNT(*) AS cnt
                   FROM model_calls
                   WHERE at >= ? AND source_id != '' AND worker IN ('草稿', '并页')
                   GROUP BY source_id""",
                (cutoff,),
            ).fetchall():
                cnt = int(r["cnt"] or 0)
                if cnt > max_calls_per_source:
                    max_calls_per_source = cnt
                if cnt <= 1:
                    call_retry_dist["1"] += 1
                elif cnt == 2:
                    call_retry_dist["2"] += 1
                    retried_sources += 1
                else:
                    call_retry_dist["3+"] += 1
                    retried_sources += 1

            # Daily token ratio: last 24h vs median of 7 daily buckets in [now-8d, now-1d) (or [now-7d, now))
            cutoff_24h = _cutoff_iso(24, now=now_ts)
            cutoff_7d = _cutoff_iso(168, now=now_ts)
            r24 = ccon.execute(
                """SELECT COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0) AS toks
                   FROM model_calls
                   WHERE at >= ?""",
                (cutoff_24h,),
            ).fetchone()
            last_24h_tokens = int(r24["toks"] if r24 else 0)

            day_totals: dict[str, int] = {}
            for r in ccon.execute(
                """SELECT substr(at, 1, 10) AS day,
                          COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0) AS toks
                   FROM model_calls
                   WHERE at >= ?
                   GROUP BY day""",
                (cutoff_7d,),
            ).fetchall():
                day_totals[str(r["day"])] = int(r["toks"] or 0)
            if day_totals:
                vals = [v for v in day_totals.values() if v > 0]
                if vals:
                    median_7d_daily_tokens = float(statistics.median(vals))
                    if median_7d_daily_tokens > 0:
                        daily_ratio = round(last_24h_tokens / median_7d_daily_tokens, 3)
    finally:
        if should_close and ccon is not None:
            ccon.close()

    tokens_per_char = (
        round(distill_tokens / ingested_chars, 4) if ingested_chars > 0 else None
    )
    return {
        "distill_tokens": distill_tokens,
        "ingested_chars": ingested_chars,
        "ingested_sources": ingested_sources,
        "tokens_per_ingested_char": tokens_per_char,
        "distill_call_retry_distribution": call_retry_dist,
        "retried_sources": retried_sources,
        "max_calls_per_source": max_calls_per_source,
        "queue_attempt_distribution": queue_retry_dist,
        "last_24h_tokens": last_24h_tokens,
        "median_7d_daily_tokens": median_7d_daily_tokens,
        "daily_token_ratio_vs_7d_median": daily_ratio,
    }


def _group_latency_and_backlog(
    con: sqlite3.Connection,
    *,
    window_hours: int,
    now_ts: float,
) -> dict[str, Any]:
    cutoff_ts = now_ts - window_hours * 3600
    all_vals: list[float] = []
    by_group: dict[str, list[float]] = {}
    with _LATENCY_LOCK:
        snap = list(_LATENCY_SAMPLES)
    for ts, group, ms in snap:
        if ts >= cutoff_ts:
            all_vals.append(ms)
            by_group.setdefault(group, []).append(ms)

    pending_depth = 0
    oldest_age_s: int | None = None
    by_state: dict[str, int] = {}
    if _table_exists(con, "queue"):
        for r in con.execute("SELECT state, COUNT(*) AS cnt FROM queue GROUP BY state").fetchall():
            st = str(r["state"] or "")
            cnt = int(r["cnt"] or 0)
            by_state[st] = cnt
            if st in ("queued", "leased", "pending", "running", "retry"):
                pending_depth += cnt
        oldest_row = con.execute(
            """SELECT MIN(enqueued_at) AS oldest
               FROM queue
               WHERE state IN ('queued', 'leased', 'pending', 'running', 'retry')
                 AND IFNULL(enqueued_at, '') != ''"""
        ).fetchone()
        if oldest_row and oldest_row["oldest"]:
            oldest_ts = _parse_utc_timestamp(oldest_row["oldest"])
            if oldest_ts is not None:
                oldest_age_s = max(0, int(now_ts - oldest_ts))

    page_backlog_pending = 0
    if _table_exists(con, "page_backlog"):
        pb_row = con.execute(
            "SELECT COUNT(*) FROM page_backlog WHERE consumed_at IS NULL"
        ).fetchone()
        page_backlog_pending = int(pb_row[0] if pb_row else 0)

    return {
        "latency": {
            "overall": _summarize_latencies(all_vals),
            "by_route": {k: _summarize_latencies(v) for k, v in sorted(by_group.items())},
        },
        "queue_backlog": {
            "pending_depth": pending_depth,
            "oldest_pending_age_seconds": oldest_age_s,
            "by_state": by_state,
            "page_backlog_pending": page_backlog_pending,
        },
    }


def _revision_body_len(page_json: str | None, snapshot: str | None) -> int:
    if page_json:
        try:
            data = json.loads(page_json)
            if isinstance(data, dict) and isinstance(data.get("body"), str):
                return len(data["body"])
        except ValueError:
            pass
    return len(snapshot or "")


def _group_write_and_distill_integrity(
    con: sqlite3.Connection,
    *,
    cutoff: str,
) -> dict[str, Any]:
    # 1. Distill failures / dead-letter rate in window
    failed_count = 0
    finished_total = 0
    if _table_exists(con, "queue"):
        for r in con.execute(
            """SELECT state, COUNT(*) AS cnt
               FROM queue
               WHERE COALESCE(finished_at, enqueued_at, '') >= ?
                 AND state IN ('done', 'failed', 'dead')
               GROUP BY state""",
            (cutoff,),
        ).fetchall():
            st = str(r["state"] or "")
            cnt = int(r["cnt"] or 0)
            finished_total += cnt
            if st in ("failed", "dead"):
                failed_count += cnt
    from rogmem.progress import ST_DISTILL_FAIL, canonical_status

    # Older databases may still hold a legacy spelling until startup migrates it.
    source_fail_row = con.execute(
        """SELECT status, COUNT(*) AS cnt FROM sources
           WHERE redacted = 0 AND ingested_at >= ?
           GROUP BY status""",
        (cutoff,),
    ).fetchall()
    source_failed = sum(
        int(row["cnt"])
        for row in source_fail_row
        if canonical_status(str(row["status"] or "")) in (ST_DISTILL_FAIL, "死信")
    )
    effective_failed = max(failed_count, source_failed)
    failure_rate = round(effective_failed / finished_total, 4) if finished_total > 0 else (
        1.0 if source_failed > 0 and finished_total == 0 else 0.0
    )

    # 2. Merge page sharp-shrinkage (>30% body length drop between consecutive revisions)
    shrinkage_events: list[dict[str, Any]] = []
    if _table_exists(con, "revisions"):
        recent_crystals = [
            str(r["crystal_id"])
            for r in con.execute(
                """SELECT DISTINCT crystal_id
                   FROM revisions
                   WHERE created_at >= ?
                   ORDER BY id DESC
                   LIMIT 200""",
                (cutoff,),
            ).fetchall()
        ]
        if recent_crystals:
            name_map: dict[str, str] = {}
            if _table_exists(con, "crystallizations"):
                ph = ",".join("?" for _ in recent_crystals)
                for r in con.execute(
                    f"SELECT id, name FROM crystallizations WHERE id IN ({ph})",
                    recent_crystals,
                ).fetchall():
                    name_map[str(r["id"])] = str(r["name"] or "")
            for cid in recent_crystals:
                revs = con.execute(
                    """SELECT id, created_at, page_json, snapshot
                       FROM revisions
                       WHERE crystal_id = ?
                       ORDER BY id ASC""",
                    (cid,),
                ).fetchall()
                prev_len: int | None = None
                for rev in revs:
                    curr_len = _revision_body_len(rev["page_json"], rev["snapshot"])
                    if (
                        prev_len is not None
                        and prev_len >= _SHRINKAGE_MIN_PREV_CHARS
                        and str(rev["created_at"] or "") >= cutoff
                    ):
                        drop_ratio = (prev_len - curr_len) / prev_len
                        if drop_ratio > _SHRINKAGE_DROP_THRESHOLD:
                            shrinkage_events.append(
                                {
                                    "crystal_id": cid,
                                    "crystal_name": name_map.get(cid, ""),
                                    "revision_id": int(rev["id"]),
                                    "created_at": str(rev["created_at"] or ""),
                                    "prev_chars": prev_len,
                                    "curr_chars": curr_len,
                                    "drop_ratio": round(drop_ratio, 4),
                                }
                            )
                    prev_len = curr_len
        shrinkage_events.sort(key=lambda item: item["created_at"], reverse=True)

    # 3. sources.event_at missing rate in window
    ev_row = con.execute(
        """SELECT COUNT(*) AS total,
                  SUM(CASE
                        WHEN TRIM(IFNULL(event_at, '')) = ''
                          OR IFNULL(event_basis, '') = 'file'
                          OR (TRIM(IFNULL(event_basis, '')) = '' AND IFNULL(event_at, '') = IFNULL(ingested_at, ''))
                        THEN 1 ELSE 0
                      END) AS missing
           FROM sources
           WHERE redacted = 0 AND ingested_at >= ?""",
        (cutoff,),
    ).fetchone()
    total_sources = int(ev_row["total"] if ev_row else 0)
    missing_event_at = int(ev_row["missing"] or 0) if ev_row else 0
    missing_rate = round(missing_event_at / total_sources, 4) if total_sources > 0 else 0.0

    return {
        "distill_failures": {
            "failed_count": effective_failed,
            "finished_total": finished_total,
            "failure_rate": failure_rate,
        },
        "merge_shrinkage": {
            "threshold_drop_ratio": _SHRINKAGE_DROP_THRESHOLD,
            "count": len(shrinkage_events),
            "events": shrinkage_events[:20],
        },
        "event_at_missing": {
            "missing_count": missing_event_at,
            "total_sources": total_sources,
            "missing_rate": missing_rate,
        },
    }


def _group_host_connectivity(
    con: sqlite3.Connection,
    *,
    cutoff: str,
    now_ts: float,
) -> dict[str, Any]:
    registered: list[dict[str, Any]] = []
    by_device: dict[str, list[dict[str, Any]]] = {}
    if _table_exists(con, "agents"):
        cols = {r[1] for r in con.execute("PRAGMA table_info(agents)").fetchall()}
        last_expr = "COALESCE(NULLIF(last_used, ''), NULLIF(connected_at, ''), created_at)" if "last_used" in cols else "COALESCE(NULLIF(connected_at, ''), created_at)"
        for r in con.execute(
            f"""SELECT id, device_id, device_name, program, status,
                       {last_expr} AS last_seen_at,
                       COALESCE(call_count, 0) AS call_count
                FROM agents
                WHERE status = '启用'
                ORDER BY device_id, program"""
        ).fetchall():
            last_seen = str(r["last_seen_at"] or "")
            last_ts = _parse_utc_timestamp(last_seen)
            silent_s = max(0, int(now_ts - last_ts)) if last_ts is not None else None
            entry = {
                "agent_id": str(r["id"]),
                "device_id": str(r["device_id"] or ""),
                "device_name": str(r["device_name"] or ""),
                "program": str(r["program"] or ""),
                "last_seen_at": last_seen,
                "silent_seconds": silent_s,
                "call_count": int(r["call_count"] or 0),
            }
            registered.append(entry)
            if entry["device_id"]:
                by_device.setdefault(entry["device_id"], []).append(entry)

    # Same-machine absence detection: device has >=1 active host, another enabled host is silent >24h.
    suspected_absent: list[dict[str, Any]] = []
    for dev_id, members in sorted(by_device.items()):
        active = [
            m for m in members
            if m["silent_seconds"] is not None and m["silent_seconds"] <= _ABSENT_ACTIVE_S
        ]
        if not active:
            continue
        active_programs = sorted({m["program"] for m in active})
        for m in members:
            if m["silent_seconds"] is None or m["silent_seconds"] > _ABSENT_SILENT_S:
                suspected_absent.append(
                    {
                        "agent_id": m["agent_id"],
                        "device_id": dev_id,
                        "device_name": m["device_name"],
                        "program": m["program"],
                        "last_seen_at": m["last_seen_at"],
                        "silent_seconds": m["silent_seconds"],
                        "active_sibling_programs": active_programs,
                    }
                )

    total_incidents = 0
    stale_fallback_count = 0
    by_host: dict[str, int] = {}
    top_errors: list[dict[str, Any]] = []
    if _table_exists(con, "host_incidents"):
        tot = con.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN error_category = 'stale_fallback' OR stale_age_seconds IS NOT NULL THEN 1 ELSE 0 END) AS stale_cnt
               FROM host_incidents
               WHERE occurred_at >= ?""",
            (cutoff,),
        ).fetchone()
        total_incidents = int(tot["total"] or 0) if tot else 0
        stale_fallback_count = int(tot["stale_cnt"] or 0) if tot else 0
        for r in con.execute(
            """SELECT host_name, COUNT(*) AS cnt
               FROM host_incidents
               WHERE occurred_at >= ?
               GROUP BY host_name
               ORDER BY cnt DESC
               LIMIT 20""",
            (cutoff,),
        ).fetchall():
            by_host[str(r["host_name"] or "unknown")] = int(r["cnt"] or 0)
        for r in con.execute(
            """SELECT error_category, error_code, COUNT(*) AS cnt
               FROM host_incidents
               WHERE occurred_at >= ?
               GROUP BY error_category, error_code
               ORDER BY cnt DESC
               LIMIT 10""",
            (cutoff,),
        ).fetchall():
            top_errors.append(
                {
                    "error_category": str(r["error_category"] or ""),
                    "error_code": str(r["error_code"] or ""),
                    "count": int(r["cnt"] or 0),
                }
            )

    return {
        "registered_hosts": registered,
        "suspected_absent_hosts": suspected_absent,
        "incident_summary": {
            "total_incidents": total_incidents,
            "stale_fallback_count": stale_fallback_count,
            "by_host": by_host,
            "top_errors": top_errors,
        },
    }


def _group_recall_proxy(*, window_hours: int, now_ts: float) -> dict[str, Any]:
    cutoff_ts = now_ts - window_hours * 3600
    with _RECALL_LOCK:
        snap = list(_RECALL_SAMPLES)
    in_window = [row for row in snap if row[0] >= cutoff_ts]
    total = len(in_window)
    empty_hits = sum(1 for _ts, _s, _qh, ch, rh in in_window if ch == 0 and rh == 0)
    crystal_hit_searches = sum(1 for _ts, _s, _qh, ch, _rh in in_window if ch > 0)
    total_crystal = sum(ch for _ts, _s, _qh, ch, _rh in in_window)
    total_raw = sum(rh for _ts, _s, _qh, _ch, rh in in_window)

    # Count short-window query reformulations within the same session_key.
    last_by_session: dict[str, tuple[float, str]] = {}
    reformulations = 0
    for ts, s_key, q_hash, _ch, _rh in in_window:
        prev = last_by_session.get(s_key)
        if prev is not None:
            prev_ts, prev_hash = prev
            if q_hash and prev_hash and q_hash != prev_hash and 0.0 <= (ts - prev_ts) <= _REFORMULATION_WINDOW_S:
                reformulations += 1
        last_by_session[s_key] = (ts, q_hash)

    return {
        "total_searches": total,
        "empty_hit_count": empty_hits,
        "empty_hit_rate": round(empty_hits / total, 4) if total > 0 else 0.0,
        "crystal_hit_count": crystal_hit_searches,
        "crystal_hit_ratio": round(crystal_hit_searches / total, 4) if total > 0 else 0.0,
        "crystal_hit_share": (
            round(total_crystal / (total_crystal + total_raw), 4)
            if (total_crystal + total_raw) > 0
            else 0.0
        ),
        "reformulation_count": reformulations,
    }


def _build_anomalies(groups: dict[str, Any]) -> list[dict[str, Any]]:
    anomalies: list[dict[str, Any]] = []
    tok = groups["token_efficiency"]
    ratio = tok.get("daily_token_ratio_vs_7d_median")
    if ratio is not None and ratio > 2.0:
        anomalies.append(
            {
                "group": "token_efficiency",
                "code": "daily_token_spike",
                "severity": "warn",
                "summary": f"近 24h Token 消耗为近 7 天日均中位数的 {ratio} 倍",
                "value": ratio,
                "threshold": 2.0,
            }
        )
    lat = groups["latency_and_backlog"]["latency"]["overall"]
    if lat["over_8s"] > 0:
        anomalies.append(
            {
                "group": "latency_and_backlog",
                "code": "latency_over_8s",
                "severity": "high",
                "summary": f"窗口内出现 {lat['over_8s']} 次超过 8s 的慢请求",
                "value": lat["over_8s"],
                "threshold": 0,
            }
        )
    elif lat["p95_ms"] > 3000.0:
        anomalies.append(
            {
                "group": "latency_and_backlog",
                "code": "latency_p95_high",
                "severity": "warn",
                "summary": f"整体请求 P95 耗时 {lat['p95_ms']}ms 超过 3000ms",
                "value": lat["p95_ms"],
                "threshold": 3000.0,
            }
        )
    qb = groups["latency_and_backlog"]["queue_backlog"]
    if qb["pending_depth"] > 50:
        anomalies.append(
            {
                "group": "latency_and_backlog",
                "code": "queue_backlog_deep",
                "severity": "warn",
                "summary": f"蒸馏队列积压 {qb['pending_depth']} 条",
                "value": qb["pending_depth"],
                "threshold": 50,
            }
        )
    if qb["oldest_pending_age_seconds"] is not None and qb["oldest_pending_age_seconds"] > 3600:
        anomalies.append(
            {
                "group": "latency_and_backlog",
                "code": "queue_oldest_stale",
                "severity": "warn",
                "summary": f"最老待处理任务已滞留 {qb['oldest_pending_age_seconds']} 秒",
                "value": qb["oldest_pending_age_seconds"],
                "threshold": 3600,
            }
        )
    integ = groups["write_and_distill_integrity"]
    if integ["merge_shrinkage"]["count"] > 0:
        anomalies.append(
            {
                "group": "write_and_distill_integrity",
                "code": "merge_body_shrinkage",
                "severity": "high",
                "summary": f"检测到 {integ['merge_shrinkage']['count']} 次并页正文锐减 >30%",
                "value": integ["merge_shrinkage"]["count"],
                "threshold": 0,
            }
        )
    if integ["distill_failures"]["failed_count"] > 0:
        anomalies.append(
            {
                "group": "write_and_distill_integrity",
                "code": "distill_failures_present",
                "severity": "warn",
                "summary": f"窗口内蒸馏失败/死信 {integ['distill_failures']['failed_count']} 条",
                "value": integ["distill_failures"]["failed_count"],
                "threshold": 0,
            }
        )
    if integ["event_at_missing"]["total_sources"] >= 5 and integ["event_at_missing"]["missing_rate"] > 0.2:
        anomalies.append(
            {
                "group": "write_and_distill_integrity",
                "code": "event_at_missing_high",
                "severity": "warn",
                "summary": f"来源 event_at 缺失率 {round(integ['event_at_missing']['missing_rate'] * 100, 1)}%",
                "value": integ["event_at_missing"]["missing_rate"],
                "threshold": 0.2,
            }
        )
    hc = groups["host_connectivity"]
    if hc["suspected_absent_hosts"]:
        anomalies.append(
            {
                "group": "host_connectivity",
                "code": "same_machine_host_absent",
                "severity": "high",
                "summary": f"发现 {len(hc['suspected_absent_hosts'])} 个同机活跃但自身长期未心跳的疑似失联宿主",
                "value": len(hc["suspected_absent_hosts"]),
                "threshold": 0,
            }
        )
    if hc["incident_summary"]["stale_fallback_count"] > 0:
        anomalies.append(
            {
                "group": "host_connectivity",
                "code": "host_stale_fallback",
                "severity": "warn",
                "summary": f"窗口内宿主退回本地旧记忆包 {hc['incident_summary']['stale_fallback_count']} 次",
                "value": hc["incident_summary"]["stale_fallback_count"],
                "threshold": 0,
            }
        )
    rp = groups["recall_proxy"]
    if rp["total_searches"] >= 5 and rp["empty_hit_rate"] > 0.3:
        anomalies.append(
            {
                "group": "recall_proxy",
                "code": "search_empty_rate_high",
                "severity": "warn",
                "summary": f"检索空命中率 {round(rp['empty_hit_rate'] * 100, 1)}%",
                "value": rp["empty_hit_rate"],
                "threshold": 0.3,
            }
        )
    return anomalies


def compute_health_metrics(
    con: sqlite3.Connection,
    *,
    window: str = "24h",
    cost_con: sqlite3.Connection | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute all 5 runtime health metric groups + threshold anomaly summary."""
    win = window if window in WINDOW_HOURS else "24h"
    hours = WINDOW_HOURS[win]
    now_ts = time.time() if now is None else float(now)
    cutoff = _cutoff_iso(hours, now=now_ts)

    groups = {
        "token_efficiency": _group_token_efficiency(con, cost_con, cutoff=cutoff, now_ts=now_ts),
        "latency_and_backlog": _group_latency_and_backlog(con, window_hours=hours, now_ts=now_ts),
        "write_and_distill_integrity": _group_write_and_distill_integrity(con, cutoff=cutoff),
        "host_connectivity": _group_host_connectivity(con, cutoff=cutoff, now_ts=now_ts),
        "recall_proxy": _group_recall_proxy(window_hours=hours, now_ts=now_ts),
    }
    return {
        "ok": True,
        "window": win,
        "generated_at": datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        **groups,
        "anomalies": _build_anomalies(groups),
    }
