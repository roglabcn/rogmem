#!/usr/bin/env python3
"""One host hook for every supported host, including DSH via its plugin.

Fail open. A missing hub, a slow call, or a bad payload still lets the agent continue.
The script uses only the standard library so the installed copy does not need this repo.
Bytes another program wrote are UTF-8. The ANSI code page is not an encoding of those bytes.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

PACKET_MARK = "【rogmem 历史包】"
PLUGIN_HEADER = "X-Rogmem-Plugin"
CLOUD_RELAY_URL = "https://mcp.roglab.cn/mcp"
LOCAL_RELAY_URL = "http://127.0.0.1:18780/mcp"


def _plugin_version_at(home: Path) -> str:
    global _HOME_FOR_VERSION
    _HOME_FOR_VERSION = home
    return _plugin_version()


def _plugin_version() -> str:
    """The plugin this hook belongs to, from the manifest the installer wrote next to it.

    The hook is copied into each host's own directory and cannot import the package, so the
    installer leaves the version in ~/.rogmem/plugin.json and the hook reads it from there.
    """
    try:
        home = _HOME_FOR_VERSION or Path.home()
        data = json.loads((home / ".rogmem" / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("version") or "").strip() if isinstance(data, dict) else ""


_HOME_FOR_VERSION: Path | None = None

_QUIET_SECONDS = 600
_TIMEOUT = 2
# A read answers inside the host's hook deadline. A turn upload embeds the turn
# on the hub and takes seconds, so the one the hook makes inline is short and
# best-effort; the resident channel has no host deadline and waits for the hub.
_INLINE_UPLOAD_TIMEOUT = 2
_DRAIN_UPLOAD_TIMEOUT = 30
_FLUSH_LIMIT = 20

# The packet is a once-per-session bootstrap. A later user turn carries no packet,
# so the standing order is repeated in front of the agent as one short line.
# The policy is owned by rogmem.host_rules.rule_body; this short copy exists only because
# the installed hook cannot import the repo. Keep it trigger-only and stable.
_USER_TURN_EVENTS = {"beforeSubmitPrompt", "UserPromptSubmit", "pre_llm_call"}
_REMINDER = (
    "【rogmem 提示】涉及本人的约定/偏好，或本项目的现状、历史决策时："
    "速写没写、写在状态截点之后、或你只是大概记得，就先 search 核对再答，宁查勿猜。"
)


def stable_seq(session_id: str, role: str, text: str) -> int:
    digest = hashlib.sha256(f"{session_id}\n{role}\n{text}".encode()).digest()
    return int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF


_PROGRAMS = {"Cursor", "Trae", "Hermes", "Codex", "WorkBuddy", "CodeBuddy", "DSH"}


def program_of(script: Path, explicit: str = "") -> str:
    named = (explicit or "").strip()
    if named in _PROGRAMS:
        return named
    parts = set(script.resolve().parts)
    if ".cursor" in parts:
        return "Cursor"
    if ".trae" in parts:
        return "Trae"
    if ".hermes" in parts:
        return "Hermes"
    if ".codex" in parts:
        return "Codex"
    if ".workbuddy" in parts:
        return "WorkBuddy"
    if ".codebuddy" in parts:
        return "CodeBuddy"
    if ".dsh" in parts:
        return "DSH"
    if _hermes_local_hook(script):
        return "Hermes"
    return ""


def _hermes_local_hook(script: Path) -> bool:
    """Hermes on Windows lives in %LOCALAPPDATA%\\hermes, which has no dotfile name to recognise."""
    resolved = script.resolve()
    return resolved.parent.name == "agent-hooks" and resolved.parent.parent.name.lower() == "hermes"


def home_of(script: Path) -> Path:
    resolved = script.resolve()
    parts = resolved.parts
    for name in (".cursor", ".trae", ".hermes", ".codex", ".workbuddy", ".codebuddy", ".dsh"):
        if name in parts:
            return Path(*parts[: parts.index(name)])
    if _hermes_local_hook(script):
        return Path.home()
    return resolved.parents[2]


def _event_name(payload: dict) -> str:
    return str(payload.get("hook_event_name") or payload.get("event") or "").strip()


def _session_id(payload: dict) -> str:
    extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
    for key in ("session_id", "conversation_id", "sessionId"):
        value = str(payload.get(key) or extra.get(key) or "").strip()
        if value:
            return value
    return "session"


def _first_turn(payload: dict) -> bool:
    extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
    if "is_first_turn" in extra:
        return bool(extra.get("is_first_turn"))
    return True


def _text_from_content(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [_text_from_content(item) for item in value]
        return "\n".join(part for part in parts if part).strip()
    if isinstance(value, dict):
        return _text_from_content(value.get("text") or value.get("content") or "")
    return ""


def _assistant_from_transcript(path: str) -> str:
    """Final reply when a host's stop event points at a transcript instead of the text."""
    file = Path(path) if path else None
    if file is None or not file.is_file():
        return ""
    try:
        size = file.stat().st_size
        with file.open("rb") as handle:
            handle.seek(max(0, size - 256_000))
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = raw.splitlines()
    if size > 256_000 and lines:
        lines = lines[1:]
    for line in reversed(lines[-200:]):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
        if not isinstance(payload, dict):
            continue
        kind = str(payload.get("type") or "")
        if kind == "task_complete":
            text = str(payload.get("last_agent_message") or "").strip()
            if text:
                return text
        if kind == "agent_message":
            text = str(payload.get("message") or "").strip()
            if text:
                return text
        role = str(payload.get("role") or obj.get("type") or "")
        if role == "assistant":
            text = _text_from_content(payload.get("content") or payload.get("message") or payload.get("text"))
            if text:
                return text
    return ""


def _visible_turns(payload: dict, program: str) -> list[tuple[str, str]]:
    event = _event_name(payload)
    extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
    found: list[tuple[str, str]] = []
    if event in {"beforeSubmitPrompt", "UserPromptSubmit"}:
        text = str(payload.get("prompt") or payload.get("text") or extra.get("user_message") or "").strip()
        if text:
            found.append(("user", text))
    elif event in {"afterAgentResponse", "stop", "Stop"}:
        text = str(
            payload.get("text")
            or payload.get("response")
            or payload.get("last_assistant_message")
            or extra.get("assistant_response")
            or ""
        ).strip()
        if not text:
            text = _assistant_from_transcript(str(payload.get("transcript_path") or ""))
        if text:
            found.append(("assistant", text))
    elif event == "post_llm_call":
        user = str(extra.get("user_message") or payload.get("user_message") or "").strip()
        assistant = str(extra.get("assistant_response") or payload.get("assistant_response") or "").strip()
        if user:
            found.append(("user", user))
        if assistant:
            found.append(("assistant", assistant))
    return found


def _device_id(home: Path) -> str:
    try:
        return (home / ".rogmem" / "device_id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _mcp_endpoint(path: Path, home: Path) -> tuple[str, str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "", "", ""
    server = (data.get("mcpServers") or {}).get("rogmem") if isinstance(data, dict) else None
    if not isinstance(server, dict):
        return "", "", ""
    headers = server.get("headers") if isinstance(server.get("headers"), dict) else {}
    auth = str(headers.get("Authorization") or "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    device = str(headers.get("X-Rogmem-Device") or "").strip() or _device_id(home)
    return str(server.get("url") or "").strip(), token, device


def _toml_value(text: str, key: str) -> str:
    match = re.search(rf'(?m)^{re.escape(key)}\s*=\s*"([^"]*)"', text)
    return match.group(1).strip() if match else ""


def _toml_rogmem(path: Path, home: Path) -> tuple[str, str, str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return "", "", ""
    start = next((i for i, line in enumerate(lines) if line.strip() == "[mcp_servers.rogmem]"), None)
    if start is None:
        return "", "", ""
    block = []
    for line in lines[start + 1 :]:
        if line.startswith("["):
            break
        block.append(line)
    body = "\n".join(block)
    return _toml_value(body, "url"), _toml_value(body, "bearer_token"), _device_id(home)


def _trae_mcp_path(home: Path) -> Path:
    """Trae keeps user-level MCP in its VS Code-style User dir, not in ~/.trae."""
    if sys.platform.startswith("win"):
        base = home / "AppData" / "Roaming" / "Trae"
    elif sys.platform.startswith("linux"):
        base = home / ".config" / "Trae"
    else:
        base = home / "Library" / "Application Support" / "Trae"
    return base / "User" / "mcp.json"


def _hermes_config(home: Path) -> Path:
    """Hermes keeps its home under %LOCALAPPDATA% on Windows, not in the dotfile dir."""
    dot = home / ".hermes" / "config.yaml"
    if os.name == "nt" and home == Path.home():
        local = os.environ.get("LOCALAPPDATA", "").strip()
        if local:
            candidate = Path(local) / "hermes" / "config.yaml"
            if candidate.exists():
                return candidate
    return dot


def _endpoint(home: Path, program: str) -> tuple[str, str, str]:
    if program == "Cursor":
        return _mcp_endpoint(home / ".cursor" / "mcp.json", home)
    if program == "Trae":
        return _mcp_endpoint(_trae_mcp_path(home), home)
    if program == "WorkBuddy":
        return _mcp_endpoint(home / ".workbuddy" / "mcp.json", home)
    if program == "CodeBuddy":
        return _mcp_endpoint(home / ".codebuddy" / "mcp.json", home)
    if program == "DSH":
        path = home / ".rogmem" / "hosts" / "DSH.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return "", "", ""
        if not isinstance(data, dict):
            return "", "", ""
        device = str(data.get("device") or "").strip() or _device_id(home)
        return str(data.get("url") or "").strip(), str(data.get("token") or "").strip(), device
    if program == "Codex":
        return _toml_rogmem(home / ".codex" / "config.toml", home)
    path = _hermes_config(home)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "", "", ""
    block = _yaml_block(text, "rogmem")
    url = _yaml_value(block, "url")
    token = _yaml_value(block, "bearer_token")
    device = ""
    match = re.search(r"X-Rogmem-Device:[ \t]*(\S+)", block)
    if match:
        device = match.group(1).strip().strip('"')
    return url, token, device or _device_id(home)


def _fallback_url(home: Path, program: str, primary_url: str) -> str:
    """Preserved local relay URL for fallback when cloud relay is unavailable. Never mutates config."""
    candidate = ""
    if program in {"Cursor", "Trae", "WorkBuddy", "CodeBuddy"}:
        path = (
            _trae_mcp_path(home)
            if program == "Trae"
            else home / f".{program.lower()}" / "mcp.json"
        )
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            server = (data.get("mcpServers") or {}).get("rogmem") if isinstance(data, dict) else None
            if isinstance(server, dict):
                candidate = str(server.get("fallback_url") or "").strip()
        except (OSError, json.JSONDecodeError):
            candidate = ""
    elif program == "DSH":
        try:
            data = json.loads((home / ".rogmem" / "hosts" / "DSH.json").read_text(encoding="utf-8"))
            if isinstance(data, dict):
                candidate = str(data.get("fallback_url") or "").strip()
        except (OSError, json.JSONDecodeError):
            candidate = ""
    elif program == "Codex":
        try:
            lines = (home / ".codex" / "config.toml").read_text(encoding="utf-8").splitlines()
            start = next((i for i, line in enumerate(lines) if line.strip() == "[mcp_servers.rogmem]"), None)
            if start is not None:
                for line in lines[start + 1 :]:
                    if line.startswith("["):
                        break
                    stripped = line.strip()
                    if stripped.startswith("# fallback_url") and "=" in stripped:
                        candidate = stripped.split("=", 1)[1].strip().strip("\"'")
                        break
                    if stripped.startswith("fallback_url") and "=" in stripped:
                        candidate = stripped.split("=", 1)[1].strip().strip("\"'")
                        break
        except OSError:
            candidate = ""
    else:
        try:
            text = _hermes_config(home).read_text(encoding="utf-8")
            block = _yaml_block(text, "rogmem")
            candidate = _yaml_value(block, "fallback_url")
        except OSError:
            candidate = ""
    if not candidate:
        try:
            state = json.loads((home / ".rogmem" / "relay.json").read_text(encoding="utf-8"))
            if isinstance(state, dict):
                candidate = str(state.get("local_relay") or "").strip()
        except (OSError, ValueError):
            candidate = ""
    if not candidate and primary_url.rstrip("/").lower() == CLOUD_RELAY_URL:
        candidate = LOCAL_RELAY_URL
    if candidate and candidate.rstrip("/") == primary_url.rstrip("/"):
        return ""
    return candidate


def _local_hub_url(home: Path, program: str, primary_url: str) -> str:
    """Non-MCP hub routes (/skills, /host/incidents) use the local door when primary is cloud relay."""
    if primary_url.rstrip("/").lower() == CLOUD_RELAY_URL:
        return _fallback_url(home, program, primary_url) or LOCAL_RELAY_URL
    return primary_url


def _is_auth_error(exc: Exception) -> bool:
    from urllib.error import HTTPError

    if isinstance(exc, HTTPError) and exc.code in (401, 403):
        return True
    cause = getattr(exc, "__cause__", None)
    return isinstance(cause, HTTPError) and cause.code in (401, 403)


def _mcp_with_fallback(
    home: Path,
    program: str,
    url: str,
    token: str,
    device: str,
    name: str,
    arguments: dict,
    timeout: float | None = None,
) -> dict:
    try:
        return _mcp(url, token, device, name, arguments, timeout)
    except Exception as exc:
        if _is_auth_error(exc):
            raise
        fallback = _fallback_url(home, program, url)
        if not fallback:
            raise
        try:
            return _mcp(fallback, token, device, name, arguments, timeout)
        except Exception:
            raise exc


def _enrolled(home: Path, program: str) -> bool:
    """True when this host is pointed at a hub and holds its key. An unenrolled host says nothing."""
    url, token, _device = _endpoint(home, program)
    return bool(url and token.startswith("rm_"))


def _yaml_block(text: str, name: str) -> str:
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == f"{name}:"), None)
    if start is None:
        return ""
    base = len(lines[start]) - len(lines[start].lstrip())
    picked = []
    for line in lines[start + 1 :]:
        if line.strip() and (len(line) - len(line.lstrip())) <= base:
            break
        picked.append(line)
    return "\n".join(picked)


def _yaml_value(text: str, key: str) -> str:
    match = re.search(rf"(?m)^[ \t]+{re.escape(key)}:[ \t]*(\S+)", text)
    if not match:
        return ""
    return match.group(1).strip().strip('"')


def _decode_rpc(raw: str) -> dict:
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("{") or text.startswith("["):
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError:
            loaded = None
        return loaded if isinstance(loaded, dict) else {}
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            loaded = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(loaded, dict) and ("result" in loaded or "error" in loaded):
            return loaded
    return {}


def _outside_text(data: bytes) -> str:
    """Bytes another program wrote. UTF-8, including a leading BOM. Not the ANSI code page."""
    return data.decode("utf-8-sig")


def _outside_bytes(text: str) -> bytes:
    return text.encode("utf-8")


def _post_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    data = _outside_bytes(json.dumps(payload, ensure_ascii=False))
    request = Request(url, data=data, headers=headers, method="POST")
    with urlopen(request, timeout=timeout) as resp:
        raw = _outside_text(resp.read())
    return _decode_rpc(raw)


def _tool_text(payload: dict) -> str:
    result = payload.get("result") if isinstance(payload, dict) else None
    content = result.get("content") if isinstance(result, dict) else None
    if isinstance(content, list):
        parts = [str(item.get("text") or "") for item in content if isinstance(item, dict)]
        text = "\n".join(part for part in parts if part).strip()
        if text:
            return text
    if isinstance(result, str):
        return result.strip()
    return ""


def _mcp(url: str, token: str, device: str, name: str, arguments: dict, timeout: float | None = None) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if device:
        headers["X-Rogmem-Device"] = device
    plugin = _plugin_version()
    if plugin:
        headers[PLUGIN_HEADER] = plugin
    return _post_json(
        url,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers,
        _TIMEOUT if timeout is None else timeout,
    )


def _directories(payload: dict) -> list[str]:
    """Directories the host names as where this session is working."""
    found: list[str] = []

    def take(value) -> None:
        if isinstance(value, str) and value.strip():
            text = value.strip()
            if text not in found:
                found.append(text)
        elif isinstance(value, list):
            for item in value:
                take(item)

    extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
    for source in (payload, extra):
        for key in ("cwd", "workspace_root", "workspace_roots"):
            take(source.get(key))
    return found


def _remote_from_dir(directory: str) -> str:
    """The remote of a checkout. A path that is not a repository is not a project."""
    if not directory or not Path(directory).is_dir():
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", directory, "remote", "get-url", "origin"],
            capture_output=True,
            timeout=1,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    try:
        remote = _outside_text(proc.stdout or b"").strip()
    except UnicodeError:
        return ""
    if "://" in remote:
        scheme, rest = remote.split("://", 1)
        if "@" in rest:
            rest = rest.split("@", 1)[1]
        return f"{scheme}://{rest}".rstrip("/")
    if remote.startswith("git@"):
        return remote
    return ""


def _remote_project(payload: dict) -> str:
    for directory in _directories(payload):
        remote = _remote_from_dir(directory)
        if remote:
            return remote
    return ""


def _session_project(home: Path, program: str, session_id: str, payload: dict) -> str:
    """One repository for the session. A later event reuses it when the host omits the directory."""
    found = _remote_project(payload)
    path = _marker(home, program, session_id, "project")
    if found:
        _remember(path, found + "\n")
        return found
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _core_text(home: Path, program: str, project: str = "") -> str:
    url, token, device = _endpoint(home, program)
    if not url or not token.startswith("rm_"):
        return ""
    arguments = {}
    if project:
        arguments["project"] = project
    body = _mcp_with_fallback(home, program, url, token, device, "core", arguments)
    return _tool_text(body)


def _marker(home: Path, program: str, session_id: str, kind: str) -> Path:
    return home / ".rogmem" / "hook-core" / f"{program}-{session_id}.{kind}"


def _remember(path: Path, text: str) -> None:
    """Local bookkeeping is best-effort. A state dir the host refuses must not cost the packet."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError:
        return


def _quiet(path: Path) -> bool:
    try:
        return time.time() - path.stat().st_mtime < _QUIET_SECONDS
    except OSError:
        return False


def _outbox(home: Path) -> Path:
    return home / ".rogmem" / "outbox.jsonl"


def _turn(program: str, session_id: str, role: str, text: str, project: str = "") -> dict:
    seq = stable_seq(session_id, role, text)
    item = {
        "program": program,
        "session_id": session_id,
        "turn_id": f"{session_id}:{seq}",
        "seq": seq,
        "role": role,
        "text": text,
        "event_at": datetime.now(timezone.utc).isoformat(),
        "event_basis": "utterance",
    }
    if project:
        item["project"] = project
    return item


def _read_outbox(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and item.get("text"):
            rows.append(item)
    return rows


def _write_outbox(path: Path, rows: list[dict]) -> None:
    """Replace the whole file in one step. A reader sees the old list or the new one, never half."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.unlink(missing_ok=True)
        return
    temp = path.parent / f"{path.name}.{os.getpid()}.tmp"
    temp.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in rows), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            # Windows refuses a replace while another process has the target open.
            time.sleep(0.05 * (attempt + 1))
    temp.unlink(missing_ok=True)
    raise PermissionError(f"outbox busy: {path}")


def _append_outbox(path: Path, rows: list[dict]) -> None:
    """A new turn is one appended line. Rewriting the whole file per turn is what made writers queue."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in rows)
    try:
        with path.open("rb") as tail:
            tail.seek(-1, os.SEEK_END)
            if tail.read(1) != b"\n":
                # A writer that died mid-line must not swallow the next turn into its fragment.
                data = "\n" + data
    except OSError:
        pass
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(data)
        handle.flush()


_LOCK_WAIT = 10.0


class _OutboxLock:
    """One writer at a time on every platform. The hook and the channel both drain the same file.

    A platform without a lock primitive is not a reason to skip the lock: the hook runs once per
    host event, several hosts fire at once, and an unlocked read-modify-write drops their turns.
    """

    def __init__(self, path: Path):
        self.path = path
        self.handle = None
        self.held = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.parent / (self.path.name + ".lock")
        if os.name == "nt":
            import msvcrt

            # Opening can be refused for a moment too (a scanner holding the file), so the
            # open and the byte lock share one deadline.
            deadline = time.monotonic() + _LOCK_WAIT
            while True:
                try:
                    if self.handle is None:
                        self.handle = lock_path.open("a+b")
                    self.handle.seek(0)
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
                    self.held = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        if self.handle is not None:
                            self.handle.close()
                            self.handle = None
                        raise TimeoutError(f"outbox lock busy: {self.path}")
                    time.sleep(0.02)
        else:
            self.handle = lock_path.open("a+b")
            import fcntl

            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
            self.held = True
        return self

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
            self.handle.close()
            self.handle = None


def _turn_key(item: dict) -> str:
    turn_id = str(item.get("turn_id") or "").strip()
    if turn_id:
        return turn_id
    return f"{item.get('session_id')}:{item.get('seq')}:{item.get('role')}"


def _submit_ok(payload: dict) -> bool:
    text = _tool_text(payload)
    if not text:
        return False
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    return bool(isinstance(data, dict) and data.get("ok"))


def _flush(home: Path, program: str, rows: list[dict], timeout: float = _DRAIN_UPLOAD_TIMEOUT) -> list[dict]:
    """Hand turns through the same MCP door as core. The admin door does not take a host key."""
    url, token, device = _endpoint(home, program)
    if not url or not token.startswith("rm_"):
        return rows
    pending = list(rows)
    sent = 0
    while pending and sent < _FLUSH_LIMIT:
        turn = pending[0]
        role = "assistant" if turn.get("role") == "assistant" else "user"
        arguments = {
            "session_id": str(turn.get("session_id") or ""),
            "turn_id": str(turn.get("turn_id") or ""),
            "seq": int(turn.get("seq") or 0),
            "role": role,
            "text": str(turn.get("text") or ""),
            "event_at": str(turn.get("event_at") or ""),
            "event_basis": str(turn.get("event_basis") or ""),
        }
        project = str(turn.get("project") or "")
        if project:
            arguments["project"] = project
        try:
            ok = _submit_ok(_mcp_with_fallback(home, program, url, token, device, "submit_turn", arguments, timeout))
        except Exception as exc:
            try:
                incidents = _host_incidents()
                classify_error = incidents.classify_error
                record_incident = incidents.record_incident

                cat, code = classify_error(exc)
                record_incident(
                    home,
                    host_name=program,
                    error_category=cat,
                    error_code=code,
                    device_id=device,
                    plugin_version=_plugin_version_at(home),
                    target_url=url,
                    detail=f"submit_turn: {exc}",
                )
            except Exception:
                pass
            return pending
        if not ok:
            return pending
        pending = pending[1:]
        sent += 1
    return pending


def drain_outbox(home: Path, timeout: float = _DRAIN_UPLOAD_TIMEOUT) -> int:
    """Hand the local gap to the hub. A turn stays here until the hub accepts it."""
    path = _outbox(home)
    with _OutboxLock(path):
        rows = _read_outbox(path)
    if not rows:
        return 0
    sent: set[str] = set()
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(str(row.get("program") or ""), []).append(row)
    for program, items in grouped.items():
        if program not in _PROGRAMS:
            continue
        try:
            left = _flush(home, program, items, timeout)
        except Exception:
            continue
        pending = {_turn_key(item) for item in left}
        for item in items:
            key = _turn_key(item)
            if key and key not in pending:
                sent.add(key)
    if not sent:
        return 0
    with _OutboxLock(path):
        current = _read_outbox(path)
        _write_outbox(path, [row for row in current if _turn_key(row) not in sent])
    try:
        _host_incidents().piggyback_upload(home, timeout=min(float(timeout), 2.0))
    except Exception:
        pass
    return len(sent)


def _capture(home: Path, program: str, payload: dict, project: str = "", *, drain: bool = True) -> None:
    session_id = _session_id(payload)
    fresh = [
        _turn(program, session_id, role, text, project)
        for role, text in _visible_turns(payload, program)
    ]
    path = _outbox(home)
    if fresh:
        with _OutboxLock(path):
            _append_outbox(path, fresh)
    if not drain:
        return
    try:
        drain_outbox(home, _INLINE_UPLOAD_TIMEOUT)
    except Exception:
        return


def _context_response(event: str, packet: str) -> dict:
    """One host event has one context field. A second field is a second copy or a drop."""
    if event == "pre_llm_call":
        return {"context": packet}
    if event in {"SessionStart", "UserPromptSubmit"}:
        return {"hookSpecificOutput": {"additionalContext": packet}}
    return {"additional_context": packet}


PROBE_EVENT = "rogmem_probe"
# A packet that once loaded is the same packet a minute later. When the hub is slow at the
# moment a session opens, the last good copy is better than an empty session.
_CACHE_MAX_AGE = 7 * 24 * 3600
_CLAIM_STALE = 30


def _cache_path(home: Path, program: str, project: str) -> Path:
    key = hashlib.sha256(f"{program}\n{project}".encode()).hexdigest()[:16]
    return home / ".rogmem" / "core-cache" / f"{program}-{key}.json"


def _save_packet(home: Path, program: str, project: str, text: str) -> None:
    path = _cache_path(home, program, project)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.parent / f"{path.name}.{os.getpid()}.tmp"
        temp.write_text(
            json.dumps({"at": datetime.now(timezone.utc).isoformat(), "text": text}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(temp, path)
    except OSError:
        return


def _cached_packet(home: Path, program: str, project: str) -> tuple[str, str]:
    path = _cache_path(home, program, project)
    try:
        if time.time() - path.stat().st_mtime > _CACHE_MAX_AGE:
            return "", ""
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    return str(data.get("at") or ""), str(data.get("text") or "")


def _claim(path: Path) -> bool:
    """One opening fetch per session. A host that fires the same event twice gets one packet.

    The claim is a timestamp, not a lock that must be removed: the ok/down markers decide the
    rest of the session, and a claim older than a fetch can take is simply taken again.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        # A state dir the host refuses must not cost the packet.
        return True
    try:
        os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        try:
            if time.time() - path.stat().st_mtime < _CLAIM_STALE:
                return False
            os.utime(path, None)
            return True
        except OSError:
            return False
    except OSError:
        return True


def _note_run(home: Path, program: str, event: str, outcome: str) -> None:
    """The last time this host really ran the hook. A config that never runs leaves this stale."""
    _remember(
        home / ".rogmem" / "hook-core" / f"last-{program}.json",
        json.dumps(
            {
                "event": event,
                "outcome": outcome,
                "at": datetime.now(timezone.utc).isoformat(),
                "python": sys.executable,
            },
            ensure_ascii=False,
        )
        + "\n",
    )


def _reveal_plugin(script: Path) -> None:
    """The installed hook is named rogmem.py. That name must not hide the plugin.

    Running the file puts its directory first on the module path. An import of
    ``rogmem`` then finds the hook itself, and the skill library never loads.
    """
    try:
        if Path(sys.argv[0]).resolve() != script.resolve():
            return
        parent = script.resolve().parent
    except OSError:
        return
    sys.path[:] = [entry for entry in sys.path if not entry or Path(entry).resolve() != parent]
    loaded = sys.modules.get("rogmem")
    loaded_file = str(getattr(loaded, "__file__", "") or "")
    if loaded_file:
        try:
            if Path(loaded_file).resolve() == script.resolve():
                del sys.modules["rogmem"]
        except OSError:
            return


def _host_incidents():
    """Import the black-box module even when this hook runs as the installed rogmem.py."""
    _reveal_plugin(Path(__file__).resolve())
    import importlib

    return importlib.import_module("rogmem.host_incidents")


def _skill_hint(home: Path, program: str, need: str) -> tuple[str, list]:
    """Align the shared library for this turn. Failure leaves the agent on local skills."""
    try:
        _reveal_plugin(Path(__file__).resolve())
        from rogmem.skill_hub import prepare
    except Exception:
        try:
            (Path(home) / ".rogmem" / "skills").mkdir(parents=True, exist_ok=True)
        except OSError:
            return "", []
        return "", []
    url, token, device = "", "", ""
    try:
        url, token, device = _endpoint(home, program)
    except Exception:
        url = token = device = ""
    try:
        hub_url = _local_hub_url(home, program, url) if url else ""
        return prepare(Path(home), need=need, base_url=hub_url, token=token, device=device, timeout=0.8)
    except Exception:
        return "", []


def _plugin_notice(text: str) -> str:
    """The hub's verdict on this plugin, when it says the plugin is behind."""
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    verdict = data.get("plugin") if isinstance(data, dict) else None
    if not isinstance(verdict, dict) or verdict.get("status") == "current":
        return ""
    return str(verdict.get("notice") or "").strip()


def _opening_packet(home: Path, program: str, session_id: str, project: str) -> tuple[str, str]:
    ok_mark = _marker(home, program, session_id, "ok")
    down_mark = _marker(home, program, session_id, "down")
    if ok_mark.is_file() or _quiet(down_mark):
        return "", "skip"
    claim = _marker(home, program, session_id, "claim")
    if not _claim(claim):
        return "", "skip"
    core_exc: Exception | None = None
    try:
        text = _core_text(home, program, project)
    except Exception as exc:
        core_exc = exc
        text = ""
    if text:
        _save_packet(home, program, project, text)
        _remember(ok_mark, "ok\n")
        notice = _plugin_notice(text)
        _remember(home / ".rogmem" / "hook-core" / "plugin-verdict.txt", (notice or "current") + "\n")
        try:
            incidents = _host_incidents()

            if incidents.blackbox_path(home).is_file():
                u, tok, dev = _endpoint(home, program)
                incidents.upload_pending(home, url=_local_hub_url(home, program, u), token=tok, device=dev, timeout=1.0)
        except Exception:
            pass
        head = f"{PACKET_MARK}\n【rogmem 插件】{notice}\n" if notice else f"{PACKET_MARK}\n"
        return f"{head}{text}", "packet"
    enrolled = _enrolled(home, program)
    # Decide this without importing the plugin: revoked keys must not receive
    # cached memory even when the black-box module cannot be loaded.
    auth_code = 0
    if core_exc is not None:
        from urllib.error import HTTPError

        if isinstance(core_exc, HTTPError) and core_exc.code in (401, 403):
            auth_code = int(core_exc.code)
        elif isinstance(core_exc.__cause__, HTTPError) and core_exc.__cause__.code in (401, 403):
            auth_code = int(core_exc.__cause__.code)
    if auth_code:
        try:
            if enrolled:
                u, _tok, dev = _endpoint(home, program)
                _host_incidents().record_incident(
                    home,
                    host_name=program,
                    error_category="auth_failed",
                    error_code=f"HTTP_{auth_code}",
                    device_id=dev,
                    plugin_version=_plugin_version_at(home),
                    target_url=u,
                    detail=f"core: HTTP_{auth_code}",
                )
        except Exception:
            pass
        _remember(down_mark, "down\n")
        return "", "down"
    # A host whose key was taken away gets nothing from the cache either.
    at, cached = _cached_packet(home, program, project) if enrolled else ("", "")
    auth_denied = False
    if enrolled:
        try:
            incidents = _host_incidents()
            classify_error = incidents.classify_error
            format_stale_notice = incidents.format_stale_notice
            record_incident = incidents.record_incident
            stale_age_seconds = incidents.stale_age_seconds

            u, _tok, dev = _endpoint(home, program)
            pver = _plugin_version_at(home)
            if core_exc is not None:
                cause_cat, err_code = classify_error(core_exc)
            else:
                cause_cat, err_code = "empty_response", "EMPTY_CORE"
            if cause_cat == "auth_failed":
                auth_denied = True
                record_incident(
                    home,
                    host_name=program,
                    error_category="auth_failed",
                    error_code=err_code,
                    device_id=dev,
                    plugin_version=pver,
                    target_url=u,
                    detail=f"core: {err_code}",
                )
                _remember(down_mark, "down\n")
                return "", "down"
            if cached:
                age = stale_age_seconds(at)
                record_incident(
                    home,
                    host_name=program,
                    error_category="stale_fallback",
                    error_code=err_code,
                    device_id=dev,
                    plugin_version=pver,
                    target_url=u,
                    stale_age=age,
                    detail=f"cause={cause_cat}",
                )
                _remember(ok_mark, "cache\n")
                note = format_stale_notice(age)
                return f"{PACKET_MARK}\n{note}\n{cached}", "cache"
            record_incident(
                home,
                host_name=program,
                error_category=cause_cat,
                error_code=err_code,
                device_id=dev,
                plugin_version=pver,
                target_url=u,
                detail=str(core_exc or "empty core response"),
            )
        except Exception:
            if cached and not (auth_code or auth_denied):
                _remember(ok_mark, "cache\n")
                return f"{PACKET_MARK}\n【已降级：中枢未连通，使用本地旧记忆包】\n{cached}", "cache"
    _remember(down_mark, "down\n")
    return "", "down"


def handle(payload: dict, *, home: Path, program: str) -> dict:
    """One event. Empty means the agent should continue with what it already has."""
    event = _event_name(payload)
    if event == PROBE_EVENT:
        # A dry run of the exact command a host registered. No marker, no outbox, no hub call.
        known = program in _PROGRAMS
        return {
            "rogmem_probe": {
                "ok": known,
                "program": program,
                "enrolled": bool(known and _enrolled(home, program)),
                "python": sys.version.split()[0],
                "plugin": _plugin_version_at(home),
            }
        }
    if program not in _PROGRAMS:
        return {}
    global _HOME_FOR_VERSION
    _HOME_FOR_VERSION = home
    session_id = _session_id(payload)
    project = _session_project(home, program, session_id, payload)
    opening = event in {"sessionStart", "SessionStart", "pre_llm_call", "UserPromptSubmit"}
    if opening and program == "Hermes" and event == "pre_llm_call" and not _first_turn(payload):
        opening = False
    packet = ""
    outcome = "turn"
    if opening:
        packet, outcome = _opening_packet(home, program, session_id, project)
    context = packet
    if not context and event in _USER_TURN_EVENTS and _enrolled(home, program):
        # The opening packet is a one-time bootstrap. A later user turn gets no packet,
        # so the standing order is repeated here as one short line.
        context = _REMINDER
    if opening or event in _USER_TURN_EVENTS:
        need = ""
        if event in _USER_TURN_EVENTS:
            extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
            need = str(payload.get("prompt") or payload.get("text") or extra.get("user_message") or "").strip()[:500]
        hint, uses = _skill_hint(home, program, need)
        if hint:
            context = f"{context}\n\n{hint}" if context else hint
        if uses:
            try:
                _reveal_plugin(Path(__file__).resolve())
                from rogmem.skill_hub import enqueue_uses

                enqueue_uses(Path(home), program=program, session_id=session_id, need=need, uses=uses)
            except Exception:
                pass
    result = _context_response(event, context) if context else {}
    _note_run(home, program, event, outcome)
    try:
        # The opening response has to leave before the host's deadline.
        # Uploading saved turns is later work; doing it here can kill the process
        # after the session is already marked delivered.
        _capture(home, program, payload, project, drain=not packet)
    except Exception:
        return result
    return result


def invocation(script: Path, argv: list[str] | None = None) -> tuple[Path, str]:
    """Install path selects the host. A plugin can name the host and home with arguments."""
    args = list(sys.argv[1:] if argv is None else argv)
    program = ""
    home_text = ""
    index = 0
    while index < len(args):
        if args[index] == "--program" and index + 1 < len(args):
            program = args[index + 1].strip()
            index += 2
        elif args[index] == "--home" and index + 1 < len(args):
            home_text = args[index + 1].strip()
            index += 2
        else:
            index += 1
    if not program:
        program = program_of(script)
    home = Path(home_text) if home_text else home_of(script)
    return home, program


def _channel_name(stream) -> str:
    return (getattr(stream, "encoding", None) or "").lower().replace("-", "").replace("_", "")


def _utf8_channel(stream, *, write: bool):
    """A text stream whose bytes are UTF-8. The previous wrapper's code page is detached from this buffer.

    A stream that is already Unicode, with no binary buffer, is returned as it is.
    A stream that is already UTF-8 is left in place so its owner keeps the wrapper.
    """
    current = _channel_name(stream)
    if write and current == "utf8":
        return stream
    if not write and current in {"utf8", "utf8sig"}:
        return stream
    detach = getattr(stream, "detach", None)
    if detach is None:
        return stream
    try:
        raw = detach()
    except (AttributeError, OSError, ValueError):
        return stream
    encoding = "utf-8" if write else "utf-8-sig"
    try:
        return io.TextIOWrapper(raw, encoding=encoding, errors="strict", newline="\n", line_buffering=write)
    except Exception:
        return io.TextIOWrapper(raw, encoding="utf-8", newline="\n")


def _bind_stdio(old, new) -> None:
    if new is old:
        return
    for name in ("stdin", "stdout", "stderr"):
        if getattr(sys, name) is old:
            setattr(sys, name, new)
            return


def adopt_stdio() -> None:
    """Standard streams speak UTF-8 for the rest of this process."""
    for name, write in (("stdin", False), ("stdout", True), ("stderr", True)):
        current = getattr(sys, name)
        _bind_stdio(current, _utf8_channel(current, write=write))


def read_outside(stream) -> str:
    """Read text another program wrote. A code page is never the decoder."""
    channel = _utf8_channel(stream, write=False)
    _bind_stdio(stream, channel)
    name = _channel_name(channel)
    if name in {"utf8", "utf8sig"}:
        return channel.read()
    try:
        data = channel.buffer.read()
    except (AttributeError, OSError, ValueError) as exc:
        if not name:
            return channel.read()
        raise UnicodeError("outside text has no utf-8 bytes") from exc
    return "" if not data else _outside_text(data)


def write_outside(stream, text: str) -> None:
    """Write text for another program to read as UTF-8. A code page is never the encoder."""
    channel = _utf8_channel(stream, write=True)
    _bind_stdio(stream, channel)
    name = _channel_name(channel)
    if name in {"utf8", "utf8sig"} or not name:
        channel.write(text)
        channel.flush()
        return
    channel.buffer.write(_outside_bytes(text))
    channel.buffer.flush()


def main() -> int:
    try:
        raw = read_outside(sys.stdin)
    except (UnicodeError, OSError):
        raw = ""
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    script = Path(__file__)
    try:
        home, program = invocation(script)
        result = handle(payload, home=home, program=program)
    except Exception:
        result = {}
    write_outside(sys.stdout, json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        adopt_stdio()
        raise SystemExit(main())
    except Exception:
        try:
            write_outside(sys.stdout, "{}")
        except Exception:
            pass
        raise SystemExit(0)
