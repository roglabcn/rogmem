"""`rogmem plugin`: see and update this computer's rogmem plugin against the hub's.

status  what this computer runs, what the hub serves, and each host's hook really running
update  take the hub's plugin and put it on every host of this computer, then prove it runs

The hub is the source. An update downloads /host-client.whl from the door this computer
already uses (the same identity check the bootstrap does), installs it into the Python
that runs the hooks, then runs the *new* code to rewrite rules, hooks, the Hermes provider
and the door launcher. No key is minted, no config is reset, no memory data moves.
--plugin-only upgrades verified managed host artifacts and leaves registrations alone.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from rogmem import win_console

DOOR = "http://127.0.0.1:18780"


def _get(url: str, timeout: float = 10) -> bytes:
    opener = build_opener(ProxyHandler({}))
    with opener.open(Request(url, headers={"Cache-Control": "no-store"}), timeout=timeout) as resp:
        return resp.read()


def hub_plugin(door: str = DOOR) -> dict:
    """What the hub serves. Empty when the door is closed or the hub predates plugin versions."""
    try:
        data = json.loads(_get(door.rstrip("/") + "/plugin.json").decode("utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _hub_identity(door: str) -> str:
    try:
        data = json.loads(_get(door.rstrip("/") + "/healthz", 5).decode("utf-8"))
    except Exception:
        return ""
    return str(data.get("hub") or "") if isinstance(data, dict) else ""


GUARDIAN_TASK = "RogMem Door Guardian"


def _wheel_guardian() -> bytes | None:
    """The guardian bytes shipped in the wheel this interpreter has installed."""
    try:
        from installer import rogmem_installer as inst

        return (Path(inst.__file__).resolve().parent / "door_guardian.py").read_bytes()
    except OSError:
        return None


def guardian_state(home: Path) -> str:
    """current | outdated | absent: does the deployed guardian match the plugin?

    The guardian is part of the plugin (one wheel, one version). A machine that
    was enrolled before it shipped in the wheel has a stale hand-deployed copy;
    without this check the two halves of a feature silently disagree.
    """
    want = _wheel_guardian()
    if want is None:
        return "absent"
    try:
        got = (Path(home) / ".rogmem" / "door_guardian.py").read_bytes()
    except OSError:
        return "absent"
    return "current" if got == want else "outdated"


def _guardian_task_exists() -> bool:
    if not win_console.is_windows():
        return False
    try:
        return win_console.silent_run(
            ["schtasks", "/Query", "/TN", GUARDIAN_TASK], timeout=8
        ).returncode == 0
    except Exception:
        return False


def _restart_guardian_task() -> bool:
    """A changed guardian only takes effect when the scheduled task reloads it."""
    if not _guardian_task_exists():
        return False
    try:
        win_console.silent_run(["schtasks", "/End", "/TN", GUARDIAN_TASK], timeout=8)
        return win_console.silent_run(
            ["schtasks", "/Run", "/TN", GUARDIAN_TASK], timeout=8
        ).returncode == 0
    except Exception:
        return False


def install_guardian(home: Path) -> str:
    """Deploy the wheel's guardian under ~/.rogmem and reload its task if changed."""
    want = _wheel_guardian()
    if want is None:
        return "absent"
    dest = Path(home) / ".rogmem" / "door_guardian.py"
    try:
        if dest.read_bytes() == want:
            return "current"
    except OSError:
        pass
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        temp = dest.with_name(dest.name + ".tmp")
        temp.write_bytes(want)
        os.replace(temp, dest)
    except OSError:
        return "failed"
    exists = _guardian_task_exists()
    return "updated" if (not exists or _restart_guardian_task()) else "restart-failed"


def status(home: Path, door: str = DOOR, verify: bool = True) -> dict:
    from rogmem import plugin

    local = plugin.installed(home)
    hub = hub_plugin(door)
    latest_id = _hub_id(hub)
    installed_id = str(local.get("version") or "")
    verdict = plugin.compare(installed_id, latest_id) if latest_id else "hub-unknown"
    latest = _hub_label(hub, latest_id)
    installed = _hub_label(hub, installed_id) or str(local.get("label") or "")
    if installed:
        plugin.remember_label(home, installed)
    installed = installed or (plugin.OLD_LABEL if installed_id else "")
    report = {
        "ok": True,
        "command": "plugin.status",
        "name": plugin.NAME,
        "installed": installed,
        "latest": latest,
        "installed_id": installed_id,
        "latest_id": latest_id,
        "status": verdict,
        "programs": local.get("programs") or [],
        "installed_at": local.get("installed_at") or "",
        "update": plugin.UPDATE_COMMAND,
    }
    if verify:
        from installer import rogmem_installer as inst

        rows = inst.verify_host_hooks(home)
        report["hooks"] = [
            {"program": row["program"], "ok": row["ok"], "last_event": inst.hook_heartbeat(home, row["program"])}
            for row in rows
        ]
        report["broken"] = sum(1 for row in rows if not row["ok"])
    guard = guardian_state(home)
    report["guardian"] = guard
    report["ok"] = verdict in {plugin.CURRENT, "hub-unknown"} and not report.get("broken")
    if verdict == plugin.CURRENT:
        report["text"] = f"{plugin.NAME}是最新的（{installed}）。"
    elif verdict == "hub-unknown":
        report["text"] = "本机门口没有回答中枢的插件版本：门口没开，或中枢还是旧版本。"
    else:
        report["text"] = plugin.notice(verdict, installed, latest).split("回答末尾", 1)[0] + f"运行 {plugin.UPDATE_COMMAND} 更新。"
    if guard != "current":
        report["text"] += f" 本机门口守护不是这一版（{guard}），运行 {plugin.UPDATE_COMMAND} 同步。"
    return report


_FETCH_TEXT = {
    "download-failed": "下载插件失败：门口或中枢没有回答。",
    "not-a-wheel": "门口返回的不是插件包。",
    "corrupt": "下载到的插件包和中枢公布的校验值对不上（传输途中损坏），重试几次仍不对，没有安装。",
}


def fetch_verified_wheel(door: str, manifest: dict, attempts: int = 3) -> tuple[bytes | None, str]:
    """The wheel exactly as the hub published it, or nothing.

    The path to the hub is a tunnel through a NAS remote-access relay; a byte can arrive
    wrong. pip then calls the wheel "invalid" and the update fails for a reason that has
    nothing to do with the plugin. The hub publishes the sha256; a mismatch is fetched
    again, and a wheel that never matches is never installed.
    """
    import hashlib

    expected = str(manifest.get("wheel_sha256") or "").lower()
    last = "download-failed"
    for _ in range(max(1, attempts)):
        try:
            wheel = _get(door.rstrip("/") + "/host-client.whl", 120)
        except Exception:
            last = "download-failed"
            continue
        if not wheel.startswith(b"PK"):
            last = "not-a-wheel"
            continue
        if expected and hashlib.sha256(wheel).hexdigest() != expected:
            last = "corrupt"
            continue
        import io
        import zipfile

        try:
            with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
                if archive.testzip() is not None:
                    last = "corrupt"
                    continue
        except zipfile.BadZipFile:
            last = "corrupt"
            continue
        return wheel, ""
    return None, last


def _hub_id(hub: dict) -> str:
    """The plugin id the hub serves. A hub before P- labels published only the id, as version."""
    value = str(hub.get("id") or "")
    if value:
        return value
    legacy = str(hub.get("version") or "")
    return "" if legacy.startswith("P-") else legacy


def _hub_label(hub: dict, plugin_id: str) -> str:
    """The P- version the hub gives a plugin id, or empty."""
    if not plugin_id:
        return ""
    known = hub.get("known") if isinstance(hub.get("known"), dict) else {}
    if plugin_id in known:
        return str(known[plugin_id])
    if plugin_id == str(hub.get("id") or "") and str(hub.get("version") or "").startswith("P-"):
        return str(hub["version"])
    return ""


def _install_wheel(wheel: bytes, python: str) -> tuple[bool, str]:
    folder = Path(tempfile.mkdtemp(prefix="rogmem-plugin-"))
    path = folder / "rogmem_host-1.0.0-py3-none-any.whl"
    path.write_bytes(wheel)
    in_venv = subprocess.run(
        [python, "-c", "import sys; print(int(sys.prefix != sys.base_prefix))"],
        capture_output=True,
        text=True,
    ).stdout.strip() == "1"
    base = [python, "-m", "pip", "install", "--disable-pip-version-check", "--no-deps", "--upgrade", "--force-reinstall", str(path)]
    attempts = [base] if in_venv else [base + ["--user"], base + ["--user", "--break-system-packages"]]
    last = ""
    for command in attempts:
        done = subprocess.run(command, capture_output=True, text=True)
        if done.returncode == 0:
            return True, ""
        last = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or [""]
        last = last[0]
    return False, last


def _door_command(home: Path, python: str) -> list[str]:
    hub = ""
    try:
        hub = (Path(home) / ".rogmem" / "hub").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    command = [python, "-m", "rogmem", "channel", "--session"]
    if hub:
        command.extend(["--hub", hub])
    windowless = Path(python).with_name("pythonw.exe")
    if os.name == "nt" and windowless.is_file():
        command[0] = str(windowless)
    return command


STARTUP_LAUNCHER = "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/rogmem-channel.vbs"


def write_door_launcher(home: Path, python: str) -> Path | None:
    """The next login starts the door from the plugin just installed, not from wherever it came before.

    Windows only: the per-user Startup folder (no Task Scheduler, no admin, no console window).
    macOS and Linux keep the launchd / systemd unit `channel` writes; their command already
    names the interpreter, which the update just refreshed in place.
    """
    if os.name != "nt":
        return None
    line = " ".join(f'""{part}""' for part in _door_command(home, python))
    text = "\r\n".join(
        [
            "' rogmem local door (127.0.0.1:18780). Written by the rogmem plugin. No credentials here.",
            "Option Explicit",
            "Dim sh",
            'Set sh = CreateObject("WScript.Shell")',
            f'sh.CurrentDirectory = "{home}"',
            f'sh.Run "{line}", 0, False',
            "",
        ]
    )
    path = Path(home) / STARTUP_LAUNCHER
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _restart_door(home: Path, python: str, *, require_wheel: bool = False) -> str:
    """Put the new plugin behind 18780 without ever leaving this computer with no door.

    - A door new enough to hand over sees the new manifest and replaces itself. That copy is
      not our child, so it outlives an agent shell that kills its children on exit.
    - A door too old to hand over keeps running the old code: it still forwards, and the
      Startup launcher written by this update brings the new code at the next login. Killing
      it from here would leave a replacement that dies with this shell.
    - No door at all: start one, best effort.
    Returns "handed-over", "next-login", "started" or "down".
    """
    from installer import rogmem_installer as inst

    from rogmem import plugin

    expected = plugin.installed(home).get("version")

    def current() -> bool:
        loaded = _door_plugin(require_wheel=True) if require_wheel else _door_plugin()
        return bool(expected and loaded == expected)

    if current():
        return "current"
    # The isolated updater just used an existing listener. A PID lookup can miss
    # the handover gap; never start a competing process or change its launcher.
    if require_wheel or _door_pid():
        deadline = time.monotonic() + 30
        for _ in range(150):
            time.sleep(0.2)
            if current() and inst.probe_origin(DOOR, "").get("ok"):
                return "handed-over"
            if time.monotonic() >= deadline:
                break
        return "next-login"
    command = _door_command(home, python)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(
            command,
            cwd=str(home),
            env={**os.environ, "PYTHONPATH": ""},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
            start_new_session=os.name != "nt",
        )
    except OSError:
        return "down"
    for _ in range(100):
        if current() and inst.probe_origin(DOOR, "").get("ok"):
            return "started"
        time.sleep(0.2)
    return "down"


def _door_plugin(*, require_wheel: bool = False) -> str:
    """The plugin id the running door loaded, from its own whoami. Empty when it cannot say."""
    try:
        data = json.loads(_get(DOOR + "/client/whoami", 3).decode("utf-8"))
    except Exception:
        return ""
    # Older handlers can read the newly installed stamp on their very first
    # whoami, even though their desktop code is still the previous wheel.
    if not isinstance(data, dict) or data.get("page_marker") is not True:
        return ""
    if require_wheel and data.get("from_wheel") is not True:
        return ""
    return str(data.get("plugin") or "")


def _door_pid() -> int:
    """The process listening on 18780, if this machine can tell."""
    try:
        if win_console.is_windows():
            out = win_console.silent_run(["netstat", "-ano", "-p", "TCP"]).stdout.decode("ascii", "replace")
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[1].endswith(":18780") and parts[3].upper() == "LISTENING":
                    return int(parts[4])
        else:
            out = win_console.silent_run(["lsof", "-tiTCP:18780", "-sTCP:LISTEN"], text=True).stdout
            return int(out.split()[0]) if out.strip() else 0
    except (OSError, ValueError, IndexError):
        return 0
    return 0


def _stop(pid: int) -> None:
    if pid <= 0 or pid == os.getpid():
        return
    try:
        if os.name == "nt":
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
            if handle:
                ctypes.windll.kernel32.TerminateProcess(handle, 0)
                ctypes.windll.kernel32.CloseHandle(handle)
        else:
            os.kill(pid, 15)
    except OSError:
        pass


def _installed_root(home: Path, python: str) -> Path | None:
    """Resolve as the login agent does, outside the checkout driving the upgrade."""
    check = subprocess.run(
        [python, "-c", "import site; from pathlib import Path; from rogmem import plugin; "
         "from installer import rogmem_installer as inst; "
         "root = Path(site.getusersitepackages()); "
         "print(root if root.resolve() == Path(plugin.__file__).resolve().parents[1] "
         "== Path(inst.__file__).resolve().parents[1] else '')"],
        cwd=str(home), env={**os.environ, "PYTHONPATH": ""}, capture_output=True, text=True,
    )
    directory = check.stdout.strip()
    return Path(directory) if check.returncode == 0 and directory else None


def _reusable_hosts(home: Path, root: Path, archive, programs: list[str], *, plan_out: list | None = None) -> list[dict]:
    """Read-only preflight. No host setup or discovery, not even in a dry run."""
    from installer import rogmem_installer as inst
    from rogmem import plugin, plugin_assets

    if not isinstance(programs, list) or not programs or any(p not in inst.SUPPORTED for p in programs):
        raise ValueError("无法确认原有宿主清单")
    # A user site can itself contain links. Check only this wheel's destinations.
    base = root.resolve()
    for name in archive.namelist():
        target = base / name
        if not target.is_relative_to(base) or target.resolve() != target:
            raise ValueError("插件包的安装位置有别名")
        plugin.check_update_target(target)

    commands = []
    hooks_paths = []
    for program in programs:
        directory = home / ("." + program.lower()) / "hooks"
        if program == "Hermes":
            directory = inst.hermes_home(home) / "agent-hooks"
        elif program == "DSH":
            directory = home / ".rogmem/plugins/rogmem-dsh"
        script = directory / "rogmem.py"
        plugin.check_update_target(script)
        actual = script.read_bytes()
        shebang, _, _body = plugin_assets.normalize(actual).partition("\n")
        if not shebang.startswith("#!") or not os.path.samefile(shebang[2:], inst._hook_interpreter()):
            raise ValueError(f"{program} 的现有钩子不可复用")
        hooks_paths.append((program, script, actual))
        if program != "DSH":
            expected = inst.hook_command(script, program=program, home=home)
            if inst._registered_hook_commands(home, program) != [expected]:
                raise ValueError(f"{program} 的钩子登记无法确认")
            commands.append((program, expected))
    plan = plugin_assets.prepare(home, root, archive, programs, hooks_paths)
    plan.commands = commands
    rows = [inst.verify_hook_command(program, command) for program, command in commands]
    if not all(row["ok"] for row in rows):
        raise ValueError("已有钩子探针未通过")
    if plan_out is not None:
        plan_out.append(plan)
    return rows


def _refuse(reason: str, text: str) -> dict:
    return {"ok": False, "command": "plugin.update", "refused": reason, "text": text}


def update(home: Path, door: str = DOOR, restart_door: bool = True, *, plugin_only: bool = False) -> dict:
    from installer import rogmem_installer as inst
    from rogmem import plugin

    local = plugin.installed(home)
    before_id = str(local.get("version") or "")
    hub = hub_plugin(door)
    latest_id = _hub_id(hub)
    identity = _hub_identity(door)
    remembered = ""
    try:
        remembered = (Path(home) / ".rogmem" / "hub").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    if not identity or (remembered and identity != remembered):
        return {"ok": False, "command": "plugin.update", "refused": "door-not-this-hub",
                "text": "本机门口没有回答这份中枢的身份，不从它取插件。先确认本机门口开着。"}
    python = inst._hook_interpreter()
    if plugin_only:
        if (not remembered or hub.get("hub") != remembered or not hub.get("id") or not hub.get("wheel_sha256")
                or hub.get("plugin_only") is not True or (not plugin.FROM_WHEEL and plugin.version() != latest_id)):
            return _refuse("unverified-target", "没有核实绑定中枢的插件包、版本或只更新插件能力，未安装。")
        try:
            same_python = os.path.samefile(python, str(local.get("python") or ""))
        except OSError:
            same_python = False
        if not restart_door or not same_python or home.resolve() != Path.home().resolve() or not before_id:
            return _refuse("wrong-installation", "需要从原宿主的 Python 和用户目录更新，并确认门口换代。")
    try:
        plugin.manifest_path(home).parent.mkdir(parents=True, exist_ok=True)
        with plugin.update_lock(home) as held:
            if not held:
                return _refuse("busy", "已有插件更新在运行，或无法取得更新锁。")
            wheel, why = fetch_verified_wheel(door, hub)
            if wheel is None:
                return _refuse(why, _FETCH_TEXT.get(why, why))
            if plugin_only:
                import io
                import zipfile

                root = _installed_root(home, python)
                if not root or not root.resolve().is_relative_to(home.resolve()) or root.resolve().is_relative_to(
                    (home / ".rogmem/skills").resolve()
                ):
                    return _refuse("wrong-installation", "无法确认宿主 Python 的用户安装位置，未安装。")
                installed_stamp = root / "rogmem" / plugin.VERSION_FILE
                disk_id = installed_stamp.read_text().strip()
                if disk_id not in {before_id, latest_id}:
                    return _refuse("wrong-installation", "宿主 Python 加载的插件包和本机清单不一致，未安装。")
                for name in ("plugin.json", "plugin.json.tmp", "host-bundle.json", "hub", "entrances.json"):
                    plugin.check_update_target(home / ".rogmem" / name)
                programs = local.get("programs")
                with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
                    stamp = "rogmem/" + plugin.VERSION_FILE
                    if stamp not in archive.namelist() or archive.read(stamp).strip() != latest_id.encode():
                        return _refuse("wrong-wheel", "插件包版本与中枢公布的不一致，未安装。")
                    plans = []
                    try:
                        hooks = _reusable_hosts(home, root, archive, programs, plan_out=plans)
                        plan = plans[0]
                        plan.recheck()
                    except (KeyError, OSError, ValueError):
                        return _refuse("cannot-reuse", "现有宿主插件、钩子或守护不能安全复用，未安装。不回退普通更新。")
                # A crash between pip and handover must not turn the replacement
                # listener's startup into a full sync. No skill data is touched.
                held.truncate(0)
                held.write(latest_id.encode())
                held.flush()
            guardian_report = "unchanged"
            if plugin_only:
                from rogmem import plugin_assets

                plugin_assets.save_legacy_baseline(home, plan.previous)
                guardian_path = home / ".rogmem/door_guardian.py"
                guardian_changed = any(change.path == guardian_path for change in plan.changes)
                reload_guardian = win_console.is_windows() and (
                    guardian_changed or plugin.installed(home).get("guardian_reload_pending") is True
                )
                if reload_guardian:
                    plugin_assets.set_guardian_pending(home, True)
            if not plugin_only or disk_id != latest_id or (plugin_only and not plan.package_current()):
                ok, why = _install_wheel(wheel, python)
                if not ok:
                    return _refuse("pip-failed", f"安装插件失败：{why}")
            if plugin_only:
                if _installed_root(home, python) != root or installed_stamp.read_text().strip() != latest_id:
                    return _refuse("wrong-installation", "安装后宿主 Python 没有加载本版插件，未切换清单。")
                if not plan.package_current():
                    return _refuse("wrong-installation", "安装后的插件包与本版受管资产不一致，未切换清单。")
                try:
                    plan.apply()
                    if plan.hooks_changed:
                        hooks = [inst.verify_hook_command(program, command) for program, command in plan.commands]
                        if not all(row["ok"] for row in hooks):
                            raise OSError("更新后的钩子探针未通过")
                    if reload_guardian and _guardian_task_exists():
                        if not _restart_guardian_task():
                            return _refuse("update-failed", "守护文件已更新，但原有守护任务未能重新加载，未切换清单。可重试同一命令。")
                        guardian_report = "updated"
                    elif guardian_changed:
                        guardian_report = "updated"
                    plugin.record_installed(home, programs, python, wheel_id=latest_id,
                                            managed_assets=plan.following)
                except (OSError, ValueError):
                    committed = plugin.installed(home)
                    # record_installed writes plugin.json before the legacy marker.
                    if committed.get("managed_assets") == plan.following:
                        return _refuse("update-failed", "受管宿主文件已更新，但版本登记未完全完成。请核查后重试同一命令。")
                    plan.rollback()
                    return _refuse("update-failed", "受管宿主文件未能完成更新，未切换清单。请核查后重试同一命令。")
                latest = _hub_label(hub, latest_id) or latest_id
                plugin.remember_label(home, latest)
                active = _restart_door(home, python, require_wheel=True)
                done = active in {"current", "handed-over"} and _hub_identity(door) == remembered
                if done:
                    held.truncate(0)
                return {
                    "ok": done, "command": "plugin.update", "from": _hub_label(hub, before_id) or plugin.OLD_LABEL,
                    "to": latest, "latest": latest, "id": latest_id, "programs": programs,
                    "hooks": [{"program": row["program"], "ok": row["ok"]} for row in hooks],
                    "door": active, "guardian": guardian_report, "door_launcher": "", "human_actions": [],
                    "text": (f"插件已更新到 {latest}，沿用已有宿主和自启，门口已确认。本次未接管或同步技能，日常同步不变。"
                             if done else "未确认本版门口正在转发到原中枢，更新未完成。请停止并核查本机门口。"),
                }
            # Deploy the wheel's guardian before anything restarts the door.
            guardian = install_guardian(home)
            return _rewrite(home, python, hub, before_id, guardian, restart_door)
    except OSError:
        return _refuse("update-failed", "无法锁定或完成本机插件更新，请核对本机安装和目录权限。")


def _rewrite(home: Path, python: str, hub: dict, before_id: str, guardian: str, restart_door: bool) -> dict:
    from rogmem import plugin

    latest_id = _hub_id(hub)
    latest = _hub_label(hub, latest_id) or latest_id
    before = _hub_label(hub, before_id) or (plugin.OLD_LABEL if before_id else "")
    # The rewrite runs in the freshly installed code, not in this process's old modules.
    rewrite = subprocess.run(
        [python, "-m", "rogmem", "hosts", "update", "--confirm"],
        capture_output=True,
        cwd=str(home),
        env={**os.environ, "PYTHONPATH": ""},
    )
    try:
        written = json.loads(rewrite.stdout.decode("utf-8", "replace"))
    except ValueError:
        written = {}
    door_ok = None
    launcher = None
    if restart_door:
        launcher = write_door_launcher(home, python)
        door_ok = _restart_door(home, python)
    after_id = str(plugin.installed(home).get("version") or written.get("version") or "")
    after = _hub_label(hub, after_id) or after_id
    if after.startswith("P-"):
        plugin.remember_label(home, after)
    verify = written.get("verify") or {}
    done = rewrite.returncode == 0 and bool(written.get("ok")) and (not latest_id or after_id == latest_id) and not verify.get("broken")
    skills_note = ""
    if done:
        try:
            from rogmem.skill_hub import ensure, reconcile_home

            ensure(home)
            report = reconcile_home(home, timeout=3, full=True)
            skills_note = "技能库已对齐。" if report.get("cloud") == "synced" else "技能库仍用本机这份，接通后会补齐。"
        except Exception:
            skills_note = "技能库仍用本机这份，接通后会补齐。"
        try:
            from rogmem.skill_hub import flush_uses

            flush_uses(home, timeout=3)
        except Exception:
            pass
    guardian_note = {
        "updated": "本机门口守护已同步并重载。",
        "current": "本机门口守护已经是这一版。",
        "restart-failed": "守护文件已更新，但计划任务没能重载，下次登录生效。",
        "failed": "守护文件没能写入，请检查 ~/.rogmem 权限。",
        "absent": "这份插件里没有守护文件。",
    }.get(guardian, "")
    door_note = {
        "current": "本机门口已经是这一版。",
        "handed-over": "本机门口已换成新插件。",
        "next-login": "尚未确认本机门口已换新版或可用，请核查登录服务。",
        "started": "本机门口已启动。",
        "down": "本机门口没有起来：重新登录一次，或运行 python -m rogmem channel --session。",
    }.get(str(door_ok or ""), "")
    return {
        "ok": done,
        "command": "plugin.update",
        "from": before,
        "to": after,
        "latest": latest,
        "id": after_id,
        "programs": written.get("programs") or [],
        "hooks": [{"program": row.get("program"), "ok": row.get("ok")} for row in verify.get("hooks") or []],
        "door": door_ok,
        "guardian": guardian,
        "door_launcher": str(launcher) if launcher else "",
        "human_actions": verify.get("human_actions") or [],
        "text": (
            (
                f"{plugin.NAME}已经是最新的 {after}，已重新安装并复核，"
                if before_id and before_id == after_id
                else f"{plugin.NAME}已从 {before or '未知'} 更新到 {after}，"
            )
            + f"本机 {len(written.get('programs') or [])} 个宿主的钩子都能跑。{door_note}{guardian_note}{skills_note}"
            if done
            else "更新没有完成：" + (written.get("text") or "钩子复核没过") + door_note + guardian_note
        ),
    }
