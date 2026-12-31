"""One skill library for every host on this computer.

The library lives at ``~/.rogmem/skills/<id>/``. Each installed host gets a
symlink ``<host>/skills/<id>`` pointing at that directory, so an edit in any
host is the same files. A host may keep that skill deeper, in a category, a
profile, or a second catalog; that path points at the same directory. Hosts
keep their own loaders; this module only makes the files local and current.

A skill remembers the revision it last agreed with the hub (``base``) and the
revision on disk (``rev``). That anchor decides the sync:

- the hub moved and the disk did not → take the hub, then use it
- the disk moved and the hub did not → use the disk, then send it
- both moved → merge, keep both sides, send the merge
- the hub cannot be reached → leave the disk alone and remember to retry

Identity is the skill's name. A new write whose job is already covered by an
existing skill updates that skill. Covering means the same name, or one
position statement containing the other. Ranking a request against descriptions
only chooses what to read; it never decides that two skills are the same.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from urllib.request import ProxyHandler, build_opener

LIBRARY_DIR = "skills"
LEDGER_NAME = ".rogmem.json"
LEDGER_DIR = ".ledger"
MAX_BYTES = 256_000
MAX_FILES = 40
_HOSTS = (
    ".cursor",
    ".hermes",
    ".codex",
    ".trae",
    ".workbuddy",
    ".codebuddy",
    ".dsh",
)
_PROGRAMS = ("Cursor", "Hermes", "Codex", "Trae", "WorkBuddy", "CodeBuddy", "DSH")
# Directories a host keeps beside skills but does not load as skills.
_SKIP_CATALOG_DIRS = frozenset({
    ".git", ".github", ".hub", ".archive", ".curator_backups", ".locks",
    ".hermes-dist", ".ledger", ".venv", "venv", "node_modules",
    "site-packages", "__pycache__", ".tox", ".nox", ".pytest_cache",
    ".mypy_cache", ".ruff_cache",
})
# Files inside one skill. A SKILL.md here is material for that skill, not another skill.
_SUPPORT_DIRS = frozenset({"references", "templates", "assets", "scripts"})


class CloudDown(Exception):
    """The hub could not be consulted. Local files stay as they are."""


class Refused(Exception):
    """The hub answered and did not take this pack. The same bytes are not an outage."""


def library_root(home: Path) -> Path:
    return Path(home) / ".rogmem" / LIBRARY_DIR


def slug(name: str) -> str:
    """A stable directory name. The same title always lands in the same skill."""
    text = (name or "").strip().casefold().replace("_", "-")
    kept = []
    for char in text:
        if char.isascii() and (char.isalnum() or char in "-."):
            kept.append("-" if char == " " else char)
        elif "\u4e00" <= char <= "\u9fff":
            kept.append(char)
        elif char.isspace():
            kept.append("-")
    folded = re.sub(r"-{2,}", "-", "".join(kept)).strip("-.")
    return folded[:64]


def normalize_position(text: str) -> str:
    folded = (text or "").casefold()
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", folded, flags=re.UNICODE)


def covers(one: str, other: str) -> bool:
    """One job statement already contains the other, so they are one skill.

    A shorter phrase has to be long enough to be the job, not a single word
    that happens to occur inside many descriptions.
    """
    left = normalize_position(one)
    right = normalize_position(other)
    if len(left) < 8 or len(right) < 8:
        return False
    return left in right or right in left


def content_hash(files: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(files[name].encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def _safe_rel(path: str) -> str | None:
    if not path or path.startswith(("/", "\\")) or "\\" in path:
        return None
    parts = Path(path).parts
    if not parts or any(part in {"", ".", ".."} or part.startswith(".") for part in parts):
        return None
    return "/".join(parts)


def validate_files(files: dict) -> dict[str, str]:
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise ValueError("技能文件不合法")
    clean: dict[str, str] = {}
    total = 0
    for raw_name, raw_text in files.items():
        name = _safe_rel(str(raw_name))
        if name is None or not isinstance(raw_text, str):
            raise ValueError("技能文件不合法")
        total += len(raw_text.encode("utf-8"))
        if total > MAX_BYTES:
            raise ValueError("技能文件过大")
        clean[name] = raw_text
    if "SKILL.md" not in clean:
        raise ValueError("缺少 SKILL.md")
    return clean


def split_front(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    data: dict[str, str] = {}
    for line in text[4:end].splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key and key not in data:
            data[key] = value.strip()
    return data, text[end + len("\n---\n") :]


def render_skill(skill_id: str, position: str, body: str, extra: dict[str, str] | None = None) -> str:
    lines = ["---", f"name: {skill_id}", f"description: {(position or '').replace(chr(10), '；')}"]
    for key, value in sorted((extra or {}).items()):
        if key in {"name", "description"} or not value or "\n" in str(value):
            continue
        lines.append(f"{key}: {value}")
    lines.extend(["---", ""])
    text = (body or "").strip("\n")
    if text:
        lines.append(text)
        lines.append("")
    return "\n".join(lines)


def position_of(files: dict[str, str]) -> str:
    front, _ = split_front(files.get("SKILL.md", ""))
    return front.get("description") or ""


def _blocks_as_lines(text: str) -> list[str]:
    return text.splitlines()


def _union(left: list[str], right: list[str]) -> list[str]:
    if left == right:
        return list(left)
    out = list(left)
    have = set(left)
    for line in right:
        if line not in have:
            out.append(line)
            have.add(line)
    return out


def _inserts_at(ops, side: list[str], at: int, emitted: set[int]) -> list[str]:
    found: list[str] = []
    for index, (tag, i1, _i2, j1, j2) in enumerate(ops):
        if tag == "insert" and i1 == at and index not in emitted:
            found.extend(side[j1:j2])
            emitted.add(index)
    return found


def _body(base: list[str], side: list[str], ops, lo: int, hi: int, emitted: set[int]) -> tuple[bool, list[str]]:
    got: list[str] = []
    changed = False
    for index, (tag, i1, i2, j1, j2) in enumerate(ops):
        if tag == "insert" or i2 <= lo or i1 >= hi:
            continue
        if tag == "equal":
            got.extend(base[max(i1, lo) : min(i2, hi)])
            continue
        changed = True
        if index not in emitted:
            got.extend(side[j1:j2])
            emitted.add(index)
    return changed, got


def merge_lines(base: list[str], left: list[str], right: list[str]) -> list[str]:
    """Keep a line that only one side changed. A line both sides changed keeps both wordings."""
    if left == right:
        return list(left)
    if left == base:
        return list(right)
    if right == base:
        return list(left)
    left_ops = difflib.SequenceMatcher(a=base, b=left, autojunk=False).get_opcodes()
    right_ops = difflib.SequenceMatcher(a=base, b=right, autojunk=False).get_opcodes()
    points = {0, len(base)}
    for ops in (left_ops, right_ops):
        for tag, i1, i2, _j1, _j2 in ops:
            if tag != "insert":
                points.add(i1)
                points.add(i2)
            else:
                points.add(i1)
    bounds = sorted(points)
    left_emitted: set[int] = set()
    right_emitted: set[int] = set()
    out: list[str] = []
    for lo, hi in zip(bounds, bounds[1:]):
        left_insert = _inserts_at(left_ops, left, lo, left_emitted)
        right_insert = _inserts_at(right_ops, right, lo, right_emitted)
        if left_insert or right_insert:
            if not right_insert or left_insert == right_insert:
                out.extend(left_insert)
            elif not left_insert:
                out.extend(right_insert)
            else:
                out.extend(_union(left_insert, right_insert))
        if lo == hi:
            continue
        left_changed, left_body = _body(base, left, left_ops, lo, hi, left_emitted)
        right_changed, right_body = _body(base, right, right_ops, lo, hi, right_emitted)
        if not left_changed and not right_changed:
            out.extend(base[lo:hi])
        elif left_changed and not right_changed:
            out.extend(left_body)
        elif right_changed and not left_changed:
            out.extend(right_body)
        else:
            out.extend(_union(left_body, right_body))
    out.extend(
        _union(
            _inserts_at(left_ops, left, len(base), left_emitted),
            _inserts_at(right_ops, right, len(base), right_emitted),
        )
    )
    return out


def merge_text(base: str, left: str, right: str) -> str:
    if left == right:
        return left
    if left == base:
        return right
    if right == base:
        return left
    lines = merge_lines(_blocks_as_lines(base), _blocks_as_lines(left), _blocks_as_lines(right))
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _merge_scalar(base: str, left: str, right: str) -> str:
    if left == right or right == base:
        return left
    if left == base or not left:
        return right
    if not right:
        return left
    if left in right:
        return right
    if right in left:
        return left
    return f"{left}；{right}"


def merge_skill_text(base: str, left: str, right: str, skill_id: str) -> str:
    if left == right:
        return left
    if left == base:
        return right
    if right == base:
        return left
    base_front, base_body = split_front(base)
    left_front, left_body = split_front(left)
    right_front, right_body = split_front(right)
    body = merge_text(base_body, left_body, right_body)
    keys = set(base_front) | set(left_front) | set(right_front)
    extra = {}
    description = ""
    for key in keys:
        merged = _merge_scalar(base_front.get(key, ""), left_front.get(key, ""), right_front.get(key, ""))
        if key == "description":
            description = merged
        elif key != "name":
            extra[key] = merged
    return render_skill(skill_id or left_front.get("name") or right_front.get("name") or "", description, body, extra)


def merge_files(base: dict[str, str], left: dict[str, str], right: dict[str, str], skill_id: str = "") -> dict[str, str]:
    """Three-way merge of a skill package. A deletion loses to an edit of the same file."""
    out: dict[str, str] = {}
    for name in set(base) | set(left) | set(right):
        in_base = name in base
        in_left = name in left
        in_right = name in right
        if not in_left and not in_right:
            continue
        if not in_left:
            if in_base and right.get(name, "") == base.get(name, ""):
                continue
            if in_right:
                out[name] = right[name]
            continue
        if not in_right:
            if in_base and left.get(name, "") == base.get(name, ""):
                continue
            out[name] = left[name]
            continue
        ancestor = base.get(name, "") if in_base else ""
        if name == "SKILL.md":
            merged = merge_skill_text(ancestor, left[name], right[name], skill_id)
        else:
            merged = merge_text(ancestor, left[name], right[name])
        if merged != "":
            out[name] = merged
    return out


def resolve(skills: list[dict], name: str, position: str) -> str:
    """The skill this write belongs to. Empty when it is a different job."""
    wanted = slug(name)
    if wanted:
        for skill in skills:
            if skill.get("id") == wanted or slug(str(skill.get("name") or "")) == wanted:
                return str(skill["id"])
    best = ""
    best_len = 10**9
    for skill in skills:
        current = str(skill.get("position") or "")
        if not covers(current, position):
            continue
        length = len(normalize_position(current))
        if length < best_len:
            best = str(skill["id"])
            best_len = length
    return best


def _tokens(text: str) -> set[str]:
    found: set[str] = set()
    for word in re.findall(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]+", text or ""):
        if re.fullmatch(r"[\u4e00-\u9fff]+", word):
            if len(word) <= 2:
                found.add(word)
            else:
                found.update(word[index : index + 2] for index in range(len(word) - 1))
        else:
            found.add(word.casefold())
    return found


def rank(need: str, skills: list[dict], limit: int = 3) -> list[dict]:
    """Recall only. Overlap says a skill might help; it does not say two skills are one."""
    wanted = _tokens(need)
    if not wanted:
        return []
    scored = []
    for skill in skills:
        if not _skill_enabled(skill):
            continue
        blob = _tokens(f"{skill.get('id', '')} {skill.get('position', '')} {skill.get('excerpt', '')}")
        overlap = wanted & blob
        if overlap:
            scored.append((len(overlap), str(skill.get("id") or ""), skill))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def _ledger_path(directory: Path) -> Path:
    return directory / LEDGER_NAME


def _read_ledger(directory: Path) -> dict:
    try:
        data = json.loads(_ledger_path(directory).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / (path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def read_files(directory: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    if not directory.is_dir():
        return files
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(directory).as_posix()
        if any(part.startswith(".") for part in Path(rel).parts):
            continue
        try:
            if path.stat().st_size > MAX_BYTES:
                continue
            files[rel] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
    return files


def _pack_text(path: Path) -> str | None:
    """Text a hub pack can carry. Anything else stays in the directory as bytes."""
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def write_files(directory: Path, files: dict[str, str]) -> None:
    """Write the text pack. Files the pack cannot represent are left in place."""
    directory.mkdir(parents=True, exist_ok=True)
    keep = set(files)
    for path in list(directory.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(directory).as_posix()
        if any(part.startswith(".") for part in Path(rel).parts):
            continue
        if rel not in keep and _pack_text(path) is not None:
            path.unlink()
    for rel, text in files.items():
        safe = _safe_rel(rel)
        if safe is None:
            continue
        dest = directory / safe
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")


def _base_path(home: Path, skill_id: str) -> Path:
    return library_root(home) / LEDGER_DIR / "bases" / f"{skill_id}.json"


def _outbox_path(home: Path) -> Path:
    return library_root(home) / LEDGER_DIR / "outbox.json"


def _walk_path(home: Path) -> Path:
    return library_root(home) / LEDGER_DIR / "walk.json"


def _refused_path(home: Path) -> Path:
    return library_root(home) / LEDGER_DIR / "refused.json"


def _read_refused(home: Path) -> dict[str, str]:
    try:
        data = json.loads(_refused_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items() if str(key) and str(value)}


def _write_refused(home: Path, refused: dict[str, str]) -> None:
    path = _refused_path(home)
    if not refused:
        try:
            path.unlink()
        except OSError:
            pass
        return
    _write_json(path, refused)


def remember_refused(home: Path, skill_id: str, rev: str) -> None:
    refused = _read_refused(home)
    refused[skill_id] = rev
    _write_refused(home, refused)


def forget_refused(home: Path, skill_id: str) -> None:
    refused = _read_refused(home)
    if skill_id not in refused:
        return
    refused.pop(skill_id, None)
    _write_refused(home, refused)


def _read_walk(home: Path) -> dict:
    try:
        data = json.loads(_walk_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_walk(home: Path, pending: list[str], seen: list[str]) -> None:
    path = _walk_path(home)
    if not pending and not seen:
        try:
            path.unlink()
        except OSError:
            pass
        return
    _write_json(path, {"pending": pending, "seen": seen})


def _catalog_order(home: Path, ids: set[str]) -> list[str]:
    """Resume a catalog walk. A finished pass starts over; a stopped pass does not."""
    data = _read_walk(home)
    pending = [str(item) for item in data.get("pending") or [] if str(item) in ids]
    seen = {str(item) for item in data.get("seen") or [] if str(item) in ids}
    if not pending and not seen:
        return sorted(ids)
    fresh = [item for item in sorted(ids) if item not in seen and item not in pending]
    return fresh + pending


def load_base(home: Path, skill_id: str) -> dict[str, str]:
    try:
        data = json.loads(_base_path(home, skill_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    return files if isinstance(files, dict) else {}


def store_base(home: Path, skill_id: str, rev: str, files: dict[str, str]) -> None:
    _write_json(_base_path(home, skill_id), {"rev": rev, "files": files})


def _dirty(home: Path) -> list[str]:
    try:
        data = json.loads(_outbox_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if str(item).strip()]


def mark_dirty(home: Path, skill_id: str) -> None:
    found = _dirty(home)
    if skill_id not in found:
        found.append(skill_id)
    # _write_json expects dict. Write the list directly.
    path = _outbox_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / (path.name + ".tmp")
    temp.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def clear_dirty(home: Path, skill_id: str) -> None:
    path = _outbox_path(home)
    found = [item for item in _dirty(home) if item != skill_id]
    if not found:
        try:
            path.unlink()
        except OSError:
            pass
        return
    temp = path.parent / (path.name + ".tmp")
    temp.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def _skill_enabled(row: dict) -> bool:
    if "enabled" not in row:
        return True
    return bool(row.get("enabled"))


def _write_ledger(directory: Path, *, skill_id: str, position: str, rev: str, base: str, device: str) -> None:
    _write_json(
        _ledger_path(directory),
        {"id": skill_id, "position": position, "rev": rev, "base": base, "device": device},
    )


def _enabled_path(home: Path) -> Path:
    return library_root(home) / LEDGER_DIR / "enabled.json"


def _read_disabled(home: Path) -> set[str]:
    try:
        data = json.loads(_enabled_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict):
        return set()
    off = data.get("off")
    if not isinstance(off, list):
        return set()
    return {str(item) for item in off if str(item)}


def _write_disabled(home: Path, off: set[str]) -> None:
    try:
        _write_json(_enabled_path(home), {"off": sorted(off)})
    except OSError:
        return


def _remember_enabled(home: Path, remote_rows: list[dict]) -> None:
    if not isinstance(remote_rows, list):
        return
    if remote_rows and not any(isinstance(row, dict) and "enabled" in row for row in remote_rows):
        return
    off = {
        str(row.get("id") or "")
        for row in remote_rows
        if isinstance(row, dict) and row.get("id") and "enabled" in row and not _skill_enabled(row)
    }
    _write_disabled(home, off)


def skill_dir(home: Path, skill_id: str) -> Path:
    return library_root(home) / skill_id


def list_skills(home: Path) -> list[dict]:
    root = library_root(home)
    if not root.is_dir():
        return []
    off = _read_disabled(home)
    found = []
    for directory in sorted(path for path in root.iterdir() if path.is_dir() and not path.name.startswith(".")):
        files = read_files(directory)
        if "SKILL.md" not in files:
            continue
        ledger = _read_ledger(directory)
        front, body = split_front(files["SKILL.md"])
        rev = content_hash(files)
        found.append(
            {
                "id": directory.name,
                "name": front.get("name") or directory.name,
                "position": front.get("description") or str(ledger.get("position") or ""),
                "rev": rev,
                "base": str(ledger.get("base") or ""),
                "device": str(ledger.get("device") or ""),
                "enabled": directory.name not in off,
                "excerpt": body.strip()[:240],
                "path": str(directory / "SKILL.md"),
                "files": files,
            }
        )
    return found


def relation(local: dict | None, remote_rev: str) -> str:
    """How this disk copy stands against one hub revision."""
    if local is None and not remote_rev:
        return "absent"
    if local is None:
        return "remote_only"
    if not remote_rev:
        return "local_only"
    if local["rev"] == remote_rev:
        return "identical"
    base = str(local.get("base") or "")
    if base and remote_rev == base:
        return "local_ahead"
    if base and local["rev"] == base:
        return "remote_ahead"
    return "concurrent"


def host_skill_roots(home: Path) -> list[Path]:
    """Where a shared skill is linked: one flat catalog per installed host."""
    home = Path(home)
    roots = []
    for name in _HOSTS:
        marker = home / name
        if marker.is_dir():
            roots.append(marker / "skills")
    return roots


def _catalog_roots(home: Path) -> list[Path]:
    """Every directory an installed host loads skills from.

    The flat catalog is one of them. A second catalog beside it, and each
    profile's own catalog, are the same kind of place.
    """
    home = Path(home)
    roots: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            return
        seen.add(key)
        roots.append(path)

    for root in host_skill_roots(home):
        add(root)
    for name in _HOSTS:
        marker = home / name
        if not marker.is_dir():
            continue
        try:
            children = list(marker.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir() and child.name.startswith("skills-"):
                add(child)
        profiles = marker / "profiles"
        if not profiles.is_dir():
            continue
        try:
            profile_dirs = list(profiles.iterdir())
        except OSError:
            continue
        for profile in profile_dirs:
            catalog = profile / "skills"
            if catalog.is_dir():
                add(catalog)
    return roots


def _has_skill_file(path: Path) -> bool:
    try:
        return path.is_dir() and (path / "SKILL.md").is_file()
    except OSError:
        return False


def _installed_skill_dirs(root: Path) -> list[Path]:
    """Skill directories under one catalog, however the host groups them.

    A skill is the directory that holds SKILL.md. Category folders are not
    skills. Archives, backups, and the files inside a skill are not either.
    A link is not followed into another tree.
    """
    found: list[Path] = []
    if not root.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        has_skill = "SKILL.md" in filenames
        kept: list[str] = []
        for name in dirnames:
            if name in _SKIP_CATALOG_DIRS:
                continue
            child = current / name
            if child.is_symlink():
                if _has_skill_file(child):
                    found.append(child)
                continue
            if has_skill and name in _SUPPORT_DIRS:
                continue
            kept.append(name)
        dirnames[:] = kept
        if has_skill and not current.is_symlink():
            found.append(current)
    return found


def _inside_library(home: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(library_root(home).resolve())
    except (OSError, ValueError):
        return False
    return True


def _is_host_rule(home: Path, entry: Path) -> bool:
    """The standing order written for a host is not a skill to publish."""
    try:
        from rogmem.host_rules import rule_path
    except Exception:
        return False
    for program in _PROGRAMS:
        path = rule_path(home, program)
        if path is not None and entry == path.parent:
            return True
    return False


def _read_skill_dir(path: Path) -> dict[str, str]:
    try:
        target = path.resolve() if path.is_symlink() else path
    except OSError:
        return {}
    if not target.is_dir():
        return {}
    return read_files(target)


def _rule_body(files: dict[str, str]) -> bool:
    text = files.get("SKILL.md") or ""
    return "rogmem-rule:start" in text or "【rogmem 规则版本" in text


def _note_imported(home: Path, skill_id: str, directory: Path) -> None:
    """A skill that just arrived from a host has not been agreed with the hub yet."""
    files = read_files(directory)
    if "SKILL.md" not in files:
        return
    rev = content_hash(files)
    ledger = _read_ledger(directory)
    base = str(ledger.get("base") or "")
    if base != rev:
        base = ""
    _write_ledger(
        directory,
        skill_id=skill_id,
        position=position_of(files),
        rev=rev,
        base=base,
        device=str(ledger.get("device") or ""),
    )
    if base == rev and base:
        store_base(home, skill_id, rev, files)
        clear_dirty(home, skill_id)
    else:
        mark_dirty(home, skill_id)


def _payload_files(directory: Path) -> list[tuple[str, Path]]:
    found = []
    if not directory.is_dir():
        return found
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(directory).as_posix()
        if any(part.startswith(".") for part in Path(rel).parts):
            continue
        found.append((rel, path))
    return found


def _spare_copy(dest: Path, source: Path) -> None:
    """Keep both byte versions. The library file stays; the other copy sits beside it."""
    candidate = dest.with_name(dest.name + ".alt")
    number = 2
    while candidate.exists():
        candidate = dest.with_name(f"{dest.name}.{number}.alt")
        number += 1
    candidate.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, candidate)


def _absorb_directory(skill_id: str, library: Path, incoming: Path) -> None:
    """Union two skill directories. The text pack is merged; other bytes are kept."""
    library.mkdir(parents=True, exist_ok=True)
    library_text: dict[str, str] = {}
    incoming_text: dict[str, str] = {}
    for rel, path in _payload_files(library):
        text = _pack_text(path)
        if text is not None:
            library_text[rel] = text
    for rel, path in _payload_files(incoming):
        dest = library / rel
        text = _pack_text(path)
        if text is None:
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
            elif dest.is_file() and not dest.is_symlink() and dest.read_bytes() != path.read_bytes():
                _spare_copy(dest, path)
            continue
        incoming_text[rel] = text
    merged = merge_files({}, library_text, incoming_text, skill_id)
    for rel, text in merged.items():
        dest = library / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if _pack_text(dest) != text:
            dest.write_text(text, encoding="utf-8")


def _retarget_entry(home: Path, entry: Path, source: Path) -> None:
    """Keep the host's path, and point it at the shared copy."""
    try:
        same = entry.resolve() == source.resolve()
    except OSError:
        same = False
    if same and (entry.is_symlink() or _inside_library(home, entry)):
        return
    if entry.exists() or entry.is_symlink():
        _detach_host_entry(entry)
    if entry.exists():
        return
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.symlink_to(os.path.relpath(source, start=entry.parent), target_is_directory=True)


def _detach_host_entry(entry: Path) -> None:
    """Remove only the host's own entry. A link's target outside the host is left alone."""
    if entry.is_symlink():
        entry.unlink()
        return
    if entry.is_dir():
        shutil.rmtree(entry)
        return
    if entry.exists():
        entry.unlink()


def _adopt_entry(home: Path, entry: Path) -> str:
    """Move one installed skill into the shared library and leave a symlink behind.

    A real directory is moved. A link that points somewhere else is copied, and
    only the link is replaced, so the outside original stays. The host rule is
    not a skill. Bytes are in the library before the old entry is removed.
    """
    if entry.name.startswith("."):
        return ""
    if entry.is_symlink() and _inside_library(home, entry):
        return ""
    if _is_host_rule(home, entry):
        return ""
    try:
        if not entry.exists():
            return ""
    except OSError:
        return ""
    files = _read_skill_dir(entry)
    if "SKILL.md" not in files or _rule_body(files):
        return ""
    front, _body = split_front(files["SKILL.md"])
    skill_id = slug(entry.name) or slug(front.get("name") or "")
    if not skill_id:
        return ""
    target = skill_dir(home, skill_id)
    external = entry.is_symlink()
    if target.exists() and _inside_library(home, entry) and entry.resolve() == target.resolve():
        return ""
    if not target.exists() and not external:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(entry), str(target))
        _note_imported(home, skill_id, target)
        _retarget_entry(home, entry, target)
        link_skill(home, skill_id)
        return skill_id
    source = entry.resolve() if external else entry
    if not target.exists():
        shutil.copytree(source, target, symlinks=False)
    else:
        _absorb_directory(skill_id, target, source)
    _note_imported(home, skill_id, target)
    _retarget_entry(home, entry, target)
    link_skill(home, skill_id)
    return skill_id


def adopt_installed_skills(home: Path) -> list[str]:
    """Bring skills a host would load into the one library, wherever that host filed them."""
    adopted: list[str] = []
    for root in _catalog_roots(home):
        for entry in _installed_skill_dirs(root):
            try:
                skill_id = _adopt_entry(home, entry)
            except ValueError:
                # One skill the pack cannot hold stays where the host left it.
                # It must not hide every skill that comes after it.
                continue
            if skill_id:
                adopted.append(skill_id)
    return adopted


def link_skill(home: Path, skill_id: str) -> list[str]:
    """Point each installed host at the one directory. A real folder is left in place."""
    source = skill_dir(home, skill_id)
    linked = []
    for root in host_skill_roots(home):
        root.mkdir(parents=True, exist_ok=True)
        dest = root / skill_id
        if dest.is_symlink():
            try:
                same = dest.resolve() == source.resolve()
            except OSError:
                same = False
            if same:
                linked.append(str(dest))
                continue
            # An outside skill is absorbed first. Replacing the link here would drop it.
            if not _inside_library(home, dest):
                continue
            dest.unlink()
        elif dest.exists():
            continue
        dest.symlink_to(os.path.relpath(source, start=dest.parent), target_is_directory=True)
        linked.append(str(dest))
    return linked


def link_all(home: Path) -> list[str]:
    linked = []
    for skill in list_skills(home):
        linked.extend(link_skill(home, skill["id"]))
    return linked


def touch(home: Path) -> dict:
    """The directory exists and installed hosts point at it. Nothing is moved."""
    root = library_root(home)
    root.mkdir(parents=True, exist_ok=True)
    (root / LEDGER_DIR).mkdir(parents=True, exist_ok=True)
    linked = link_all(home)
    return {"ok": True, "path": str(root), "adopted": [], "linked": linked}


def ensure(home: Path) -> dict:
    """Create the library if it is missing, take in skills the hosts already had, and refresh the links."""
    touched = touch(home)
    adopted = adopt_installed_skills(home)
    linked = link_all(home)
    return {"ok": True, "path": touched["path"], "adopted": adopted, "linked": linked}


def _apply_local(home: Path, skill_id: str, files: dict[str, str], *, base: str, device: str, position: str = "") -> dict:
    files = validate_files(files)
    directory = skill_dir(home, skill_id)
    write_files(directory, files)
    rev = content_hash(read_files(directory))
    position = position or position_of(files)
    _write_ledger(directory, skill_id=skill_id, position=position, rev=rev, base=base, device=device)
    if base == rev:
        store_base(home, skill_id, rev, read_files(directory))
        clear_dirty(home, skill_id)
    else:
        mark_dirty(home, skill_id)
    link_skill(home, skill_id)
    return {"id": skill_id, "rev": rev, "base": base, "position": position}


def save(
    home: Path,
    *,
    name: str,
    position: str,
    body: str,
    update: str = "",
    device: str = "",
) -> dict:
    """Write one skill. An existing skill that already covers this job is updated."""
    ensure(home)
    front, prose = split_front(body)
    position = (position or front.get("description") or "").strip()
    name = (name or front.get("name") or "").strip()
    if not position and not name:
        return {"ok": False, "error": "没有定位"}
    skills = list_skills(home)
    target = slug(update) or resolve(skills, name, position)
    action = "updated" if target else "created"
    skill_id = target or slug(name) or slug(position)
    if not skill_id:
        return {"ok": False, "error": "没有名字"}
    existing = next((item for item in skills if item["id"] == skill_id), None)
    extra = {key: value for key, value in front.items() if key not in {"name", "description"}}
    prose = prose if body.startswith("---\n") else body
    files = {"SKILL.md": render_skill(skill_id, position, prose, extra)}
    if existing:
        files = {**existing["files"], **files}
    base = str(existing["base"]) if existing else ""
    applied = _apply_local(home, skill_id, files, base=base, device=device, position=position)
    return {"ok": True, "action": action, "id": skill_id, **applied}


def _remote_index_map(rows: list[dict]) -> dict[str, dict]:
    return {str(row.get("id") or ""): row for row in rows if row.get("id")}


def _selected_ids(local: list[dict], remote_rows: list[dict], need: str, full: bool, dirty: set[str]) -> list[str]:
    """A full sync names the whole catalog. One request names only what it will use.

    Relevance order, not alphabetical order: the budget is spent on the skill
    this request might actually read. Dirty copies the request will not read
    wait for the catalog walk.
    """
    if full:
        ids = {item["id"] for item in local}
        ids.update(dirty)
        ids.update(str(row.get("id") or "") for row in remote_rows)
        return sorted(item for item in ids if item)
    if not need:
        return []
    ordered: list[str] = []
    for item in rank(need, local, limit=3):
        skill_id = str(item.get("id") or "")
        if skill_id and skill_id not in ordered:
            ordered.append(skill_id)
    have = {item["id"] for item in local}
    catalog = [
        {
            "id": row.get("id"),
            "position": row.get("position") or "",
            "excerpt": "",
            "enabled": row.get("enabled", True),
        }
        for row in remote_rows
        if row.get("id") and row.get("id") not in have
    ]
    for item in rank(need, catalog, limit=3):
        skill_id = str(item.get("id") or "")
        if skill_id and skill_id not in ordered:
            ordered.append(skill_id)
    return ordered


class Transport:
    def index(self) -> list[dict]:
        raise NotImplementedError

    def get(self, skill_id: str) -> dict | None:
        raise NotImplementedError

    def put(self, pack: dict) -> dict:
        raise NotImplementedError

    def exhausted(self) -> bool:
        """True when this attempt has no time left for another skill."""
        return False


def reconcile(home: Path, transport: Transport, *, device: str = "", full: bool = False, need: str = "") -> dict:
    """Align the disk with the hub. A hub that does not answer leaves the disk untouched.

    A catalog walk that runs out of time resumes after the skills it finished.
    One request never walks the catalog; it only aligns the skills it will name.
    """
    if full:
        ensure(home)
    else:
        touch(home)
    if not full and not str(need or "").strip():
        return {"ok": True, "cloud": "local", "pulled": [], "pushed": [], "merged": []}
    try:
        remote_rows = transport.index()
    except CloudDown:
        return {"ok": True, "cloud": "deferred", "pulled": [], "pushed": [], "merged": []}
    _remember_enabled(home, remote_rows)
    remote = _remote_index_map(remote_rows)
    local_rows = list_skills(home)
    local = {item["id"]: item for item in local_rows}
    dirty = set(_dirty(home))
    selected = _selected_ids(local_rows, remote_rows, need, full, dirty)
    if full:
        order = _catalog_order(home, set(selected))
        seen = {str(item) for item in _read_walk(home).get("seen") or [] if str(item) in selected}
    else:
        order = selected
        seen = set()
    report = {"ok": True, "cloud": "synced", "pulled": [], "pushed": [], "merged": []}
    rest: list[str] = []
    stopped = False
    completed: list[str] = []
    for index, skill_id in enumerate(order):
        exhausted = getattr(transport, "exhausted", None)
        if full and callable(exhausted) and exhausted():
            rest = order[index:]
            stopped = True
            break
        current = local.get(skill_id)
        if full and current and _read_refused(home).get(skill_id) == current.get("rev"):
            completed.append(skill_id)
            continue
        outcome = _sync_one(home, transport, skill_id, current, remote.get(skill_id), device, report)
        if outcome == "down":
            stopped = True
            # A skill that used up a fresh budget waits behind the others.
            # A skill that only met the leftover of a budget stays at the front.
            rest = order[index + 1 :] + [skill_id] if not completed else order[index:]
            break
        completed.append(skill_id)
    if full:
        if stopped:
            _write_walk(home, rest, sorted(seen | set(completed)))
        else:
            _write_walk(home, [], [])
    link_all(home)
    return report


def _sync_one(home, transport, skill_id, local, remote_row, device, report) -> str:
    remote_rev = str((remote_row or {}).get("rev") or "")
    state = relation(local, remote_rev)
    if state in {"identical", "absent"}:
        if state == "identical":
            clear_dirty(home, skill_id)
        return "ok"
    if state in {"remote_only", "remote_ahead"}:
        return _pull(home, transport, skill_id, device, report)
    if state in {"local_only", "local_ahead"}:
        return _push(home, transport, skill_id, local, device, report)
    if state == "concurrent":
        return _merge_and_push(home, transport, skill_id, local, device, report)
    return "ok"


def _pull(home, transport, skill_id, device, report) -> str:
    try:
        pack = transport.get(skill_id)
    except CloudDown:
        report["cloud"] = "deferred"
        return "down"
    if not pack:
        return "ok"
    files = pack.get("files") or {}
    try:
        files = validate_files(files)
    except ValueError:
        return "ok"
    rev = content_hash(files)
    _apply_local(
        home,
        skill_id,
        files,
        base=rev,
        device=str(pack.get("device_id") or device),
        position=str(pack.get("position") or position_of(files)),
    )
    report["pulled"].append(skill_id)
    return "ok"


def _push(home, transport, skill_id, local, device, report) -> str:
    if local is None:
        return "ok"
    pack = {
        "id": skill_id,
        "position": local["position"],
        "rev": local["rev"],
        "base": local.get("base") or "",
        "files": local["files"],
    }
    try:
        result = transport.put(pack)
    except Refused:
        remember_refused(home, skill_id, str(local.get("rev") or ""))
        report.setdefault("refused", []).append(skill_id)
        return "ok"
    except CloudDown:
        mark_dirty(home, skill_id)
        report["cloud"] = "deferred"
        return "down"
    forget_refused(home, skill_id)
    _adopt(home, skill_id, local, result, device, report)
    return "ok"


def _merge_and_push(home, transport, skill_id, local, device, report) -> str:
    if local is None:
        return _pull(home, transport, skill_id, device, report)
    try:
        remote_pack = transport.get(skill_id)
    except CloudDown:
        mark_dirty(home, skill_id)
        report["cloud"] = "deferred"
        return "down"
    if not remote_pack:
        return _push(home, transport, skill_id, local, device, report)
    remote_files = remote_pack.get("files") or {}
    base_files = load_base(home, skill_id)
    if str(local.get("base") or "") and not base_files:
        base_files = {}
    merged = merge_files(base_files, local["files"], remote_files, skill_id)
    position = position_of(merged) or str(remote_pack.get("position") or local["position"])
    _apply_local(
        home,
        skill_id,
        merged,
        base=str(remote_pack.get("rev") or ""),
        device=device or local.get("device") or "",
        position=position,
    )
    fresh = next(item for item in list_skills(home) if item["id"] == skill_id)
    # The merge's parent on the hub is the revision we just read.
    fresh = {**fresh, "base": str(remote_pack.get("rev") or "")}
    return _push(home, transport, skill_id, fresh, device, report)


def _adopt(home, skill_id, local, result, device, report) -> None:
    if not result.get("ok", True):
        mark_dirty(home, skill_id)
        return
    action = str(result.get("action") or "")
    files = result.get("files") or local["files"]
    rev = str(result.get("rev") or "")
    if action == "merged" or (rev and rev != local["rev"]):
        try:
            files = validate_files(files)
        except ValueError:
            mark_dirty(home, skill_id)
            return
        _apply_local(
            home,
            str(result.get("id") or skill_id),
            files,
            base=content_hash(files),
            device=device or local.get("device") or "",
            position=str(result.get("position") or position_of(files)),
        )
        if action == "merged":
            report["merged"].append(skill_id)
        else:
            report["pushed"].append(skill_id)
        return
    directory = skill_dir(home, skill_id)
    current = read_files(directory)
    current_rev = content_hash(current)
    agreed = rev or current_rev
    _write_ledger(
        directory,
        skill_id=skill_id,
        position=str(result.get("position") or local["position"]),
        rev=current_rev,
        base=agreed if agreed == current_rev else str(local.get("base") or ""),
        device=device or local.get("device") or "",
    )
    if agreed == current_rev:
        store_base(home, skill_id, current_rev, current)
        clear_dirty(home, skill_id)
        report["pushed"].append(skill_id)
    else:
        mark_dirty(home, skill_id)


def query(home: Path, need: str, limit: int = 3) -> list[dict]:
    return rank(need, list_skills(home), limit=limit)


def hint(home: Path, need: str, *, cloud: str, attempted: bool) -> tuple[str, list[dict]]:
    matches = query(home, need) if need else []
    if not matches:
        return "", []
    lines = ["【rogmem 技能】"]
    for item in matches:
        lines.append(f"- {item['id']}：{item['position']}（{item['path']}）")
    if cloud == "deferred" and attempted:
        lines.append("云端这次没连上，先用上面的本机技能。接通后会自己对齐。")
    named = [{"id": str(item.get("id") or ""), "rev": str(item.get("rev") or "")} for item in matches]
    return "\n".join(lines), named


def prepare(home: Path, *, need: str = "", base_url: str = "", token: str = "", device: str = "", timeout: float = 0.8) -> tuple[str, list[dict]]:
    """Make the library exist, align what this request needs, and describe the hits.

    The text is what goes in front of the agent. The list is the skills just named,
    each with its id and content revision. An empty text means there is nothing to add.
    """
    try:
        touch(home)
    except OSError:
        return "", []
    cloud = "local"
    attempted = bool(base_url and token.startswith("rm_") and str(need or "").strip())
    if attempted:
        transport = HttpTransport(base_url, token, device, timeout)
        report = reconcile(home, transport, device=device, full=False, need=need)
        cloud = report.get("cloud") or "synced"
    try:
        return hint(home, need, cloud=cloud, attempted=attempted)
    except OSError:
        return "", []


_USE_CAP = 2000
_USE_BATCH = 100


def use_event_id(program: str, session_id: str, skill_id: str, need: str, at: datetime) -> str:
    """One id for one naming inside a 15-second bucket. The need itself is not stored."""
    moment = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
    bucket = int(moment.timestamp()) // 15
    need_hash = hashlib.sha256((need or "").encode("utf-8")).hexdigest()
    raw = "\0".join([program or "", session_id or "", skill_id or "", need_hash, str(bucket)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _uses_dir(home: Path) -> Path:
    return library_root(home) / LEDGER_DIR


def _uses_path(home: Path) -> Path:
    return _uses_dir(home) / "uses.json"


def _uses_lock_path(home: Path) -> Path:
    return _uses_dir(home) / "uses.lock"


def _spill_path(home: Path) -> Path:
    return _uses_dir(home) / f"uses-{os.getpid()}.json"


def _acquire_uses_lock(home: Path):
    path = _uses_lock_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 0.05
    while True:
        try:
            return os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > 30:
                    path.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.01)


def _release_uses_lock(home: Path, fd) -> None:
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        _uses_lock_path(home).unlink()
    except OSError:
        pass


def _read_use_list(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _write_use_list(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not items:
        try:
            path.unlink()
        except OSError:
            pass
        return
    temp = path.parent / (path.name + ".tmp")
    temp.write_text(json.dumps(items, ensure_ascii=False) + "\n", encoding="utf-8")
    temp.replace(path)


def _use_files(home: Path) -> list[Path]:
    root = _uses_dir(home)
    if not root.is_dir():
        return []
    files = []
    main = _uses_path(home)
    if main.is_file():
        files.append(main)
    files.extend(sorted(path for path in root.glob("uses-*.json") if path.is_file()))
    return files


def _append_uses(path: Path, fresh: list[dict]) -> None:
    current = _read_use_list(path)
    have = {str(item.get("id") or "") for item in current}
    for item in fresh:
        event_id = str(item.get("id") or "")
        if not event_id or event_id in have:
            continue
        current.append(item)
        have.add(event_id)
    if len(current) > _USE_CAP:
        current = current[-_USE_CAP:]
    _write_use_list(path, current)


def _clean_use_rev(value: str) -> str:
    text = (value or "").strip().lower()
    if len(text) == 64 and all(char in "0123456789abcdef" for char in text):
        return text
    return ""


def enqueue_uses(home: Path, *, program: str, session_id: str, need: str, uses: list[dict], at: datetime | None = None) -> dict:
    """Remember skills named in this turn. The queue holds no prompt and no key."""
    moment = at or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    stamped = moment.isoformat()
    fresh = []
    for item in uses or []:
        if not isinstance(item, dict):
            continue
        skill_id = str(item.get("id") or item.get("skill_id") or "").strip()
        if not skill_id or slug(skill_id) != skill_id:
            continue
        fresh.append(
            {
                "id": use_event_id(program, session_id or "session", skill_id, need or "", moment),
                "program": program,
                "skill_id": skill_id,
                "rev": _clean_use_rev(str(item.get("rev") or "")),
                "at": stamped,
            }
        )
    if not fresh:
        return {"ok": True, "queued": 0}
    fd = _acquire_uses_lock(home)
    if fd is None:
        _append_uses(_spill_path(home), fresh)
        return {"ok": True, "queued": len(fresh), "spilled": True}
    try:
        _append_uses(_uses_path(home), fresh)
    finally:
        _release_uses_lock(home, fd)
    return {"ok": True, "queued": len(fresh)}


def _post_uses(url: str, token: str, device: str, batch: list[dict], timeout: float) -> dict | None:
    payload = {
        "uses": [
            {
                "id": item.get("id"),
                "skill_id": item.get("skill_id"),
                "rev": item.get("rev") or "",
                "at": item.get("at"),
            }
            for item in batch
        ]
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if device:
        headers["X-Rogmem-Device"] = device
    request = urllib.request.Request(hub_origin(url) + "/skills/uses", data=data, headers=headers, method="POST")
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(request, timeout=max(0.2, timeout)) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return None
        raw = exc.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {}
        if exc.code == 400 and isinstance(body, dict) and isinstance(body.get("dropped"), list):
            return {"accepted": body.get("accepted") or [], "dropped": body.get("dropped") or []}
        raise CloudDown(str(exc)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CloudDown(str(exc)) from exc
    try:
        body = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise CloudDown("bad-json") from exc
    if not isinstance(body, dict) or not body.get("ok"):
        raise CloudDown("uses")
    return {
        "accepted": [str(item) for item in body.get("accepted") or [] if str(item)],
        "dropped": [str(item) for item in body.get("dropped") or [] if str(item)],
    }


def _deliver_uses(home: Path, items: list[dict], timeout: float) -> tuple[list[str], list[str]]:
    from rogmem.host_hook import _endpoint

    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    dropped: list[str] = []
    for item in items:
        skill_id = str(item.get("skill_id") or "")
        event_id = str(item.get("id") or "")
        if not event_id or slug(skill_id) != skill_id or not skill_id:
            if event_id:
                dropped.append(event_id)
            continue
        program = str(item.get("program") or "")
        if not program:
            dropped.append(event_id)
            continue
        if program not in groups:
            order.append(program)
            groups[program] = []
        groups[program].append(item)
    accepted: list[str] = []
    for program in order:
        batch = groups[program][:_USE_BATCH]
        try:
            url, token, device = _endpoint(home, program)
        except Exception:
            continue
        if not url or not str(token).startswith("rm_"):
            continue
        try:
            result = _post_uses(url, token, device, batch, timeout)
        except CloudDown:
            continue
        if result is None:
            continue
        accepted.extend(str(item) for item in result.get("accepted") or [])
        dropped.extend(str(item) for item in result.get("dropped") or [])
    return accepted, dropped


def flush_uses(home: Path, *, timeout: float = 2.0) -> dict:
    """Send queued namings with each host's own key. A closed hub leaves the queue in place."""
    fd = _acquire_uses_lock(home)
    if fd is None:
        return {"ok": True, "cloud": "locked", "sent": 0, "dropped": 0}
    try:
        merged: list[dict] = []
        seen: set[str] = set()
        files = _use_files(home)
        for path in files:
            for item in _read_use_list(path):
                event_id = str(item.get("id") or "")
                if not event_id or event_id in seen:
                    continue
                seen.add(event_id)
                merged.append(item)
        if len(merged) > _USE_CAP:
            merged = merged[-_USE_CAP:]
        _write_use_list(_uses_path(home), merged)
        for path in files:
            if path != _uses_path(home):
                try:
                    path.unlink()
                except OSError:
                    pass
        accepted, dropped = _deliver_uses(home, merged, timeout)
        remove = {item for item in accepted + dropped if item}
        if remove:
            merged = [item for item in merged if str(item.get("id") or "") not in remove]
            _write_use_list(_uses_path(home), merged)
        return {"ok": True, "sent": len(accepted), "dropped": len(set(dropped))}
    finally:
        _release_uses_lock(home, fd)


def hub_origin(url: str) -> str:
    """The hub root for an address a host already has.

    Hosts store the MCP tool endpoint, which ends in ``/mcp``. Skill routes
    live on that same origin, beside the tool endpoint, and a reverse-proxy
    prefix in front of ``/mcp`` stays. A root that was already normalized
    stays as it is.
    """
    text = (url or "").strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if text.endswith("/mcp"):
        text = text[: -len("/mcp")].rstrip("/")
    return text


def credentials(home: Path) -> tuple[str, str, str]:
    """The first enrolled host's door, key, and device. Empty when this computer has none."""
    from rogmem.host_hook import _endpoint, _local_hub_url

    for program in _PROGRAMS:
        try:
            url, token, device = _endpoint(home, program)
        except Exception:
            continue
        origin = hub_origin(_local_hub_url(home, program, url)) if url else ""
        if origin and str(token).startswith("rm_"):
            return origin, token, device
    return "", "", ""


def reconcile_home(home: Path, *, timeout: float = 2.0, full: bool = True, need: str = "") -> dict:
    ensure(home)
    base_url, token, device = credentials(home)
    if not base_url or not token:
        return {"ok": True, "cloud": "deferred", "reason": "no-channel", "pulled": [], "pushed": [], "merged": []}
    transport = HttpTransport(base_url, token, device, timeout)
    return reconcile(home, transport, device=device, full=full, need=need)


def startup(home: Path) -> dict:
    """System start: the folder exists even when the hub is quiet."""
    try:
        return ensure(home)
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


class HttpTransport(Transport):
    def __init__(self, base_url: str, token: str, device: str, timeout: float):
        self.base_url = hub_origin(base_url)
        self.token = token
        self.device = device
        self.deadline = time.monotonic() + max(0.2, timeout)
        self._opener = build_opener(ProxyHandler({}))

    def _time_left(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise CloudDown("timeout")
        return left

    def exhausted(self) -> bool:
        # Less than this cannot finish another skill. Leave it for a fresh budget.
        return self.deadline - time.monotonic() < 0.3

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if self.device:
            headers["X-Rogmem-Device"] = self.device
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self._time_left()) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {"ok": False, "error": "没有这份技能"}
            if exc.code in {400, 409, 413, 422}:
                raw = exc.read().decode("utf-8", "replace")
                try:
                    body = json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    body = {"ok": False, "error": str(exc)}
                if not isinstance(body, dict):
                    body = {"ok": False, "error": str(exc)}
                return body
            raise CloudDown(str(exc)) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CloudDown(str(exc)) from exc
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise CloudDown("bad-json") from exc
        if not isinstance(body, dict):
            raise CloudDown("bad-json")
        return body

    def index(self) -> list[dict]:
        body = self._request("GET", "/skills/index")
        rows = body.get("skills")
        if not body.get("ok") or not isinstance(rows, list):
            raise CloudDown(str(body.get("error") or "index"))
        return [row for row in rows if isinstance(row, dict)]

    def get(self, skill_id: str) -> dict | None:
        body = self._request("GET", "/skills/pack/" + quote(skill_id))
        if body.get("error") == "没有这份技能":
            return None
        if not body.get("ok"):
            raise CloudDown(str(body.get("error") or "pack"))
        return body

    def put(self, pack: dict) -> dict:
        body = self._request("PUT", "/skills/pack/" + quote(str(pack["id"])), pack)
        if not body.get("ok"):
            raise Refused(str(body.get("error") or "put"))
        return body
