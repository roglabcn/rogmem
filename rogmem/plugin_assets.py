"""Verified baseline and in-place replacement of managed host assets.

The baseline is what the installer distributed, never a digest learned from the
host copies themselves. Skills and host registrations are outside this module.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import stat
import tempfile
import types
from dataclasses import dataclass, field
from pathlib import Path

ASSETS = (
    "rogmem/host_rules.py",
    "rogmem/host_hook.py",
    "installer/door_guardian.py",
    "rogmem/hermes_memory.py",
    "host/dsh/index.js",
    "host/dsh/package.json",
    "host/dsh/cordis.patch.yml",
)
RULE_PROGRAMS = ("Cursor", "Trae", "Hermes", "Codex", "WorkBuddy", "CodeBuddy")
RECORD = "rogmem_host-1.0.0.dist-info/RECORD"


def normalize(data: bytes) -> str:
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def digest(data: bytes | str) -> str:
    if isinstance(data, bytes):
        data = normalize(data)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def exists(path: Path) -> bool:
    return os.path.lexists(path)


def load_rules(data: bytes):
    """Render rules from the verified distribution, without writing bytecode."""
    module = types.ModuleType("_rogmem_verified_host_rules")
    try:
        exec(compile(normalize(data), "host_rules.py", "exec"), module.__dict__)
    except Exception as exc:
        raise ValueError("无法读取受管规则定义") from exc
    return module


def describe(read, version: str) -> dict:
    assets = {}
    for name in ASSETS:
        try:
            assets[name] = digest(read(name))
        except (OSError, KeyError):
            continue
    rules = {}
    if "rogmem/host_rules.py" in assets:
        try:
            module = load_rules(read("rogmem/host_rules.py"))
            for program in RULE_PROGRAMS:
                rules[program] = digest(rendered_rule(module, program))
        except (ValueError, AttributeError, KeyError):
            rules = {}
    result = {"version": version, "sha256": assets, "rules": rules}
    if "rogmem/host_hook.py" in assets:
        result["hook_body_sha256"] = digest(hook_body(normalize(read("rogmem/host_hook.py"))))
    return result


def rendered_rule(module, program: str) -> str:
    if program == "Codex":
        return module.codex_rule().strip()
    return getattr(module, program.lower() + "_rule")()


def local_description(version: str) -> dict:
    root = Path(__file__).resolve().parents[1]
    return describe(lambda name: (root / name).read_bytes(), version)


def _record_hash(value: str) -> str | None:
    if not value.startswith("sha256="):
        return None
    encoded = value[len("sha256="):]
    if re.fullmatch(r"[0-9a-fA-F]{64}", encoded):
        return encoded.lower()
    try:
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
    except ValueError:
        return None
    return raw.hex() if len(raw) == 32 else None


def legacy_record(root: Path) -> dict[str, str]:
    path = root / RECORD
    result: dict[str, str] = {}
    try:
        if path.is_symlink():
            return {}
        rows = csv.reader(io.StringIO(path.read_text(encoding="utf-8")))
        duplicates = set()
        seen = set()
        for row in rows:
            if len(row) != 3:
                continue
            name = row[0]
            if name in seen:
                duplicates.add(name)
            seen.add(name)
            value = _record_hash(row[1])
            if value is not None:
                result[name] = value
        for name in duplicates:
            result.pop(name, None)
    except (OSError, UnicodeError, csv.Error):
        return {}
    return result


def _valid_hash(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def baseline(home: Path, root: Path) -> dict:
    from rogmem import plugin

    local = plugin.installed(home)
    version = str(local.get("version") or "")
    if "managed_assets" in local:
        saved = local["managed_assets"]
        if not isinstance(saved, dict) or saved.get("version") != version:
            raise ValueError("受管资产校验清单无效")
        for key in ("sha256", "rules"):
            values = saved.get(key)
            if not isinstance(values, dict) or not all(
                isinstance(k, str) and _valid_hash(v) for k, v in values.items()
            ):
                raise ValueError("受管资产校验清单无效")
        return saved

    # Installations before per-file manifests still have the wheel's RECORD.
    # Only bytes matching that installation record become a trusted baseline.
    records = legacy_record(root)
    assets: dict[str, str] = {}
    rules: dict[str, str] = {}
    for name in ASSETS:
        path = root / name
        expected = records.get(name)
        if expected is None:
            continue
        try:
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != expected:
                continue
            assets[name] = digest(data)
        except (OSError, UnicodeError):
            continue
        if name == "rogmem/host_rules.py":
            try:
                module = load_rules(data)
                for program in RULE_PROGRAMS:
                    rules[program] = digest(rendered_rule(module, program))
            except (ValueError, AttributeError, KeyError):
                rules = {}
    result = {"version": version, "sha256": assets, "rules": rules}
    if "rogmem/host_hook.py" in assets:
        result["hook_body_sha256"] = digest(hook_body(normalize((root / "rogmem/host_hook.py").read_bytes())))
    return result

def save_legacy_baseline(home: Path, saved: dict) -> None:
    """Keep verified retry information if pip replaces the old wheel and stops."""
    from rogmem import plugin

    if plugin.installed(home).get("managed_assets") is not None:
        return
    if not saved["sha256"]:
        return
    path = plugin.manifest_path(home)
    local = plugin.installed(home)
    if "managed_assets" in local:
        return
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("插件清单无效")
        if not str(data.get("version") or data.get("rev") or "").strip():
            data = dict(local)
    else:
        data = {}
    if not data:
        data = dict(local)
    data["managed_assets"] = saved
    _write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def set_guardian_pending(home: Path, pending: bool) -> None:
    from rogmem import plugin

    path = plugin.manifest_path(home)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else plugin.installed(home)
    if pending:
        data["guardian_reload_pending"] = True
    else:
        data.pop("guardian_reload_pending", None)
    _write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _write(path: Path, data: bytes) -> None:
    from rogmem import plugin

    plugin.check_update_target(path)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def check_host_target(home: Path, path: Path) -> None:
    from rogmem import plugin

    try:
        plugin.check_update_target(path)
    except OSError as exc:
        raise ValueError(f"受管文件位置有别名：{path}") from exc
    resolved = path.resolve()
    skill_roots = [home / ".rogmem/skills"]
    for program in ("cursor", "trae", "hermes", "codex", "workbuddy", "codebuddy", "dsh"):
        skill_roots.append(home / ("." + program) / "skills")
    for root in skill_roots:
        if resolved.is_relative_to(root.resolve()):
            raise ValueError(f"受管文件指向技能目录：{path}")
    # Do not follow an intermediate directory into another location.
    from installer import rogmem_installer as inst

    bases = [home, inst.hermes_home(home)]
    base = next((b for b in bases if path.is_relative_to(b)), None)
    if base is not None:
        for parent in path.parents:
            if parent == base:
                break
            if parent.is_symlink() or parent.is_junction():
                raise ValueError(f"受管文件目录有别名：{path}")

def _encode_like(text: str, original: bytes) -> bytes:
    if b"\r\n" in original and b"\n" not in original.replace(b"\r\n", b""):
        return text.replace("\n", "\r\n").encode("utf-8")
    return text.encode("utf-8")


@dataclass
class Change:
    path: Path
    before: bytes | None
    after: bytes


@dataclass
class Plan:
    home: Path
    root: Path
    previous: dict
    following: dict
    payloads: dict[str, bytes]
    changes: list[Change] = field(default_factory=list)
    written: list[Change] = field(default_factory=list)
    commands: list[tuple[str, str]] = field(default_factory=list)
    hooks_changed: bool = False

    def add(self, path: Path, actual: bytes, actual_text: str, wanted: str,
            previous_hash: str | None, *, preserve_unchanged_rule: bool = False,
            new_content_hash: str | None = None) -> None:
        wanted_hash = new_content_hash or digest(wanted)
        actual_hash = digest(actual_text)
        if actual_hash == wanted_hash:
            return
        if previous_hash is not None and actual_hash == previous_hash:
            check_host_target(self.home, path)
            self.changes.append(Change(path, actual, _encode_like(wanted, actual)))
            return
        raise ValueError(f"受管文件与已安装基线和新版本均不一致：{path}")

    def recheck(self) -> None:
        for change in self.changes:
            check_host_target(self.home, change.path)
            self._same(change.path, change.before)

    def _same(self, path: Path, expected: bytes | None) -> None:
        if expected is None:
            if exists(path):
                raise OSError(f"文件在更新期间发生变化：{path}")
        elif not exists(path) or path.read_bytes() != expected:
            raise OSError(f"文件在更新期间发生变化：{path}")

    def apply(self) -> None:
        for change in self.changes:
            check_host_target(self.home, change.path)
            self._same(change.path, change.before)
            _write(change.path, change.after)
            self.written.append(change)

    def rollback(self) -> None:
        for change in reversed(self.written):
            try:
                check_host_target(self.home, change.path)
                self._same(change.path, change.after)
                if change.before is not None:
                    _write(change.path, change.before)
            except (OSError, ValueError):
                # Preserve anything another process changed after our write.
                continue
        self.written.clear()

    def package_current(self) -> bool:
        try:
            return all(digest((self.root / name).read_bytes()) == digest(data)
                       for name, data in self.payloads.items())
        except (OSError, UnicodeError):
            return False


def hook_body(text: str) -> str:
    return text.split("\n", 1)[1] if text.startswith("#!") and "\n" in text else text


def hermes_manifest(version: str) -> str:
    return (
        f"name: rogmem\nversion: {version}\ndescription: ROGMEM memory for Hermes\n"
        "protocol_version: 1\nruntime: hermes_memory_provider\n"
    )


def prepare(home: Path, root: Path, archive, programs: list[str], hooks_paths: list[tuple[str, Path, bytes]]) -> Plan:
    from installer import rogmem_installer as inst
    from rogmem import plugin, win_console

    saved = baseline(home, root)
    latest = archive.read("rogmem/" + plugin.VERSION_FILE).decode().strip()
    following = describe(archive.read, latest)
    names = list(ASSETS[:3])
    if "Hermes" in programs:
        names.append("rogmem/hermes_memory.py")
    if "DSH" in programs:
        names.extend(ASSETS[4:])
    payloads = {name: archive.read(name) for name in names}
    plan = Plan(home=home, root=root, previous=saved, following=following, payloads=payloads)
    old = saved["sha256"]

    for name, data in payloads.items():
        actual = digest((root / name).read_bytes())
        if actual != digest(data) and actual != old.get(name):
            raise ValueError(f"已安装插件包中的受管文件无法核验：{name}")

    hook = normalize(payloads["rogmem/host_hook.py"])
    previous_hook = None
    if "rogmem/host_hook.py" in old:
        installed_hook = (root / "rogmem/host_hook.py").read_bytes()
        if digest(installed_hook) == old["rogmem/host_hook.py"]:
            previous_hook = hook_body(normalize(installed_hook))
    old_hook_body = saved.get("hook_body_sha256")
    if previous_hook is not None:
        old_hook_body = digest(previous_hook)

    for program, path, actual in hooks_paths:
        shebang, _, actual_body = normalize(actual).partition("\n")
        plan.add(path, actual, actual_body, shebang + "\n" + hook_body(hook),
                 old_hook_body, new_content_hash=digest(hook_body(hook)))
    plan.hooks_changed = bool(plan.changes)

    guardian = home / ".rogmem/door_guardian.py"
    guardian_name = "installer/door_guardian.py"
    if win_console.is_windows() or exists(guardian):
        check_host_target(home, guardian)
        actual = guardian.read_bytes()
        wanted = payloads[guardian_name]
        plan.add(guardian, actual, normalize(actual), normalize(wanted), old.get(guardian_name))

    if "Hermes" in programs:
        hh = inst.hermes_home(home)
        homes = [hh]
        profiles = hh / "profiles"
        if profiles.is_dir():
            # Match the normal installer, which leaves inactive profiles alone.
            homes.extend(sorted(p for p in profiles.iterdir() if (p / "config.yaml").is_file()))
        name = "rogmem/hermes_memory.py"
        disk_version = (root / "rogmem" / plugin.VERSION_FILE).read_text().strip()
        for profile in homes:
            provider = profile / "plugins/rogmem/__init__.py"
            if not exists(provider):
                continue
            actual = provider.read_bytes()
            plan.add(provider, actual, normalize(actual), normalize(payloads[name]), old.get(name))
            metadata = provider.with_name("plugin.yaml")
            if exists(metadata):
                actual_meta = metadata.read_bytes()
                meta = normalize(actual_meta)
                # Earlier plugin-only updates advanced the installed version but
                # left this generated metadata at an older release (or 1.0.0).
                # Accept only the exact generated template with a generated
                # version identifier; any customized content remains a refusal.
                match = re.fullmatch(
                    r"name: rogmem\nversion: (1\.0\.0|[0-9]+\.[0-9a-f]{12})\n"
                    r"description: ROGMEM memory for Hermes\nprotocol_version: 1\n"
                    r"runtime: hermes_memory_provider\n", meta)
                allowed = {hermes_manifest(v) for v in
                           (str(saved.get("version") or ""), disk_version, latest) if v}
                if match is None and meta not in allowed:
                    raise ValueError(f"Hermes 受管清单无法核验：{metadata}")
                check_host_target(home, metadata)
                wanted_meta = hermes_manifest(latest)
                if meta != wanted_meta:
                    plan.changes.append(Change(metadata, actual_meta, _encode_like(wanted_meta, actual_meta)))

    if "DSH" in programs:
        directory = home / ".rogmem/plugins/rogmem-dsh"
        for name in ASSETS[4:]:
            path = directory / Path(name).name
            if exists(path):
                actual = path.read_bytes()
                plan.add(path, actual, normalize(actual), normalize(payloads[name]), old.get(name))

    rule_name = "rogmem/host_rules.py"
    new_rules = None
    for program in programs:
        # DSH stores its rule inside the shared skill. Plugin-only never writes skills.
        if program not in RULE_PROGRAMS:
            continue
        from rogmem.host_rules import rule_path

        path = rule_path(home, program)
        if path is None or not exists(path):
            continue
        previous_hash = saved["rules"].get(program)
        next_hash = following["rules"].get(program)
        if next_hash is None:
            # Preserve compatibility only when the rule definition itself is unchanged.
            raise ValueError("无法读取新版本的宿主规则")
        if previous_hash is None and old.get(rule_name) == following["sha256"].get(rule_name):
            previous_hash = next_hash

        try:
            check_host_target(home, path)
        except ValueError:
            if previous_hash is not None and previous_hash == next_hash:
                continue
            # Legacy installation without a baseline: an unchanged linked rule is
            # harmless only if the whole rule definition remains unchanged.
            installed_rules = root / rule_name
            if (previous_hash is None and digest(installed_rules.read_bytes()) == digest(payloads[rule_name])):
                continue
            raise

        actual = path.read_bytes()
        if new_rules is None:
            new_rules = load_rules(payloads[rule_name])
        wanted = rendered_rule(new_rules, program)

        if program == "Codex":
            start = new_rules.MARKER_START.encode()
            end = new_rules.MARKER_END.encode()
            a, b = actual.find(start), actual.find(end)
            if a < 0 and b < 0:
                continue  # no managed rule block was installed in this user file
            if actual.count(start) != 1 or actual.count(end) != 1 or b < a:
                if previous_hash is not None and previous_hash == next_hash:
                    continue
                raise ValueError(f"Codex 规则标记无法核验：{path}")
            inner = normalize(actual[a + len(start):b]).strip()
            actual_hash = digest(inner)
            if actual_hash == next_hash:
                continue
            if previous_hash is not None and actual_hash == previous_hash:
                replacement = start + b"\n" + wanted.encode("utf-8") + b"\n" + end
                if b"\r\n" in actual:
                    replacement = replacement.replace(b"\n", b"\r\n")
                after = actual[:a] + replacement + actual[b + len(end):]
                plan.changes.append(Change(path, actual, after))
                continue
            if previous_hash is not None and previous_hash == next_hash:
                continue
        else:
            try:
                actual_hash = digest(actual)
            except UnicodeError:
                if previous_hash is not None and previous_hash == next_hash:
                    continue
                raise
            if actual_hash == next_hash:
                continue
            if previous_hash is not None and actual_hash == previous_hash:
                plan.changes.append(Change(path, actual, _encode_like(wanted, actual)))
                continue
            if previous_hash is not None and previous_hash == next_hash:
                continue

        # Older manifests have no rule baseline. Preserve customized rules when
        # the distributed rule source is unchanged, as the former updater did.
        if previous_hash is None and digest((root / rule_name).read_bytes()) == digest(payloads[rule_name]):
            continue
        raise ValueError(f"宿主规则与已安装基线和新版本均不一致：{path}")

    following["hook_body_sha256"] = digest(hook_body(hook))
    return plan
