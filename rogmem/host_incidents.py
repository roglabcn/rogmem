"""Lightweight local black-box incident log, degradation notice, and idempotent hub upload.

Stdlib-only so it ships cleanly inside host_client.whl with zero server dependencies.
Every public function is failure-safe: local logging or upload must never break host operation.
"""

from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

BLACKBOX_NAME = "incidents.jsonl"
MAX_RECORDS = 500
MAX_BYTES = 256 * 1024
_LOCK_WAIT = 1.5
_TOKEN_RE = re.compile(r"(?:Bearer\s+)?rm_[A-Za-z0-9_\-]{8,}", re.IGNORECASE)

VALID_CATEGORIES = frozenset(
    {
        "timeout",
        "auth_failed",
        "http_error",
        "connection_failed",
        "stale_fallback",
        "empty_response",
        "unknown",
    }
)


def blackbox_path(home: Path) -> Path:
    return Path(home) / ".rogmem" / BLACKBOX_NAME


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_url(url: str) -> str:
    """Keep scheme + host[:port] + path; strip userinfo, query, and fragment."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
        if not parts.scheme or not parts.hostname:
            return raw.split("?", 1)[0].split("#", 1)[0][:200]
        host = parts.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
        cleaned = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path or "", "", ""))
        return cleaned[:200]
    except Exception:
        return raw.split("?", 1)[0].split("#", 1)[0][:200]


def sanitize_detail(text: str, limit: int = 200) -> str:
    """Strip bearer tokens and collapse whitespace; never store raw private content."""
    cleaned = _TOKEN_RE.sub("[REDACTED]", str(text or ""))
    flat = " ".join(cleaned.split())
    return flat[:limit]


def classify_error(
    exc: BaseException | None = None,
    *,
    status_code: int | None = None,
) -> tuple[str, str]:
    """Map an exception or HTTP status code to (error_category, error_code)."""
    code = status_code
    if code is None and isinstance(exc, urllib.error.HTTPError):
        code = int(exc.code)
    if code is not None:
        if code in (401, 403):
            return "auth_failed", f"HTTP_{code}"
        return "http_error", f"HTTP_{code}"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout", "TIMEOUT"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "timeout", "TIMEOUT"
        if isinstance(reason, BaseException):
            name = type(reason).__name__[:64]
            if "timeout" in str(reason).lower():
                return "timeout", "TIMEOUT"
            return "connection_failed", name
        text = str(reason or "URLError")
        if "timed out" in text.lower():
            return "timeout", "TIMEOUT"
        return "connection_failed", "URLError"
    if isinstance(exc, OSError):
        if "timed out" in str(exc).lower():
            return "timeout", "TIMEOUT"
        return "connection_failed", type(exc).__name__[:64]
    if exc is not None:
        return "unknown", type(exc).__name__[:64]
    return "unknown", "UNKNOWN"


def stale_age_seconds(cached_at: str, *, now: float | None = None) -> int | None:
    """Compute how many seconds old a cached opening packet is."""
    text = str(cached_at or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_ts = time.time() if now is None else float(now)
        return max(0, int(now_ts - dt.timestamp()))
    except ValueError:
        return None


def format_stale_lag(age_seconds: int | None) -> str:
    if age_seconds is None:
        return "未知时长"
    age = max(0, int(age_seconds))
    if age < 60:
        return "不足 1 分钟"
    if age < 3600:
        return f"约 {age // 60} 分钟"
    if age < 86400:
        return f"约 {age // 3600} 小时"
    return f"约 {age // 86400} 天"


def format_stale_notice(age_seconds: int | None) -> str:
    """Ultra-short degradation notice attached when falling back to local stale bundle."""
    return f"【已降级：中枢没有及时回答，使用本地旧记忆包（落后{format_stale_lag(age_seconds)}）】"


def hub_base_from_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
        if not parts.scheme or not parts.netloc:
            return ""
        path = parts.path or ""
        if path.endswith("/mcp"):
            path = path[:-4]
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path.rstrip("/"), "", ""))
    except Exception:
        return ""


class _FileLock:
    """Best-effort cross-platform file lock with short timeout so logging never blocks hosts."""

    def __init__(self, path: Path, timeout: float = _LOCK_WAIT):
        self.path = path
        self.timeout = timeout
        self.handle = None
        self.held = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.parent / (self.path.name + ".lock")
        deadline = time.monotonic() + self.timeout
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    if self.handle is None:
                        self.handle = lock_path.open("a+b")
                    self.handle.seek(0)
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
                    self.held = True
                    return self
                except OSError:
                    if time.monotonic() >= deadline:
                        if self.handle is not None:
                            self.handle.close()
                            self.handle = None
                        raise TimeoutError(f"blackbox lock busy: {self.path}")
                    time.sleep(0.02)
        else:
            import fcntl

            self.handle = lock_path.open("a+b")
            while True:
                try:
                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.held = True
                    return self
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        self.handle.close()
                        self.handle = None
                        raise TimeoutError(f"blackbox lock busy: {self.path}")
                    time.sleep(0.02)

    def __exit__(self, *args):
        if self.handle is None:
            return
        try:
            if self.held and os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            elif self.held:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self.held = False
            try:
                self.handle.close()
            except OSError:
                pass
            self.handle = None


def _read_lines(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows: list[dict] = []
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and str(item.get("event_id") or "").strip():
            rows.append(item)
    return rows


def _trim_rows(rows: list[dict], *, max_records: int, max_bytes: int) -> list[dict]:
    kept = rows[-max(1, int(max_records)) :] if len(rows) > max_records else list(rows)
    encoded = [(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8") for item in kept]
    total = sum(len(chunk) for chunk in encoded)
    start = 0
    while total > max_bytes and start < len(kept) - 1:
        total -= len(encoded[start])
        start += 1
    return kept[start:]


def _write_atomic(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.unlink(missing_ok=True)
        return
    temp = path.parent / f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    payload = "".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n" for item in rows)
    temp.write_text(payload, encoding="utf-8")
    try:
        os.replace(temp, path)
    except OSError:
        temp.unlink(missing_ok=True)
        raise


def read_incidents(home: Path) -> list[dict]:
    """Read pending local black-box incident records safely."""
    try:
        return _read_lines(blackbox_path(home))
    except Exception:
        return []


def record_incident(
    home: Path,
    *,
    host_name: str,
    error_category: str,
    error_code: str = "",
    device_id: str = "",
    plugin_version: str = "",
    target_url: str = "",
    stale_age: int | None = None,
    detail: str = "",
    event_id: str = "",
    occurred_at: str = "",
    max_records: int = MAX_RECORDS,
    max_bytes: int = MAX_BYTES,
) -> dict | None:
    """Append one structured incident to ~/.rogmem/incidents.jsonl with size/count cap.

    Never raises: any disk or permission error returns None silently.
    """
    try:
        cat = str(error_category or "unknown").strip().lower()
        if cat not in VALID_CATEGORIES:
            cat = "unknown"
        event = {
            "event_id": (str(event_id).strip()[:64] or uuid.uuid4().hex[:24]),
            "occurred_at": (str(occurred_at).strip()[:40] or utcnow()),
            "device_id": str(device_id or "").strip()[:128],
            "host_name": str(host_name or "").strip()[:64],
            "plugin_version": str(plugin_version or "").strip()[:64],
            "target_url": sanitize_url(target_url),
            "error_category": cat,
            "error_code": str(error_code or "").strip()[:64],
            "stale_age_seconds": None if stale_age is None else max(0, int(stale_age)),
            "detail": sanitize_detail(detail),
        }
        path = blackbox_path(home)
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        line_bytes = len(line.encode("utf-8"))
        with _FileLock(path):
            need_trim = False
            if path.is_file():
                try:
                    if path.stat().st_size + line_bytes > max_bytes:
                        need_trim = True
                except OSError:
                    need_trim = True
            if not need_trim:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line)
                    fh.flush()
                # Also enforce count cap lazily when file size is large enough to possibly exceed max_records
                rows = _read_lines(path)
                if len(rows) > max_records:
                    _write_atomic(path, _trim_rows(rows, max_records=max_records, max_bytes=max_bytes))
            else:
                rows = _read_lines(path)
                rows.append(event)
                _write_atomic(path, _trim_rows(rows, max_records=max_records, max_bytes=max_bytes))
        return event
    except Exception:
        return None


def upload_pending(
    home: Path,
    *,
    url: str,
    token: str,
    device: str = "",
    timeout: float = 2.0,
    batch_size: int = 50,
    opener=None,
) -> int:
    """Idempotently batch-upload pending local black-box records to POST /host/incidents.

    Only prunes records whose event_id is explicitly acknowledged by the hub.
    Never raises.
    """
    try:
        base = hub_base_from_url(url)
        tok = str(token or "").strip()
        if not base or not tok.startswith("rm_"):
            return 0
        path = blackbox_path(home)
        if not path.is_file():
            return 0
        with _FileLock(path):
            rows = _read_lines(path)
        if not rows:
            return 0
        batch = rows[: max(1, int(batch_size))]
        payload = json.dumps({"events": batch}, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {tok}",
        }
        if str(device or "").strip():
            headers["X-Rogmem-Device"] = str(device).strip()
        req = urllib.request.Request(
            base.rstrip("/") + "/host/incidents",
            data=payload,
            headers=headers,
            method="POST",
        )
        http_opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with http_opener.open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if not isinstance(body, dict) or not body.get("ok"):
            return 0
        accepted = {str(eid) for eid in (body.get("accepted_ids") or []) if str(eid).strip()}
        if not accepted:
            return 0
        with _FileLock(path):
            current = _read_lines(path)
            remaining = [row for row in current if str(row.get("event_id") or "") not in accepted]
            _write_atomic(path, remaining)
        return len(accepted)
    except Exception:
        return 0


def find_any_bearer(home: Path) -> tuple[str, str, str]:
    """Find any enrolled host bearer on this machine for same-machine piggyback upload."""
    try:
        from rogmem.host_hook import _PROGRAMS, _endpoint
    except Exception:
        return "", "", ""
    for program in _PROGRAMS:
        try:
            url, token, device = _endpoint(Path(home), program)
        except Exception:
            continue
        if url and token.startswith("rm_"):
            return url, token, device
    return "", "", ""


def piggyback_upload(home: Path, *, timeout: float = 2.0, batch_size: int = 50, opener=None) -> int:
    """Piggyback upload using any enrolled host credentials on the same machine."""
    try:
        if not blackbox_path(home).is_file():
            return 0
        url, token, device = find_any_bearer(home)
        if not url or not token:
            return 0
        return upload_pending(
            home,
            url=url,
            token=token,
            device=device,
            timeout=timeout,
            batch_size=batch_size,
            opener=opener,
        )
    except Exception:
        return 0
