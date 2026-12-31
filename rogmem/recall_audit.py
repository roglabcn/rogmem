"""Issue #309: asynchronous search log, nightly recall audit, weekly live questions.

The search path only enqueues an in-memory record. Disk writes, retention,
nightly judging and weekly question generation run off that path.
"""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import logging
import hashlib
import json
import queue
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
import unicodedata
from typing import Any, Callable

BEIJING = timezone(timedelta(hours=8))

RETENTION_DAYS = 7
MAX_SEARCH_EVENTS = 20000
QUEUE_MAX = 2000
REFORMULATION_SECONDS = 180
CORRECTION_WINDOW_SECONDS = 30 * 60
LOW_SCORE_EDGE = 1.0 / 66.0
BLIND_SAMPLE_MIN = 20
BLIND_SAMPLE_TARGET = 25
BLIND_SAMPLE_MAX = 30
DAILY_AUDIT_ITEM_CAP = 80
DAILY_AUDIT_TOKEN_CAP = 300000
WEEKLY_QUESTION_MIN = 10
WEEKLY_QUESTION_MAX = 20
WEEKLY_TOKEN_CAP = 160000
MAX_CALL_INPUT_CHARS = 24000
NIGHT_START_HOUR = 1
NIGHT_END_HOUR = 6
DEEP_CANDIDATE_CAP = 8
HIT_TEXT_LIMIT = 240
QUERY_LIMIT = 500

VERDICTS = frozenset({"hit_ok", "confirmed_miss", "not_in_memory"})
FAILURE_MODES = frozenset({
    "none",
    "missing_temporal_anchor",
    "passage_truncated",
    "entity_confusion",
    "stale_conclusion_only",
    "lexical_gap",
    "other",
})
MISS_MODES = frozenset({
    "missing_temporal_anchor",
    "passage_truncated",
    "entity_confusion",
    "stale_conclusion_only",
    "lexical_gap",
    "other",
})
QUESTION_DIMENSIONS = frozenset({"temporal_change", "decision_update", "cross_session_link"})

CORRECTION_PATTERN = re.compile(
    r"不对|不是这样|不是这个|不是的|不是我问|我问的是|我说的是|我的意思是|更正|纠正|修正|"
    r"说错|错了|错误|有误|弄错|记错|改成|其实是|实际上|应该是|重新说|再说一遍|换句话说|"
    r"换个说法|再查|再搜|没找到|查不到|指的是|"
    r"\b(?:wrong|incorrect|correction|correct that|actually|instead|i meant|i mean|"
    r"not what|in other words|to rephrase|rephrase|let me clarify|try again|search again|"
    r"that's not|that is not|didn't find|did not find|no results)\b|^\s*no[,，.!！]",
    re.IGNORECASE,
)
_TEXT_UNITS = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+|(?:(?![\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])[^\W_])+"
)
_STOP_UNITS = frozenset({
    "the", "a", "an", "is", "are", "was", "were", "to", "of", "in", "on", "for",
    "and", "or", "what", "which", "how", "when", "where", "did", "do", "does",
    "it", "this", "that", "i", "me", "my", "you", "please", "about", "with",
    "什么", "怎么", "如何", "请问", "一下", "一个", "这个", "那个", "我们", "你们",
    "他们", "是否", "哪个", "哪里", "现在", "可以", "不对", "不是",
})

SUPPRESS_SEARCH_LOG: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "rogmem_suppress_search_log", default=False
)
SEARCH_META: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "rogmem_search_meta", default=None
)

_QUEUE: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=QUEUE_MAX)
_WRITER_LOCK = threading.Lock()
_WRITER: threading.Thread | None = None
_WRITER_STOP = threading.Event()
_DROPPED = 0
_WRITTEN = 0
_PAUSE_WRITER = threading.Event()
_LOG = logging.getLogger(__name__)
OUTPUT_TOKEN_RESERVE = 1200
_JOB_LOCK = threading.Lock()
_SCHEDULER: threading.Thread | None = None
_LAST_CLEANUP: dict[str, float] = {}
_TABLES = (
    "search_events", "recall_audits", "recall_audit_budget",
    "weekly_live_questions", "recall_job_state",
)

def utcnow() -> datetime:
    return datetime.now(timezone.utc)

def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()

def _parse_time(text: str | None) -> datetime | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

def beijing_now(now: datetime | None = None) -> datetime:
    moment = utcnow() if now is None else now
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(BEIJING)

def in_night_window(now: datetime | None = None) -> bool:
    hour = beijing_now(now).hour
    return NIGHT_START_HOUR <= hour < NIGHT_END_HOUR

def beijing_day(now: datetime | None = None) -> str:
    return beijing_now(now).date().isoformat()

def beijing_week(now: datetime | None = None) -> str:
    local = beijing_now(now).date()
    iso = local.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"

def ensure_recall_audit_tables(con: sqlite3.Connection) -> None:
    existing = {
        row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?,?,?,?)",
            _TABLES,
        )
    }
    if len(existing) == len(_TABLES):
        return
    con.execute(
        """CREATE TABLE IF NOT EXISTS search_events (
             search_event_id TEXT PRIMARY KEY,
             occurred_at TEXT NOT NULL,
             session_key TEXT NOT NULL DEFAULT '',
             host_name TEXT NOT NULL DEFAULT '',
             device_id TEXT NOT NULL DEFAULT '',
             query TEXT NOT NULL DEFAULT '',
             hits_summary TEXT NOT NULL DEFAULT '[]',
             hit_crystal_ids TEXT NOT NULL DEFAULT '[]',
             latency_ms REAL NOT NULL DEFAULT 0,
             hit_count INTEGER NOT NULL DEFAULT 0,
             empty_hit INTEGER NOT NULL DEFAULT 0,
             reformulated INTEGER NOT NULL DEFAULT 0,
             low_score_edge INTEGER NOT NULL DEFAULT 0,
             top_score REAL,
             result_limit INTEGER NOT NULL DEFAULT 5,
             audited_at TEXT
           )"""
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS search_events_occurred ON search_events(occurred_at DESC, search_event_id)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS search_events_session ON search_events(session_key, occurred_at DESC)"
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS recall_audits (
             search_event_id TEXT PRIMARY KEY,
             audited_at TEXT NOT NULL,
             day_key TEXT NOT NULL,
             signal_tags TEXT NOT NULL DEFAULT '',
             verdict TEXT NOT NULL DEFAULT '',
             failure_mode TEXT NOT NULL DEFAULT 'none',
             missed_crystal_ids TEXT NOT NULL DEFAULT '[]',
             reason TEXT NOT NULL DEFAULT '',
             tokens_used INTEGER NOT NULL DEFAULT 0,
             status TEXT NOT NULL DEFAULT 'done'
           )"""
    )
    con.execute("CREATE INDEX IF NOT EXISTS recall_audits_day ON recall_audits(day_key, failure_mode)")
    con.execute(
        """CREATE TABLE IF NOT EXISTS recall_audit_budget (
             day_key TEXT PRIMARY KEY,
             items_used INTEGER NOT NULL DEFAULT 0,
             tokens_used INTEGER NOT NULL DEFAULT 0
           )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS weekly_live_questions (
             question_id TEXT PRIMARY KEY,
             week_key TEXT NOT NULL,
             created_at TEXT NOT NULL,
             query TEXT NOT NULL DEFAULT '',
             target_crystal_id TEXT NOT NULL DEFAULT '',
             dimension TEXT NOT NULL DEFAULT '',
             expected_focus TEXT NOT NULL DEFAULT '',
             evaluated_at TEXT,
             recalled INTEGER,
             retired_at TEXT
           )"""
    )
    con.execute("CREATE INDEX IF NOT EXISTS weekly_live_questions_week ON weekly_live_questions(week_key, retired_at)")
    con.execute(
        """CREATE TABLE IF NOT EXISTS recall_job_state (
             job_name TEXT PRIMARY KEY,
             last_key TEXT NOT NULL DEFAULT '',
             updated_at TEXT NOT NULL DEFAULT ''
           )"""
    )

def _norm_query(query: str) -> str:
    return " ".join(str(query or "").strip().lower().split())

def _clip(text: str, limit: int) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[:limit]

def set_search_meta(*, session_key: str = "", host_name: str = "", device_id: str = "") -> contextvars.Token:
    return SEARCH_META.set({
        "session_key": str(session_key or "")[:80],
        "host_name": str(host_name or "")[:80],
        "device_id": str(device_id or "")[:80],
    })

def reset_search_meta(token: contextvars.Token) -> None:
    SEARCH_META.reset(token)

def build_hit_records(crystals: list[dict], raw: list[dict], rrf_rows: list[dict]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for idx, item in enumerate(crystals):
        row = rrf_rows[idx] if idx < len(rrf_rows) else {}
        score = row.get("final_score")
        hits.append({
            "key": str(row.get("key") or ""),
            "crystal": str(item.get("crystal") or ""),
            "field": str(item.get("field") or ""),
            "text": _clip(str(item.get("text") or ""), HIT_TEXT_LIMIT),
            "score": None if score is None else float(score),
            "kind": "crystal",
        })
    for item in raw:
        hits.append({
            "key": "",
            "crystal": str(item.get("crystal") or ""),
            "field": str(item.get("field") or "raw"),
            "text": _clip(str(item.get("text") or ""), HIT_TEXT_LIMIT),
            "source_id": str(item.get("source_id") or ""),
            "score": None,
            "kind": "raw",
        })
    return hits

def pause_writer_for_test(paused: bool) -> None:
    if paused:
        _PAUSE_WRITER.set()
    else:
        _PAUSE_WRITER.clear()

def _current_data() -> str:
    from rogmem import engine

    data = getattr(engine, "_DATA", None)
    return "" if data is None else str(data)


def enqueue_search_event(

    query: str,
    *,
    crystals: list[dict],
    raw: list[dict],
    rrf_rows: list[dict],
    latency_ms: float,
    result_limit: int,
    now: datetime | None = None,
) -> str | None:
    """Queue one finished search. Never writes SQLite and never waits on a full queue."""
    global _DROPPED
    if SUPPRESS_SEARCH_LOG.get():
        return None
    meta = SEARCH_META.get()
    if meta is None:
        meta = {}
    hits = build_hit_records(crystals, raw, rrf_rows)
    crystal_hits = len(crystals)
    raw_hits = len(raw)
    hit_count = crystal_hits + raw_hits
    scores = [float(h["score"]) for h in hits if h.get("score") is not None]
    top_score = max(scores) if scores else None
    empty_hit = 1 if hit_count == 0 else 0
    low_score_edge = 0
    if hit_count > 0 and crystal_hits == 0 and raw_hits > 0:
        low_score_edge = 1
    elif top_score is not None and hit_count > 0 and top_score <= LOW_SCORE_EDGE:
        low_score_edge = 1
    event_id = uuid.uuid4().hex
    moment = utcnow() if now is None else now
    record = {
        "search_event_id": event_id,
        "occurred_at": _iso(moment),
        "session_key": str(meta.get("session_key") or "")[:80],
        "host_name": str(meta.get("host_name") or "")[:80],
        "device_id": str(meta.get("device_id") or "")[:80],
        "query": _clip(str(query or ""), QUERY_LIMIT),
        "_data": _current_data(),
        "hits": hits,
        "latency_ms": max(0.0, float(latency_ms)),
        "hit_count": hit_count,
        "empty_hit": empty_hit,
        "low_score_edge": low_score_edge,
        "top_score": top_score,
        "result_limit": max(0, int(result_limit)),
    }
    try:
        _QUEUE.put_nowait(record)
    except queue.Full:
        _DROPPED += 1
        return None
    _ensure_writer()
    return event_id

def _ensure_writer() -> None:
    global _WRITER
    writer = _WRITER
    if writer is not None and writer.is_alive() and not _WRITER_STOP.is_set():
        return
    if not _WRITER_LOCK.acquire(blocking=False):
        return
    try:
        if _WRITER is not None and _WRITER.is_alive():
            return
        _WRITER_STOP.clear()
        thread = threading.Thread(target=_writer_loop, name="rogmem-search-log", daemon=True)
        _WRITER = thread
        thread.start()
    finally:
        _WRITER_LOCK.release()



def _take_batch(first: dict[str, Any]) -> list[dict[str, Any]]:
    batch = [first]
    while len(batch) < 50:
        try:
            nxt = _QUEUE.get_nowait()
        except queue.Empty:
            break
        if nxt is None:
            _QUEUE.task_done()
            continue
        batch.append(nxt)
    return batch


def _writer_loop() -> None:
    try:
        while True:
            stopping = _WRITER_STOP.is_set()
            if _PAUSE_WRITER.is_set() and not stopping:
                _WRITER_STOP.wait(0.02)
                continue
            try:
                item = _QUEUE.get_nowait() if stopping else _QUEUE.get(timeout=0.2)
            except queue.Empty:
                if stopping:
                    break
                # Also enforce retention when no new searches arrive.
                _periodic_idle_cleanup()
                continue
            if item is None:
                _QUEUE.task_done()
                continue
            _write_batch(_take_batch(item))
    finally:
        _close_writer_connection()


def _close_writer_connection() -> None:
    try:
        from rogmem import engine

        local = getattr(engine, "_LOCAL", None)
        con = getattr(local, "con", None)
        if con is not None and con is not getattr(engine, "_DB", None):
            con.close()
            local.con = None
            local.data = None
    except Exception:
        _LOG.exception("closing search log writer connection failed")


def shutdown_writer(timeout: float = 5.0) -> bool:
    # Drain queued events and stop the background writer within a bounded time.
    with _WRITER_LOCK:
        writer = _WRITER
        if writer is None:
            return _QUEUE.unfinished_tasks == 0
        _WRITER_STOP.set()
        deadline = time.monotonic() + max(0.1, timeout)
        if writer is not threading.current_thread():
            writer.join(max(0.0, deadline - time.monotonic()))
        alive = writer.is_alive()
        if not alive:
            globals()["_WRITER"] = None
        return not alive and _QUEUE.unfinished_tasks == 0


def _periodic_idle_cleanup() -> None:
    try:
        from rogmem import engine

        data = getattr(engine, "_DATA", None)
        if data is None:
            return
        key = str(data)
        last = _LAST_CLEANUP.get(key)
        now = time.monotonic()
        if last is None:
            _LAST_CLEANUP[key] = now
            return
        if now - last < 3600:
            return
        con = engine.db()
        with _write_tx(con):
            cleanup_search_events(con)
        _LAST_CLEANUP.clear()
        _LAST_CLEANUP[key] = now
    except Exception:
        _LOG.warning("periodic search log cleanup failed", exc_info=True)

@contextlib.contextmanager
def _write_tx(con: sqlite3.Connection):
    from rogmem import engine

    with engine.LOCK:
        try:
            yield
            con.commit()
        except BaseException:
            con.rollback()
            raise


def _redact(text: str) -> str:
    from rogmem.redact import redact_text

    return redact_text(str(text or ""))


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
    )

def _resolve_crystal_id(con: sqlite3.Connection, key: str) -> str:
    if not key:
        return ""
    if key.startswith("page:"):
        return key[5:]
    row = con.execute("SELECT crystal_id FROM statements WHERE id=?", (key,)).fetchone()
    if row is None:
        return ""
    return str(row["crystal_id"] or "")

def _write_batch(batch: list[dict[str, Any]]) -> None:
    global _WRITTEN, _DROPPED
    if not batch:
        return
    try:
        from rogmem import engine

        current = str(engine._DATA) if engine._DATA is not None else ""
        accepted: list[dict[str, Any]] = []
        for record in batch:
            origin = str(record.get("_data") or "")
            if origin and origin != current:
                _DROPPED += 1
                continue
            accepted.append(record)
        if not accepted:
            return
        with engine.LOCK:
            if (str(engine._DATA) if engine._DATA is not None else "") != current:
                _DROPPED += len(accepted)
                return
            con = engine.db()
            with _write_tx(con):
                ensure_recall_audit_tables(con)
                for record in accepted:
                    hits = record.get("hits") or []
                    crystal_ids: list[str] = []
                    for hit in hits:
                        cid = _resolve_crystal_id(con, str(hit.get("key") or ""))
                        if cid and cid not in crystal_ids:
                            crystal_ids.append(cid)
                        if cid:
                            hit["crystal_id"] = cid
                    for hit in hits:
                        hit["text"] = _redact(str(hit.get("text") or ""))
                    record["query"] = _redact(str(record.get("query") or ""))
                    reformulated = _mark_reformulation(con, record)
                    con.execute(
                        """INSERT OR REPLACE INTO search_events(
                             search_event_id, occurred_at, session_key, host_name, device_id, query,
                             hits_summary, hit_crystal_ids, latency_ms, hit_count, empty_hit,
                             reformulated, low_score_edge, top_score, result_limit
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            record["search_event_id"],
                            record["occurred_at"],
                            record["session_key"],
                            record["host_name"],
                            record["device_id"],
                            record["query"],
                            json.dumps(hits, ensure_ascii=False),
                            json.dumps(crystal_ids, ensure_ascii=False),
                            record["latency_ms"],
                            record["hit_count"],
                            record["empty_hit"],
                            reformulated,
                            record["low_score_edge"],
                            record["top_score"],
                            record["result_limit"],
                        ),
                    )
                    _WRITTEN += 1
                _cleanup_after_write(con, current)
    except Exception:
        _DROPPED += len(batch)
        _LOG.warning("search log batch write failed", exc_info=True)
    finally:
        for _ in batch:
            _QUEUE.task_done()


def _cleanup_after_write(con: sqlite3.Connection, key: str) -> None:
    now = time.monotonic()
    last = _LAST_CLEANUP.get(key)
    count = int(con.execute("SELECT COUNT(*) FROM search_events").fetchone()[0])
    if last is None or now - last >= 60 or count > MAX_SEARCH_EVENTS:
        cleanup_search_events(con)
        _LAST_CLEANUP.clear()
        _LAST_CLEANUP[key] = now

def _mark_reformulation(con: sqlite3.Connection, record: dict[str, Any]) -> int:
    session_key = str(record.get("session_key") or "")
    if not session_key:
        return 0
    occurred = _parse_time(record.get("occurred_at"))
    if occurred is None:
        return 0
    since = _iso(occurred - timedelta(seconds=REFORMULATION_SECONDS))
    rows = con.execute(
        """SELECT search_event_id, query, occurred_at FROM search_events
           WHERE session_key=? AND occurred_at>=? AND occurred_at<=?
           ORDER BY occurred_at DESC LIMIT 8""",
        (session_key, since, record["occurred_at"]),
    ).fetchall()
    current = _norm_query(record.get("query") or "")
    marked = 0
    for row in rows:
        previous = _norm_query(row["query"] or "")
        if previous and current and previous != current:
            marked = 1
            con.execute(
                "UPDATE search_events SET reformulated=1 WHERE search_event_id=?",
                (row["search_event_id"],),
            )
    return marked

def cleanup_search_events(
    con: sqlite3.Connection,
    *,
    now: datetime | None = None,
    retention_days: int = RETENTION_DAYS,
    max_rows: int = MAX_SEARCH_EVENTS,
) -> dict[str, int]:
    ensure_recall_audit_tables(con)
    moment = utcnow() if now is None else now
    cutoff = _iso(moment - timedelta(days=retention_days))
    old = con.execute("DELETE FROM search_events WHERE occurred_at < ?", (cutoff,))
    removed_age = max(0, int(old.rowcount or 0))
    count_row = con.execute("SELECT COUNT(*) AS n FROM search_events").fetchone()
    total = int(count_row["n"] if count_row else 0)
    removed_cap = 0
    max_rows = max(0, int(max_rows))
    if total > max_rows:
        extra = total - max_rows
        cur = con.execute(
            """DELETE FROM search_events WHERE search_event_id IN (
                 SELECT search_event_id FROM search_events
                 ORDER BY occurred_at ASC, search_event_id ASC LIMIT ?
               )""",
            (extra,),
        )
        removed_cap = max(0, int(cur.rowcount or 0))
    con.execute(
        """DELETE FROM recall_audits
           WHERE NOT EXISTS (
             SELECT 1 FROM search_events e
             WHERE e.search_event_id = recall_audits.search_event_id
           )"""
    )
    con.execute("DELETE FROM weekly_live_questions WHERE created_at < ?", (cutoff,))
    old_day = moment - timedelta(days=retention_days)
    con.execute(
        "DELETE FROM recall_audit_budget WHERE day_key NOT LIKE 'weekly:%' AND day_key < ?",
        (beijing_day(old_day),),
    )
    con.execute(
        "DELETE FROM recall_audit_budget WHERE day_key LIKE 'weekly:%' AND day_key < ?",
        ("weekly:" + beijing_week(moment - timedelta(days=14)),),
    )
    return {"removed_age": removed_age, "removed_cap": removed_cap}

def flush_search_events(timeout: float = 5.0) -> None:
    """Wait until queued search events are written. For tests and shutdown."""
    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        if _QUEUE.unfinished_tasks == 0:
            return
        time.sleep(0.02)
    raise TimeoutError("search event queue did not drain")

def dropped_count() -> int:
    return _DROPPED

def _tokens_estimate(*parts: str) -> int:
    total = 0
    for part in parts:
        text = str(part or "")
        ascii_count = sum(1 for ch in text if ord(ch) < 128)
        # ASCII averages fewer than one token per character; reserve every two
        # ASCII characters and every non-ASCII character conservatively.
        total += (ascii_count + 1) // 2 + (len(text) - ascii_count)
    return max(1, total)


def _reservation(system: str, user: str) -> int:
    # Reserve estimated input plus a margin and the maximum completion length.
    estimated = _tokens_estimate(system) + _tokens_estimate(user)
    return estimated + (estimated + 4) // 5 + OUTPUT_TOKEN_RESERVE


def _bounded_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Keep complete bodies; leave out additional candidates rather than cutting text.
    selected: list[dict[str, Any]] = []
    used = 0
    for candidate in candidates:
        size = len(str(candidate.get("body") or "")) + len(str(candidate.get("name") or "")) + 128
        if used + size > MAX_CALL_INPUT_CHARS:
            continue
        selected.append(candidate)
        used += size
    return selected


def _actual_tokens(system: str, user: str, raw: str) -> int:
    return _tokens_estimate(system) + _tokens_estimate(user) + _tokens_estimate(raw)

def _budget(con: sqlite3.Connection, day_key: str) -> tuple[int, int]:
    row = con.execute(
        "SELECT items_used, tokens_used FROM recall_audit_budget WHERE day_key=?",
        (day_key,),
    ).fetchone()
    if row is None:
        return 0, 0
    return int(row["items_used"]), int(row["tokens_used"])

def _add_budget(con: sqlite3.Connection, day_key: str, *, items: int, tokens: int) -> None:
    con.execute(
        """INSERT INTO recall_audit_budget(day_key, items_used, tokens_used) VALUES(?,?,?)
           ON CONFLICT(day_key) DO UPDATE SET
             items_used=items_used+excluded.items_used,
             tokens_used=tokens_used+excluded.tokens_used""",
        (day_key, items, tokens),
    )

def _job_done(con: sqlite3.Connection, job_name: str, key: str) -> bool:
    row = con.execute(
        "SELECT last_key FROM recall_job_state WHERE job_name=?",
        (job_name,),
    ).fetchone()
    return row is not None and str(row["last_key"]) == key

def _mark_job(con: sqlite3.Connection, job_name: str, key: str) -> None:
    con.execute(
        """INSERT INTO recall_job_state(job_name, last_key, updated_at) VALUES(?,?,?)
           ON CONFLICT(job_name) DO UPDATE SET last_key=excluded.last_key, updated_at=excluded.updated_at""",
        (job_name, key, _iso(utcnow())),
    )

def _text_features(text: str) -> tuple[set[str], set[str]]:
    """Return primary lexical units and CJK characters, independent of whitespace."""
    normalized = unicodedata.normalize("NFKC", str(text or "")).casefold().replace("’", "'")
    units: set[str] = set()
    chars: set[str] = set()
    for match in _TEXT_UNITS.finditer(normalized):
        token = match.group(0)
        if _is_cjk(token[0]):
            chars.update(token)
            if len(token) == 1:
                units.add(token)
            else:
                for i in range(len(token) - 1):
                    bigram = token[i:i + 2]
                    if bigram not in _STOP_UNITS:
                        units.add(bigram)
        elif token not in _STOP_UNITS:
            units.add(token)
    return units, chars


def _query_tokens(query: str) -> set[str]:
    return _text_features(query)[0]

def _has_correction_marker(body: str) -> bool:
    text = unicodedata.normalize("NFKC", str(body or "")).replace("’", "'")
    return CORRECTION_PATTERN.search(text) is not None


def _is_followup_correction(query: str, body: str) -> bool:
    q_units, q_chars = _text_features(query)
    if not q_units or not body:
        return False
    b_units, b_chars = _text_features(body)
    shared = len(q_units & b_units)
    coverage = shared / len(q_units)
    char_coverage = len(q_chars & b_chars) / len(q_chars) if q_chars else 0.0

    if _has_correction_marker(body):
        if len(q_units) <= 2 and shared >= 1:
            return True
        if len(query.strip()) == 1 and q_chars and q_chars <= b_chars:
            return True
        if shared >= 2 and coverage >= 0.25:
            return True
        # Word order can change in a Chinese restatement while characters remain.
        if len(q_chars) >= 4 and char_coverage >= 0.75:
            return True
        if shared >= 1 and len(q_chars) >= 3 and char_coverage >= 0.6:
            return True
        return False

    # A user repeating most of the same question is a restatement even without
    # an explicit correction phrase.
    if len(q_units) >= 2 and coverage >= 0.75:
        return True
    return False

def _load_followups(
    con: sqlite3.Connection,
    since: datetime,
    until: datetime,
) -> list[tuple[datetime, str, str]]:
    # Compare calendar dates loosely in SQL, then compare parsed instants so
    # both UTC Z and explicit-offset timestamps work.
    rows = con.execute(
        """SELECT body, agent_id, ingested_at, kind, redacted FROM sources
           WHERE ingested_at >= ? AND ingested_at <= ?
             AND kind='user'
           ORDER BY ingested_at ASC""",
        (
            (since - timedelta(days=1)).date().isoformat(),
            (until + timedelta(days=2)).date().isoformat(),
        ),
    ).fetchall()
    result: list[tuple[datetime, str, str]] = []
    for row in rows:
        if int(row["redacted"] or 0):
            continue
        when = _parse_time(row["ingested_at"])
        if when is None or when <= since or when > until:
            continue
        body = str(row["body"] or "")
        if body:
            result.append((when, str(row["agent_id"] or ""), body[:4000]))
    result.sort(key=lambda item: item[0])
    return result


def _match_followups(
    event: sqlite3.Row,
    followups: list[tuple[datetime, str, str]],
    times: list[datetime] | None = None,
) -> bool:
    import bisect

    occurred = _parse_time(event["occurred_at"])
    if occurred is None:
        return False
    until = occurred + timedelta(seconds=CORRECTION_WINDOW_SECONDS)
    session_key = str(event["session_key"] or "")
    if times is None:
        times = [item[0] for item in followups]
    idx = bisect.bisect_right(times, occurred)
    query = str(event["query"] or "")
    while idx < len(followups) and followups[idx][0] <= until:
        _, agent_id, body = followups[idx]
        idx += 1
        if session_key and agent_id and agent_id != session_key:
            continue
        if _is_followup_correction(query, body):
            return True
    return False


def correction_after_search(con: sqlite3.Connection, event: sqlite3.Row) -> bool:
    occurred = _parse_time(event["occurred_at"])
    if occurred is None:
        return False
    followups = _load_followups(
        con, occurred, occurred + timedelta(seconds=CORRECTION_WINDOW_SECONDS)
    )
    return _match_followups(event, followups)

def select_audit_samples(
    con: sqlite3.Connection,
    *,
    now: datetime | None = None,
    lookback_hours: int | None = None,
) -> list[dict[str, Any]]:
    """Prefer high-signal failures, then a blind sample of 20-30 normal requests."""
    ensure_recall_audit_tables(con)
    moment = utcnow() if now is None else now
    retention_start = moment - timedelta(days=RETENTION_DAYS)
    window_start = retention_start if lookback_hours is None else max(
        retention_start, moment - timedelta(hours=lookback_hours)
    )
    rows = con.execute(
        """SELECT * FROM search_events
           WHERE occurred_at >= ? AND occurred_at <= ? AND audited_at IS NULL
           ORDER BY occurred_at ASC, search_event_id ASC""",
        (_iso(window_start), _iso(moment)),
    ).fetchall()
    followups = _load_followups(con, window_start, moment) if rows else []
    followup_times = [item[0] for item in followups]
    high: list[dict[str, Any]] = []
    normal: list[sqlite3.Row] = []
    for row in rows:
        tags: list[str] = []
        if int(row["reformulated"] or 0) == 1:
            tags.append("reformulation")
        if int(row["empty_hit"] or 0) == 1:
            tags.append("empty_hit")
        if int(row["low_score_edge"] or 0) == 1:
            tags.append("low_score_edge")
        if _match_followups(row, followups, followup_times):
            tags.append("correction_or_restatement")
        item = {"row": row, "tags": tags}
        if tags:
            high.append(item)
        else:
            normal.append(row)
    priority = {
        "reformulation": 0,
        "empty_hit": 1,
        "low_score_edge": 1,
        "correction_or_restatement": 2,
    }

    def high_key(item: dict[str, Any]) -> tuple[int, str]:
        ranks = [priority[tag] for tag in item["tags"] if tag in priority]
        rank = min(ranks) if ranks else 9
        return rank, str(item["row"]["occurred_at"])

    high.sort(key=high_key)
    if len(normal) >= BLIND_SAMPLE_MAX:
        blind_n = BLIND_SAMPLE_TARGET
    else:
        blind_n = len(normal)
    ordered_normal = sorted(
        normal,
        key=lambda row: hashlib.sha256(str(row["search_event_id"]).encode("utf-8")).hexdigest(),
    )
    blind = [{"row": row, "tags": ["blind_sample"]} for row in ordered_normal[:blind_n]]
    return high + blind

def _deep_candidates(
    con: sqlite3.Connection,
    query: str,
    result_limit: int,
    online_ids: set[str] | None = None,
) -> list[dict[str, str]]:
    from rogmem import engine

    wide_limit = max(int(result_limit) * 4, 20)
    token = SUPPRESS_SEARCH_LOG.set(True)
    try:
        wide = engine.search(query, wide_limit, trace=True)
    finally:
        SUPPRESS_SEARCH_LOG.reset(token)

    wide_ids: list[str] = []

    def add(target: list[str], cid: str) -> None:
        if cid and cid not in target:
            target.append(cid)

    trace = wide.get("trace") if isinstance(wide, dict) else None
    trace_rows = trace.get("rrf") if isinstance(trace, dict) else None
    if trace_rows:
        for entry in trace_rows:
            add(wide_ids, _resolve_crystal_id(con, str(entry.get("key") or "")))
    else:
        for item in wide.get("crystals") or []:
            name = str(item.get("crystal") or "")
            if not name:
                continue
            found = con.execute(
                "SELECT id FROM crystallizations WHERE name=? AND status='active' LIMIT 3",
                (name,),
            ).fetchall()
            for row in found:
                add(wide_ids, str(row["id"]))

    keyword_ids: list[str] = []
    mq = engine._match_query(query)
    if mq:
        for row in engine._fts_top("fts_crystal", "crystal_id", mq, wide_limit):
            add(keyword_ids, str(row["crystal_id"]))
        for row in engine._fts_top("fts_stmt", "stmt_id", mq, wide_limit):
            st = con.execute(
                "SELECT crystal_id FROM statements WHERE id=? AND invalid_at IS NULL",
                (row["stmt_id"],),
            ).fetchone()
            if st is not None:
                add(keyword_ids, str(st["crystal_id"]))

    # Interleave both retrieval paths so supplementary keyword matches are included.
    merged: list[str] = []
    for i in range(max(len(wide_ids), len(keyword_ids))):
        if i < len(wide_ids):
            add(merged, wide_ids[i])
        if i < len(keyword_ids):
            add(merged, keyword_ids[i])

    online = online_ids or set()
    # Fill most slots with candidates missing online, retaining a few online
    # candidates for diagnosing truncated or outdated passages.
    unseen = [cid for cid in merged if cid not in online]
    seen = [cid for cid in merged if cid in online]
    reserved = min(2, len(seen))
    ordered = unseen[: max(0, DEEP_CANDIDATE_CAP - reserved)] + seen[:reserved]
    for cid in merged:
        add(ordered, cid)

    candidates: list[dict[str, str]] = []
    for cid in ordered:
        page = con.execute(
            """SELECT id, name, IFNULL(body_md,'') AS body_md, IFNULL(sketch_md,'') AS sketch_md, status
               FROM crystallizations WHERE id=?""",
            (cid,),
        ).fetchone()
        if page is None or str(page["status"]) != "active":
            continue
        body = str(page["body_md"] or "")
        if not body.strip():
            body = str(page["sketch_md"] or "")
        if not body.strip():
            statements = con.execute(
                """SELECT text FROM statements WHERE crystal_id=? AND invalid_at IS NULL
                   ORDER BY created_at, id""",
                (cid,),
            ).fetchall()
            body = "\n".join(str(st["text"] or "") for st in statements)
        candidates.append({
            "crystal_id": str(page["id"]),
            "name": str(page["name"] or ""),
            "body": body,
        })
        if len(candidates) >= DEEP_CANDIDATE_CAP:
            break
    return candidates

def _format_online_hits(hits_summary: str) -> str:
    try:
        hits = json.loads(hits_summary or "[]")
    except json.JSONDecodeError:
        hits = []
    if not isinstance(hits, list) or not hits:
        return "（无线上命中）"
    lines: list[str] = []
    for idx, hit in enumerate(hits, start=1):
        if not isinstance(hit, dict):
            continue
        cid = str(hit.get("crystal_id") or "")
        name = str(hit.get("crystal") or "")
        text = str(hit.get("text") or "")
        lines.append(f"{idx}. id={cid} 名称={name} 片段={text}")
    if not lines:
        return "（无线上命中）"
    return "\n".join(lines)

def _format_candidates(candidates: list[dict[str, str]]) -> str:
    if not candidates:
        return "（无候选结晶）"
    blocks: list[str] = []
    for item in candidates:
        blocks.append(
            f"crystal_id={item['crystal_id']}\n名称={item['name']}\n完整正文：\n{item['body']}"
        )
    return "\n\n".join(blocks)

def parse_judge_output(raw: str, candidate_ids: set[str]) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    verdict = payload.get("verdict")
    mode = payload.get("failure_mode")
    missed = payload.get("missed_crystal_ids")
    reason = payload.get("reason")
    if verdict not in VERDICTS:
        return None
    if mode not in FAILURE_MODES:
        return None
    if not isinstance(missed, list):
        return None
    if not isinstance(reason, str):
        return None
    cleaned: list[str] = []
    for item in missed:
        if not isinstance(item, str):
            return None
        if item not in candidate_ids:
            return None
        if item not in cleaned:
            cleaned.append(item)
    if verdict != "confirmed_miss" and mode != "none":
        return None
    if verdict == "confirmed_miss" and mode not in MISS_MODES:
        return None
    if verdict == "confirmed_miss" and not cleaned:
        return None
    if verdict == "confirmed_miss" and not candidate_ids:
        return None
    if verdict != "confirmed_miss" and cleaned:
        return None
    return {
        "verdict": verdict,
        "failure_mode": mode,
        "missed_crystal_ids": cleaned,
        "reason": reason[:120],
    }

def _default_complete(system: str, user: str) -> str:
    from rogmem import engine

    target = engine.llm_target("distill")
    if target is None:
        raise RuntimeError("no_llm")
    base, key, model = target
    answer, _finish = engine._complete_chat(
        base,
        key,
        {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "max_tokens": OUTPUT_TOKEN_RESERVE,
        },
        role="distill",
    )
    return answer

def _online_crystal_ids(row: sqlite3.Row) -> set[str]:
    try:
        values = json.loads(str(row["hit_crystal_ids"] or "[]"))
    except (json.JSONDecodeError, TypeError):
        return set()
    if not isinstance(values, list):
        return set()
    return {str(value) for value in values if value}


def run_nightly_audit(
    *,
    now: datetime | None = None,
    force: bool = False,
    complete: Callable[[str, str], str] | None = None,
    item_cap: int = DAILY_AUDIT_ITEM_CAP,
    token_cap: int = DAILY_AUDIT_TOKEN_CAP,
) -> dict[str, Any]:
    from rogmem import engine
    from rogmem.prompts import RECALL_AUDIT_JUDGE_SYSTEM, recall_audit_judge_user

    con = engine.db()
    ensure_recall_audit_tables(con)
    moment = utcnow() if now is None else now
    day_key = beijing_day(moment)
    if not force and not in_night_window(moment):
        return {"ran": False, "reason": "outside_night_window", "day_key": day_key}
    if not force and _job_done(con, "nightly_audit", day_key):
        return {"ran": False, "reason": "already_ran", "day_key": day_key}

    # Persist at most the hard limits, including when callers pass larger values.
    item_cap = max(0, min(int(item_cap), DAILY_AUDIT_ITEM_CAP))
    token_cap = max(0, min(int(token_cap), DAILY_AUDIT_TOKEN_CAP))
    samples = select_audit_samples(con, now=moment)
    items_used, tokens_used = _budget(con, day_key)
    judged = 0
    skipped_cap = 0
    invalid = 0
    confirmed = 0
    caller = complete if complete is not None else _default_complete

    high = [sample for sample in samples if sample["tags"] != ["blind_sample"]]
    blind = [sample for sample in samples if sample["tags"] == ["blind_sample"]]
    remaining_items = max(0, item_cap - items_used)
    # Preserve room for the daily blind sample even when many high-signal events exist.
    reserved_blind = min(len(blind), max(0, remaining_items // 2)) if remaining_items < len(blind) + len(high) else len(blind)
    if remaining_items >= len(blind) and len(high) + len(blind) > remaining_items:
        reserved_blind = min(len(blind), remaining_items)
    high_slots = max(0, remaining_items - reserved_blind)
    ordered_high = high[:high_slots]
    samples_to_run = ordered_high + blind[:reserved_blind]
    extras = high[high_slots:] + blind[reserved_blind:]
    skipped_cap += len(extras)

    for sample in samples_to_run:
        items_used, tokens_used = _budget(con, day_key)
        if items_used >= item_cap:
            skipped_cap += 1
            continue
        if not force:
            try:
                foreground_busy = engine.foreground_busy()
            except AttributeError:
                foreground_busy = False
            if foreground_busy:
                gate = getattr(engine, "_FOREGROUND", None)
                if gate is not None and hasattr(gate, "wait_idle"):
                    gate.wait_idle(max_wait=10.0)
        row = sample["row"]
        online_ids = _online_crystal_ids(row)
        candidates = _deep_candidates(
            con, str(row["query"] or ""), int(row["result_limit"] or 5), online_ids
        )
        candidates = _bounded_candidates(candidates)
        candidate_ids = {c["crystal_id"] for c in candidates}
        user = recall_audit_judge_user(
            str(row["query"] or ""),
            ",".join(sample["tags"]),
            _format_online_hits(str(row["hits_summary"] or "[]")),
            _format_candidates(candidates),
        )
        reserved = _reservation(RECALL_AUDIT_JUDGE_SYSTEM, user)
        with _write_tx(con):
            items_used, tokens_used = _budget(con, day_key)
            allowed = items_used < item_cap and tokens_used + reserved <= token_cap
            if allowed:
                _add_budget(con, day_key, items=1, tokens=reserved)
        if not allowed:
            skipped_cap += 1
            continue

        call_failed = False
        try:
            raw = caller(RECALL_AUDIT_JUDGE_SYSTEM, user)
        except Exception:
            call_failed = True
            raw = ""
        # Unknown provider consumption after an error retains the full reservation.
        spent = reserved if call_failed else _actual_tokens(RECALL_AUDIT_JUDGE_SYSTEM, user, raw)
        if not call_failed and len(str(raw or "")) > OUTPUT_TOKEN_RESERVE:
            spent = max(spent, reserved)
        parsed = None if call_failed else parse_judge_output(raw, candidate_ids)

        if parsed is not None and parsed["verdict"] == "confirmed_miss":
            by_id = {c["crystal_id"]: c for c in candidates}
            supported = [
                cid for cid in parsed["missed_crystal_ids"]
                if cid in by_id and by_id[cid]["body"].strip()
                and (
                    cid not in online_ids
                    or parsed["failure_mode"] in {"passage_truncated", "stale_conclusion_only"}
                )
            ]
            if not supported:
                parsed = None
            else:
                parsed["missed_crystal_ids"] = supported

        status = "done"
        verdict = ""
        mode = "none"
        missed: list[str] = []
        reason = ""
        if call_failed:
            status = "error"
            invalid += 1
        elif parsed is None:
            status = "invalid"
            invalid += 1
        else:
            verdict = str(parsed["verdict"])
            mode = str(parsed["failure_mode"])
            missed = list(parsed["missed_crystal_ids"])
            reason = _redact(str(parsed["reason"]))
            if verdict == "confirmed_miss":
                confirmed += 1

        with _write_tx(con):
            _add_budget(con, day_key, items=0, tokens=spent - reserved)
            con.execute(
                """INSERT OR REPLACE INTO recall_audits(
                     search_event_id, audited_at, day_key, signal_tags, verdict, failure_mode,
                     missed_crystal_ids, reason, tokens_used, status
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    row["search_event_id"],
                    _iso(moment),
                    day_key,
                    ",".join(sample["tags"]),
                    verdict,
                    mode,
                    json.dumps(missed, ensure_ascii=False),
                    reason,
                    spent,
                    status,
                ),
            )
            con.execute(
                "UPDATE search_events SET audited_at=? WHERE search_event_id=?",
                (_iso(moment), row["search_event_id"]),
            )
        judged += 1
        if call_failed and complete is None:
            # Stop this run when the provider is unavailable; avoid spending the
            # entire daily budget on repeated failures.
            break

    with _write_tx(con):
        _mark_job(con, "nightly_audit", day_key)
    items_used, tokens_used = _budget(con, day_key)
    return {
        "ran": True,
        "day_key": day_key,
        "selected": len(samples),
        "judged": judged,
        "confirmed_miss": confirmed,
        "invalid": invalid,
        "skipped_cap": skipped_cap,
        "items_used": items_used,
        "tokens_used": tokens_used,
    }

def _recent_question_crystals(con: sqlite3.Connection, *, now: datetime) -> list[dict[str, Any]]:
    since = _iso(now - timedelta(days=7))
    rows = con.execute(
        """SELECT c.id, c.name, IFNULL(c.body_md,'') AS body_md, IFNULL(c.sketch_md,'') AS sketch_md
           FROM crystallizations c
           WHERE c.status='active' AND (
             EXISTS (SELECT 1 FROM revisions r WHERE r.crystal_id=c.id AND r.created_at>=?)
             OR EXISTS (SELECT 1 FROM statements s WHERE s.crystal_id=c.id AND s.created_at>=?)
           )
           ORDER BY c.name ASC""",
        (since, since),
    ).fetchall()
    picked: list[dict[str, Any]] = []
    for row in rows:
        cid = str(row["id"])
        event_rows = con.execute(
            """SELECT DISTINCT IFNULL(event_at,'') AS event_at FROM statements
               WHERE crystal_id=? AND invalid_at IS NULL AND IFNULL(event_at,'')!=''""",
            (cid,),
        ).fetchall()
        revision_n = con.execute(
            "SELECT COUNT(*) AS n FROM revisions WHERE crystal_id=?",
            (cid,),
        ).fetchone()
        session_rows = con.execute(
            """SELECT DISTINCT IFNULL(src.session_id,'') AS session_id
               FROM statements s JOIN sources src ON src.id=s.source_id
               WHERE s.crystal_id=? AND IFNULL(src.session_id,'')!=''""",
            (cid,),
        ).fetchall()
        dimensions: list[str] = []
        if len(event_rows) >= 2:
            dimensions.append("temporal_change")
        if int(revision_n["n"] if revision_n else 0) >= 2:
            dimensions.append("decision_update")
        if len(session_rows) >= 2:
            dimensions.append("cross_session_link")
        if not dimensions:
            continue
        body = str(row["body_md"] or "")
        if not body.strip():
            body = str(row["sketch_md"] or "")
        if not body.strip():
            continue
        picked.append({
            "crystal_id": cid,
            "name": str(row["name"] or ""),
            "body": body,
            "dimensions": dimensions,
        })
    return picked

def parse_question_output(raw: str, candidate_ids: set[str], max_questions: int) -> list[dict[str, str]] | None:
    text = str(raw or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    questions = payload.get("questions")
    if not isinstance(questions, list):
        return None
    out: list[dict[str, str]] = []
    for item in questions:
        if not isinstance(item, dict):
            return None
        query = item.get("query")
        target = item.get("target_crystal_id")
        dimension = item.get("dimension")
        focus = item.get("expected_focus")
        if not isinstance(query, str) or not query.strip():
            return None
        if not isinstance(target, str) or target not in candidate_ids:
            return None
        if dimension not in QUESTION_DIMENSIONS:
            return None
        if not isinstance(focus, str):
            return None
        out.append({
            "query": query.strip(),
            "target_crystal_id": target,
            "dimension": dimension,
            "expected_focus": focus[:80],
        })
        if len(out) >= max_questions:
            break
    return out

def _target_recalled(con: sqlite3.Connection, query: str, target_id: str, limit: int = 5) -> bool:
    from rogmem import engine

    token = SUPPRESS_SEARCH_LOG.set(True)
    try:
        payload = engine.search(query, limit, trace=True)
    finally:
        SUPPRESS_SEARCH_LOG.reset(token)
    trace = payload.get("trace") if isinstance(payload, dict) else None
    if isinstance(trace, dict):
        for row in trace.get("rrf") or []:
            if isinstance(row, dict) and _resolve_crystal_id(con, str(row.get("key") or "")) == target_id:
                return True
    return False

def run_weekly_questions(
    *,
    now: datetime | None = None,
    force: bool = False,
    complete: Callable[[str, str], str] | None = None,
    token_cap: int = WEEKLY_TOKEN_CAP,
) -> dict[str, Any]:
    from rogmem import engine
    from rogmem.prompts import WEEKLY_LIVE_QUESTION_SYSTEM, weekly_live_question_user

    con = engine.db()
    ensure_recall_audit_tables(con)
    moment = utcnow() if now is None else now
    week_key = beijing_week(moment)
    if not force and not in_night_window(moment):
        return {"ran": False, "reason": "outside_night_window", "week_key": week_key}
    if not force and _job_done(con, "weekly_questions", week_key):
        return {"ran": False, "reason": "already_ran", "week_key": week_key}

    crystals = _recent_question_crystals(con, now=moment)
    crystals = [c for c in crystals if _bounded_candidates([c])]
    if not crystals:
        return {"ran": False, "week_key": week_key, "generated": 0, "evaluated": 0, "reason": "no_candidates"}

    caller = complete if complete is not None else _default_complete
    generated: list[dict[str, str]] = []
    seen_questions: set[str] = set()
    token_cap = max(0, min(int(token_cap), WEEKLY_TOKEN_CAP))
    budget_key = "weekly:" + week_key
    _, tokens_used = _budget(con, budget_key)

    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for crystal in crystals:
        csize = len(crystal["body"]) + len(crystal["name"]) + 128
        if current and (len(current) >= 3 or size + csize > MAX_CALL_INPUT_CHARS):
            batches.append(current)
            current = []
            size = 0
        current.append(crystal)
        size += csize
    if current:
        batches.append(current)

    # First pass covers recent memories. Further passes only run if fewer than
    # ten distinct questions exist, reusing the same approved generation prompt.
    calls = 0
    max_calls = max(4, min(12, len(batches) + 4))
    failed = False
    index = 0
    while calls < max_calls and len(generated) < WEEKLY_QUESTION_MAX:
        if index >= len(batches):
            if len(generated) >= WEEKLY_QUESTION_MIN:
                break
            index = 0
        batch = batches[index]
        index += 1
        remaining = WEEKLY_QUESTION_MAX - len(generated)
        requested = min(remaining, max(3, WEEKLY_QUESTION_MIN - len(generated)))
        candidate_ids = {c["crystal_id"] for c in batch}
        block_parts = []
        for item in batch:
            block_parts.append(
                "crystal_id=" + item["crystal_id"]
                + "\n名称=" + item["name"]
                + "\n变化类型=" + ",".join(item["dimensions"])
                + "\n完整正文：\n" + item["body"]
            )
        user = weekly_live_question_user(requested, "\n\n".join(block_parts))
        reserved = _reservation(WEEKLY_LIVE_QUESTION_SYSTEM, user)
        with _write_tx(con):
            _, tokens_used = _budget(con, budget_key)
            allowed = tokens_used + reserved <= token_cap
            if allowed:
                _add_budget(con, budget_key, items=1, tokens=reserved)
        if not allowed:
            break
        calls += 1
        try:
            raw = caller(WEEKLY_LIVE_QUESTION_SYSTEM, user)
        except Exception:
            failed = True
            break
        spent = _actual_tokens(WEEKLY_LIVE_QUESTION_SYSTEM, user, raw)
        with _write_tx(con):
            _add_budget(con, budget_key, items=0, tokens=spent - reserved)
        parsed = parse_question_output(raw, candidate_ids, requested)
        if parsed is None:
            continue
        for item in parsed:
            normalized = _norm_query(item["query"])
            if normalized in seen_questions:
                continue
            seen_questions.add(normalized)
            generated.append(item)

    evaluated = 0
    recalled_n = 0
    created = _iso(moment)
    results: list[tuple[dict[str, str], bool]] = []
    for item in generated[:WEEKLY_QUESTION_MAX]:
        hit = _target_recalled(con, item["query"], item["target_crystal_id"])
        evaluated += 1
        if hit:
            recalled_n += 1
        results.append((item, hit))

    with _write_tx(con):
        # Previous weeks' retired questions are removed before storing this run.
        con.execute("DELETE FROM weekly_live_questions WHERE week_key != ?", (week_key,))
        for item, hit in results:
            con.execute(
                """INSERT INTO weekly_live_questions(
                     question_id, week_key, created_at, query, target_crystal_id, dimension,
                     expected_focus, evaluated_at, recalled, retired_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    uuid.uuid4().hex,
                    week_key,
                    created,
                    "",
                    item["target_crystal_id"],
                    item["dimension"],
                    "",
                    created,
                    1 if hit else 0,
                    created,
                ),
            )
        if generated or not failed:
            _mark_job(con, "weekly_questions", week_key)
    _, tokens_used = _budget(con, budget_key)
    return {
        "ran": True,
        "week_key": week_key,
        "generated": len(generated),
        "evaluated": evaluated,
        "recalled": recalled_n,
        "tokens_used": tokens_used,
        "candidates": len(crystals),
        "insufficient_questions": len(generated) < WEEKLY_QUESTION_MIN,
    }

def run_scheduled_recall_jobs(*, now: datetime | None = None) -> dict[str, Any]:
    moment = utcnow() if now is None else now
    if not in_night_window(moment):
        return {"ran": False, "reason": "outside_night_window"}
    from rogmem import engine

    if engine.foreground_busy():
        return {"ran": False, "reason": "foreground_busy"}
    if not _JOB_LOCK.acquire(blocking=False):
        return {"ran": False, "reason": "already_running"}
    try:
        result: dict[str, Any] = {}
        try:
            result["nightly"] = run_nightly_audit(now=now, force=False)
        except Exception as exc:
            _LOG.warning("nightly recall audit failed", exc_info=True)
            result["nightly"] = {"ran": False, "reason": type(exc).__name__}
        try:
            result["weekly"] = run_weekly_questions(now=now, force=False)
        except Exception as exc:
            _LOG.warning("weekly recall questions failed", exc_info=True)
            result["weekly"] = {"ran": False, "reason": type(exc).__name__}
        return result
    finally:
        _JOB_LOCK.release()


_SCHEDULER_LOCK = threading.Lock()
_LAST_SCHEDULE_CHECK = 0.0


def start_scheduled_recall_jobs() -> bool:
    # Start a separate worker so model calls never block other maintenance tasks.
    global _SCHEDULER, _LAST_SCHEDULE_CHECK
    if not in_night_window():
        return False
    now = time.monotonic()
    if now - _LAST_SCHEDULE_CHECK < 60:
        return False
    if not _SCHEDULER_LOCK.acquire(blocking=False):
        return False
    try:
        if _SCHEDULER is not None and _SCHEDULER.is_alive():
            return False
        _LAST_SCHEDULE_CHECK = now

        def work() -> None:
            try:
                run_scheduled_recall_jobs()
            except Exception:
                _LOG.warning("scheduled recall jobs failed", exc_info=True)
            finally:
                _close_writer_connection()

        _SCHEDULER = threading.Thread(target=work, name="rogmem-recall-audit", daemon=True)
        _SCHEDULER.start()
        return True
    finally:
        _SCHEDULER_LOCK.release()

def query_recall_audit(
    con: sqlite3.Connection,
    *,
    window: str = "7d",
    sample_limit: int = 20,
) -> dict[str, Any]:
    existing = {
        row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?,?,?,?)",
            _TABLES,
        )
    }
    if len(existing) != len(_TABLES):
        return {
            "window": "24h" if window == "24h" else "7d",
            "search_events": 0,
            "audited": 0,
            "verdicts": {"hit_ok": 0, "confirmed_miss": 0, "not_in_memory": 0, "invalid": 0},
            "failure_modes": {mode: {"count": 0, "search_event_ids": []} for mode in sorted(MISS_MODES)},
            "weekly_questions": {"generated": 0, "recalled": 0, "retired": 0},
        }
    hours = 24 if window == "24h" else 24 * 7
    since = _iso(utcnow() - timedelta(hours=hours))
    audits = con.execute(
        """SELECT search_event_id, audited_at, signal_tags, verdict, failure_mode, status
           FROM recall_audits WHERE audited_at >= ? ORDER BY audited_at DESC""",
        (since,),
    ).fetchall()
    verdict_counts = {"hit_ok": 0, "confirmed_miss": 0, "not_in_memory": 0, "invalid": 0}
    clusters: dict[str, dict[str, Any]] = {}
    for mode in sorted(MISS_MODES):
        clusters[mode] = {"count": 0, "search_event_ids": []}
    limit = max(1, min(int(sample_limit), 50))
    for row in audits:
        status = str(row["status"] or "")
        verdict = str(row["verdict"] or "")
        if status == "invalid" or verdict not in VERDICTS:
            verdict_counts["invalid"] += 1
            continue
        verdict_counts[verdict] += 1
        if verdict != "confirmed_miss":
            continue
        mode = str(row["failure_mode"] or "")
        if mode not in clusters:
            continue
        clusters[mode]["count"] += 1
        ids = clusters[mode]["search_event_ids"]
        if len(ids) < limit:
            ids.append(str(row["search_event_id"]))
    events = con.execute(
        "SELECT COUNT(*) AS n FROM search_events WHERE occurred_at >= ?",
        (since,),
    ).fetchone()
    weekly = con.execute(
        """SELECT COUNT(*) AS n,
                  SUM(CASE WHEN recalled=1 THEN 1 ELSE 0 END) AS hit_n,
                  SUM(CASE WHEN retired_at IS NOT NULL THEN 1 ELSE 0 END) AS retired_n
           FROM weekly_live_questions WHERE created_at >= ?""",
        (since,),
    ).fetchone()
    generated = 0
    recalled = 0
    retired = 0
    if weekly is not None and weekly["n"] is not None:
        generated = int(weekly["n"])
    if weekly is not None and weekly["hit_n"] is not None:
        recalled = int(weekly["hit_n"])
    if weekly is not None and weekly["retired_n"] is not None:
        retired = int(weekly["retired_n"])
    event_n = 0
    if events is not None:
        event_n = int(events["n"])
    return {
        "window": "24h" if window == "24h" else "7d",
        "search_events": event_n,
        "audited": len(audits),
        "verdicts": verdict_counts,
        "failure_modes": clusters,
        "weekly_questions": {
            "generated": generated,
            "recalled": recalled,
            "retired": retired,
        },
    }



def _shutdown_at_exit() -> None:
    try:
        shutdown_writer(timeout=3.0)
    except Exception:
        pass


atexit.register(_shutdown_at_exit)
