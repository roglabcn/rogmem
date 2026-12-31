"""The rogmem plugin: everything the hub installs on a computer, under one version.

The plugin is the hook script, the global rules, the Hermes memory provider, the DSH
plugin, the local client (`python -m rogmem`), the local door's autostart and the local
door's guardian (`~/.rogmem/door_guardian.py`). They ship together in /host-client.whl
and are installed together by `rogmem plugin update`, so they carry one version. A
guardian deployed by hand outside the wheel can keep running an older half of a
feature; `plugin status` reports its state and `plugin update` redeploys it.

Two names for one plugin build:

- The **version** people read is ``P-V1-<pack time>-<channel>``, e.g. ``P-V1-2611221408-DEV``.
  The pack time is the server pack in which the plugin's content last changed, so a
  server-only release keeps the same P- version and no computer is asked to update.
  The hub assigns it (see ``engine.plugin_label_of``); it is never computed on a computer.
- The **id** machines compare is ``<series>.<12 hex>``: a digest of exactly the files in
  the wheel. It moves by itself on any change. Hooks report it, the hub stores it, the
  update compares it. The series is bumped by hand only when an older plugin must not
  keep running against this hub, and ``MIN_SERIES`` says which series still work.

The hub is the only authority. A computer whose plugin id differs from the hub's is
behind, even if it was built from a newer checkout: it updates to what the hub serves.

Stdlib only. This module ships in the wheel and is read by the hook's installer.
"""

from __future__ import annotations

import importlib
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

NAME = "rogmem 插件"
SERIES = 2
MIN_SERIES = 2
HEADER = "X-Rogmem-Plugin"
VERSION_FILE = "PLUGIN_VERSION"
FROM_WHEEL = Path(__file__).resolve().with_name(VERSION_FILE).is_file()
UPDATE_COMMAND = "python -m rogmem plugin update"

CURRENT = "current"
OUTDATED = "outdated"
UNREPORTED = "unreported"
INCOMPATIBLE = "incompatible"

_cached: str | None = None


def version() -> str:
    """The plugin **id** this code is (``<series>.<12 hex>``). For the P- label, ask the hub."""
    global _cached
    if _cached is not None:
        return _cached
    stamped = Path(__file__).resolve().parent / VERSION_FILE
    try:
        text = stamped.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    if not text:
        try:
            # A source checkout has the packer; a client install never needs it.
            packer = importlib.import_module("rogmem.host_client")
            text = packer.plugin_version_of(packer.client_files())
        except Exception:
            text = ""
    _cached = text
    return text


def series_of(value: str) -> int:
    head = (value or "").split(".", 1)[0]
    return int(head) if head.isdigit() else 0


def compare(reported: str, latest: str) -> str:
    """Where a host stands against the hub's plugin."""
    reported = (reported or "").strip()
    latest = (latest or "").strip()
    if not reported:
        return UNREPORTED
    if series_of(reported) < MIN_SERIES:
        return INCOMPATIBLE
    if latest and reported != latest:
        return OUTDATED
    return CURRENT


def short(value: str) -> str:
    return (value or "").strip() or "—"


def manifest_path(home: Path) -> Path:
    return Path(home) / ".rogmem" / "plugin.json"


def check_update_target(path: Path) -> None:
    """A plugin write must not also be a write to another file or library."""
    if path.parent.is_symlink() or path.parent.is_junction() or path.is_symlink():
        raise OSError("linked plugin path")
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise OSError("aliased plugin file")


@contextmanager
def update_lock(home: Path):
    """One updater per home. The kernel releases the lock even on abrupt exit.

    Never unlink the file: a replacement inode would create two independent locks.
    A launchd/guardian start and an old door's handover inherit no updater flags.
    """
    path = manifest_path(home).with_name("plugin-update.lock")
    check_update_target(path)
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield None
        else:
            yield handle


def update_in_progress(home: Path, *, starting: bool = False) -> bool:
    if not manifest_path(home).with_name("plugin-update.lock").exists():
        return False
    try:
        with update_lock(home) as lock:
            if lock is None:
                return True
            # An interruption can release the lock before the old listener
            # notices the new manifest. Only its replacement skips startup;
            # an unlocked file never inhibits the regular schedule.
            lock.seek(0)
            return starting and bool(version()) and lock.read(128) == version().encode()
    except OSError:
        # An unusable lock prevents an update, not all future scheduled work.
        return starting


def door_ready(home: Path) -> None:
    """Acknowledge a late handover only after binding, never on a duplicate launch."""
    try:
        with update_lock(home) as lock:
            if lock is not None:
                lock.seek(0)
                if lock.read(128) == version().encode():
                    lock.truncate(0)
    except OSError:
        pass


def installed(home: Path) -> dict:
    """What `rogmem plugin update` / `hosts update` last put on this computer."""
    for path in (manifest_path(home), Path(home) / ".rogmem" / "host-bundle.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            found = str(data.get("version") or data.get("rev") or "").strip()
            if found:
                return {**data, "version": found}
    return {}


def record_installed(home: Path, programs: list[str], python: str = "", *, wheel_id: str = "",
                     managed_assets: dict | None = None) -> dict:
    """Write the local manifest. The hook reads it and reports the version on every call."""
    current = installed(home)
    installed_id = wheel_id or version()
    same = current.get("version") == installed_id
    merged = sorted({*(current.get("programs") or []), *programs}) if same else sorted(set(programs))
    data = {
        "name": NAME,
        "version": installed_id,
        "label": str(current.get("label") or "") if same else "",
        "series": series_of(installed_id),
        "programs": merged,
        "installed_at": datetime.now(timezone.utc).isoformat(),
        "python": python,
    }
    if managed_assets is None:
        # Record the distribution this installer carries, not the copies on hosts.
        if not wheel_id or wheel_id == version():
            from rogmem.plugin_assets import local_description
            managed_assets = local_description(installed_id)
    if managed_assets is not None:
        data["managed_assets"] = managed_assets
    path = manifest_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / (path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
    # The older marker name, for a client that still reads it.
    (Path(home) / ".rogmem" / "host-bundle.json").write_text(
        json.dumps({"rev": data["version"], "programs": merged}, ensure_ascii=False), encoding="utf-8"
    )
    return data


OLD_LABEL = "旧版本"


def notice(status: str, reported: str, latest: str, program: str = "") -> str:
    """What the agent tells the person when this host is behind. Empty when it is current.

    ``reported`` and ``latest`` are P- labels; a plugin the hub never packed reads 旧版本.
    """
    who = f"{program} 的" if program else "本机"
    reported = reported or OLD_LABEL
    if status == CURRENT:
        return ""
    if status == UNREPORTED:
        head = f"{who} {NAME}没有上报版本：多半是旧插件，或钩子在这台电脑上没跑起来。最新是 {latest}。"
    elif status == INCOMPATIBLE:
        head = f"{who} {NAME}是 {reported}，已经不再兼容中枢的 {latest}，必须更新。"
    else:
        head = f"{who} {NAME}是 {reported}，中枢最新是 {latest}。"
    return (
        head
        + "回答末尾用一句话提醒用户更新；不换钥匙、不动记忆数据。"
        + f"发版机按本次工作树的发版技能运行 `{UPDATE_COMMAND} --plugin-only`，失败就停。"
        + f"其他电脑经用户同意后运行 `{UPDATE_COMMAND}`，普通更新也会同步技能。"
    )


def hub_manifest(hub: str = "", label: str = "", known: dict | None = None) -> dict:
    """What the hub publishes at /plugin.json. ``version`` is the P- label, ``id`` the digest."""
    return {
        "name": NAME,
        "version": label,
        "id": version(),
        "known": dict(known or {}),
        "series": SERIES,
        "min_series": MIN_SERIES,
        "hub": hub,
        "header": HEADER,
        "update": UPDATE_COMMAND,
        "plugin_only": True,
    }


def remember_label(home: Path, label: str) -> None:
    """Write the hub's P- label for the installed id into the local manifest."""
    path = manifest_path(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    data["label"] = label
    temp = path.parent / (path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
