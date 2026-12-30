"""Hide the remote-access page on request, and bring it back from the tray.

The guardian used to hide a newly appeared window on its poll interval, and only
on Windows. Hiding is now the page button. The same request hides the window and
leaves a tray icon; activating that icon shows the window again. Closing the
window is never the action: that drops the tunnel.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

DOOR = "http://127.0.0.1:18780"
SHOW_PATH = "/client/show-page"
HIDE_PATH = "/client/hide-page"
SW_HIDE = 0
SW_SHOW = 5
SW_RESTORE = 9
STATE_FILE = Path(os.environ.get("ROGMEM_CONCEAL_STATE") or (Path.home() / ".rogmem" / "conceal_state.json"))
KEEP_FILE = Path(os.environ.get("ROGMEM_KEEP_VISIBLE") or (Path.home() / ".rogmem" / "keep_visible_windows.json"))

LIST_WINDOWS = """
set tabChar to tab
set lf to linefeed
set out to ""
tell application "System Events"
  repeat with p in processes
    try
      set pidNum to unix id of p
      set idx to 0
      repeat with w in windows of p
        set idx to idx + 1
        try
          set wname to name of w
          if (value of attribute "AXMinimized" of w) then
            set flag to "1"
          else
            set flag to "0"
          end if
          set out to out & (pidNum as text) & tabChar & (idx as text) & tabChar & flag & tabChar & wname & lf
        end try
      end repeat
    end try
  end repeat
end tell
return out
"""


@dataclass(frozen=True)
class WindowRef:
    key: str
    title: str = ""
    visible: bool = True
    native: object | None = field(default=None, compare=False, repr=False)


def matches_channel(title: str, exe: str) -> bool:
    """A remote-access window of the 极空间 client, whatever the file was renamed to."""
    text = title or ""
    if not text:
        return False
    lowered = text.lower()
    path = (exe or "").lower()
    titled = "rogmem" in lowered or "记忆星图" in text or "记忆中枢" in text
    owned = "极空间" in path or "zspace" in path
    return titled and owned


def page_matches(window_title: str, page_title: str) -> bool:
    """The window that is showing this page. The browser may append its own name."""
    window = " ".join((window_title or "").split())
    page = " ".join((page_title or "").split())
    if len(page) < 4 or not window:
        return False
    folded_window = window.casefold()
    folded_page = page.casefold()
    return folded_window == folded_page or folded_page in folded_window


def page_marker(title: str) -> bool:
    return re.fullmatch(r"ROGMEM \[[0-9a-f]{32}\]", title) is not None


def stale_title_fallback(rows: list, page_title: str, exe_of) -> list:
    """Never substitute a client-owned window for a missing click marker."""
    titled = [ref for ref, _handle in rows if page_matches(ref.title, page_title)]
    if titled or page_marker(page_title):
        return titled
    return [ref for ref, handle in rows if matches_channel(ref.title, exe_of(handle))]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_state(path: Path | None = None) -> dict:
    try:
        data = json.loads((path or STATE_FILE).read_text(encoding="utf-8"))
    except Exception:
        return {"hidden": [], "at": ""}
    keys = data.get("hidden") if isinstance(data, dict) else None
    return {"hidden": [str(k) for k in keys] if isinstance(keys, list) else [], "at": str(data.get("at") or "")}


def write_state(keys: list, path: Path | None = None) -> None:
    target = path or STATE_FILE
    temp = target.with_name(target.name + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps({"hidden": [str(k) for k in keys], "at": _now()}), encoding="utf-8")
        os.replace(temp, target)
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_keep(path: Path | None = None) -> set[str]:
    try:
        data = json.loads((path or KEEP_FILE).read_text(encoding="utf-8"))
        return {str(x) for x in data} if isinstance(data, list) else set()
    except Exception:
        return set()


def edit_keep(add: set | None = None, remove: set | None = None, path: Path | None = None) -> None:
    """Record the user's explicit 'keep visible' choice, atomically."""
    target = path or KEEP_FILE
    values = read_keep(target)
    values |= {str(x) for x in (add or set())}
    values -= {str(x) for x in (remove or set())}
    temp = target.with_name(target.name + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps(sorted(values)), encoding="utf-8")
        os.replace(temp, target)
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def loopback_show_url(url: str) -> bool:
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "http"
        and host in {"127.0.0.1", "localhost", "::1"}
        and parts.path == SHOW_PATH
        and not parts.username
    )


def applescript_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped + '"'


def miniaturize_script(pid: int, title: str, hide: bool) -> str:
    # Miniaturize keeps the process. Closing the window drops the tunnel.
    flag = "true" if hide else "false"
    lines = [
        'tell application "System Events"',
        f"  tell (first process whose unix id is {int(pid)})",
        f"    set targets to (every window whose name is {applescript_string(title)})",
        '    if (count of targets) is not 1 then error "window changed"',
        '    set minimizedFlag to attribute "AXMinimized" of (item 1 of targets)',
        f"    set value of minimizedFlag to {flag}",
        "    repeat 20 times",
        f"      if (value of minimizedFlag) is {flag} then exit repeat",
        "      delay 0.05",
        "    end repeat",
        f'    if (value of minimizedFlag) is not {flag} then error "window state unchanged"',
    ]
    if not hide:
        lines.append("    set frontmost to true")
    lines.extend(["  end tell", "end tell"])
    return "\n".join(lines)


def parse_window_rows(text: str) -> list[tuple[int, int, bool, str]]:
    rows: list[tuple[int, int, bool, str]] = []
    for line in (text or "").splitlines():
        parts = line.split("\t", 3)
        if len(parts) != 4:
            continue
        try:
            pid = int(parts[0])
            index = int(parts[1])
        except ValueError:
            continue
        rows.append((pid, index, parts[2] == "1", parts[3]))
    return rows


def _split_key(key: str) -> tuple[int, str]:
    pid, _index, title = key.split("\t", 2)
    return int(pid), title


class EmptyWindows:
    def find(self, page_title: str = "") -> list[WindowRef]:
        return []

    def visible(self, window: WindowRef) -> bool:
        return False

    def hide(self, window: WindowRef) -> None:
        raise OSError("this platform has no channel window")

    def show(self, window: WindowRef) -> None:
        raise OSError("this platform has no channel window")


class Win32Windows:
    def __init__(self, api=None):
        self._api = api

    @property
    def api(self):
        if self._api is None:
            self._api = bind_win32()
        return self._api

    def find(self, page_title: str = "") -> list[WindowRef]:
        api = self.api
        u32, k32, enum_proc, wt, ctypes = api.u32, api.k32, api.enum_proc, api.wt, api.ctypes
        rows: list = []

        def exe_path_of(hwnd) -> str:
            pid = wt.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            handle = k32.OpenProcess(0x1000, False, pid.value)
            if not handle:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(520)
                size = wt.DWORD(520)
                k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
                return buf.value
            finally:
                k32.CloseHandle(handle)

        def collect(hwnd, _lparam):
            length = u32.GetWindowTextLengthW(hwnd)
            if length:
                buf = ctypes.create_unicode_buffer(length + 1)
                u32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
                rows.append(
                    (
                        WindowRef(
                            key=str(int(hwnd)),
                            title=title,
                            visible=bool(u32.IsWindowVisible(hwnd)),
                        ),
                        hwnd,
                    )
                )
            return True

        u32.EnumWindows(enum_proc(collect), 0)
        if not page_title:
            return [ref for ref, hwnd in rows if matches_channel(ref.title, exe_path_of(hwnd))]
        return stale_title_fallback(rows, page_title, exe_path_of)

    def visible(self, window: WindowRef) -> bool:
        return bool(self.api.u32.IsWindowVisible(int(window.key)))

    def hide(self, window: WindowRef) -> None:
        # SW_HIDE keeps the window. Closing it drops the tunnel.
        self.api.u32.ShowWindow(int(window.key), SW_HIDE)

    def show(self, window: WindowRef) -> None:
        hwnd = int(window.key)
        self.api.u32.ShowWindow(hwnd, SW_RESTORE)
        self.api.u32.ShowWindow(hwnd, SW_SHOW)
        if not self.visible(window):
            raise OSError("window still hidden")
        self.api.u32.SetForegroundWindow(hwnd)


class DarwinWindows:
    def __init__(self, run=None, exe_of=None):
        self.run = run or run_osascript
        self.exe_of = exe_of or process_command
        self._ax = None

    @property
    def ax(self):
        if self._ax is None:
            from rogmem.mac_window_ax import MacAX

            self._ax = MacAX()
        return self._ax

    def _marked(self, marker: str) -> list[WindowRef]:
        ax = self.ax
        pid = ax.front_pid()
        with ax.windows(pid) as windows:
            matched = [w for w in windows if marker in ax.title(w)]
            if len(matched) != 1:
                return []
            w = matched[0]
            number = ax.number(w)
            if not number or sum(ax.number(other) == number for other in windows) != 1:
                raise OSError("missing durable AX identity")
            return [WindowRef(f"ax:{pid}:{number}", marker, not ax.minimized(w), ax.retain(w))]

    def _set_minimized(self, window: WindowRef, flag: bool) -> None:
        _, pid_text, number_text = window.key.split(":")
        pid, number = int(pid_text), int(number_text)
        ax = self.ax
        element = window.native
        if element is None:
            # Only after restart. Never re-resolve a live reference by title or index.
            with ax.windows(pid) as windows:
                matches = [w for w in windows if ax.number(w) == number]
                if number <= 0 or len(matches) != 1:
                    raise OSError("cannot identify original window")
                element = ax.retain(matches[0])
        if flag and (window.title not in ax.title(element) or ax.minimized(element)):
            raise OSError("window changed")
        if flag or ax.minimized(element):
            ax.set_minimized(element, flag)
        deadline = time.monotonic() + 1
        while ax.minimized(element) != flag:
            if time.monotonic() >= deadline:
                raise OSError("window state unchanged")
            time.sleep(0.03)
        if not flag:
            ax.raise_window(pid, element)

    def find(self, page_title: str = "") -> list[WindowRef]:
        if page_marker(page_title):
            try:
                return self._marked(page_title)
            except PermissionError as exc:
                raise PermissionError("请在系统设置 → 隐私与安全性 → 辅助功能中允许运行本机门口的程序，再重试。") from exc
            except ProcessLookupError as exc:
                raise OSError("未能识别前台应用，请将通道窗口切到前台后重试。") from exc
            except OSError as exc:
                raise OSError("无法取得可靠的窗口恢复编号，未隐藏窗口，请手动最小化。") from exc
        # Legacy desktop shortcut, which does not originate from a browser click.
        try:
            text = self.run(LIST_WINDOWS)
        except OSError:
            return []
        rows: list = []
        commands: dict[int, str] = {}
        for pid, index, miniaturized, title in parse_window_rows(text):
            rows.append(
                (
                    WindowRef(
                        key=f"{pid}\t{index}\t{title}",
                        title=title,
                        visible=not miniaturized,
                    ),
                    pid,
                )
            )

        def exe_of(pid: int) -> str:
            if pid not in commands:
                commands[pid] = self.exe_of(pid)
            return commands[pid]

        if not page_title:
            return [ref for ref, pid in rows if matches_channel(ref.title, exe_of(pid))]
        return stale_title_fallback(rows, page_title, exe_of)

    def visible(self, window: WindowRef) -> bool:
        return window.visible

    def hide(self, window: WindowRef) -> bool:
        if window.key.startswith("ax:"):
            self._set_minimized(window, True)
            return True
        pid, title = _split_key(window.key)
        self.run(miniaturize_script(pid, title, True))
        return True  # the script read AXMinimized back; the enumeration snapshot is stale

    def show(self, window: WindowRef) -> None:
        if window.key.startswith("ax:"):
            self._set_minimized(window, False)
            return
        pid, title = _split_key(window.key)
        self.run(miniaturize_script(pid, title, False))


def live_windows():
    if sys.platform == "win32":
        return Win32Windows()
    if sys.platform == "darwin":
        return DarwinWindows()
    return EmptyWindows()


def run_osascript(script: str) -> str:
    env = os.environ.copy()
    env["LANG"] = "en_US.UTF-8"
    env["LC_ALL"] = "en_US.UTF-8"
    try:
        result = subprocess.run(
            ["osascript", "-"],
            input=script,
            capture_output=True,
            text=True,
            timeout=8,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError("osascript failed") from exc
    if result.returncode != 0:
        raise OSError((result.stderr or "").strip() or "osascript failed")
    return result.stdout or ""


def process_command(pid: int) -> str:
    try:
        result = subprocess.run(
            ["ps", "-p", str(int(pid)), "-ww", "-o", "command="],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (result.stdout or "").strip()


def bind_win32():
    import ctypes
    from ctypes import wintypes as wt

    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    u32.EnumWindows.argtypes = [enum_proc, wt.LPARAM]
    u32.GetWindowTextLengthW.argtypes = [wt.HWND]
    u32.GetWindowTextLengthW.restype = ctypes.c_int
    u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    u32.IsWindowVisible.argtypes = [wt.HWND]
    u32.IsWindowVisible.restype = wt.BOOL
    u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    u32.ShowWindow.restype = wt.BOOL
    u32.SetForegroundWindow.argtypes = [wt.HWND]
    u32.SetForegroundWindow.restype = wt.BOOL
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.OpenProcess.restype = wt.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    k32.CloseHandle.argtypes = [wt.HANDLE]

    class Api:
        pass

    api = Api()
    api.u32 = u32
    api.k32 = k32
    api.enum_proc = enum_proc
    api.wt = wt
    api.ctypes = ctypes
    return api


def restore_hidden(windows) -> int:
    opened = 0
    for window in windows.find():
        if windows.visible(window):
            continue
        windows.show(window)
        opened += 1
    return opened


def any_visible(windows=None) -> bool:
    backend = live_windows() if windows is None else windows
    return any(backend.visible(window) for window in backend.find())


class Concealment:
    """Hide only when asked. The tray icon exists while the page is hidden."""

    def __init__(self, windows, tray, state_path=None, keep_path=None):
        self.windows = windows
        self.tray = tray
        # None means "no durable state" (tests and one-shot helpers). The local
        # door always injects the real paths so a door restart cannot lose the
        # hidden windows or their tray recovery channel.
        self.state_path = state_path
        self.keep_path = keep_path
        self._hidden: list[WindowRef] = []
        self._lock = threading.RLock()

    def adopt(self, keys: list) -> None:
        """Re-attach in-memory knowledge to durable state after a door restart."""
        self._hidden = [WindowRef(key=str(k)) for k in keys]

    def _commit(self, windows: list[WindowRef]) -> bool:
        if self.state_path is not None:
            try:
                write_state([w.key for w in windows], self.state_path)
            except OSError:
                return False
        self._hidden = windows
        return True

    def _keep(self, add: set | None = None, remove: set | None = None) -> None:
        if self.keep_path is not None and sys.platform == "win32":
            edit_keep(add=add, remove=remove, path=self.keep_path)

    def _tray_exited(self) -> None:
        with self._lock:
            if self._hidden and not self.tray.shown:
                self.show()

    def hide(self, page_title: str = "") -> dict:
        with self._lock:
            def failed(detail):
                if not self._hidden and self.tray.shown:
                    self.tray.dismiss()
                return {"ok": False, "hidden": 0, "tray": bool(self.tray.shown), "detail": detail}

            marked = page_marker(page_title)
            missing = "无法唯一确认当前窗口，请保持专窗在前台重试，或手动最小化。"
            try:
                # BrowserWindow may publish the changed document.title asynchronously.
                deadline = time.monotonic() + 0.8
                found = self.windows.find(page_title)
                while marked and not found and time.monotonic() < deadline:
                    time.sleep(0.05)
                    found = self.windows.find(page_title)
            except OSError as exc:
                return failed(str(exc))
            if len(found) != 1:
                return failed(missing)
            window = found[0]
            if marked and not self.windows.visible(window):
                return failed(missing)
            try:
                self.tray.present(self._tray_exited)
                if not self.tray.shown:
                    raise OSError("tray")
            except Exception:
                return failed("托盘图标未就绪，请在当前桌面登录会话中启动本机门口。")
            if marked:
                try:
                    if self.windows.find(page_title) != found:
                        return failed(missing)
                except OSError as exc:
                    return failed(str(exc))
            visible = self.windows.visible(window)
            if marked and not visible:
                return failed(missing)
            # A crash at any point after the native hide must leave a recovery
            # target. A redundant show of a still-visible window is harmless.
            previous = self._hidden
            if not self._commit([w for w in previous if w.key != window.key] + [window]):
                return failed("无法写入恢复记录，未隐藏窗口。请检查 ~/.rogmem 的写入权限和可用空间。")
            if visible:
                try:
                    verified = self.windows.hide(window)
                    if not verified and self.windows.visible(window):
                        self._commit(previous)
                        return failed("系统未隐藏当前窗口，请检查窗口权限或手动最小化。")
                    if not self.tray.shown:
                        raise OSError("tray exited")
                except Exception:
                    try:
                        self.windows.show(window)
                        self._commit(previous)
                    except Exception:
                        pass  # keep the prewritten target for recovery
                    return failed("未确认窗口已隐藏，请检查托盘和系统窗口控制权限。")
            self._keep(remove={window.key})
            return {"ok": True, "hidden": 1, "tray": True, "detail": ""}

    def show(self) -> dict:
        with self._lock:
            opened, remaining = set(), []
            for window in self._hidden:
                try:
                    self.windows.show(window)
                    opened.add(window.key)
                except Exception:
                    remaining.append(window)
            if not self._commit(remaining):
                return {"ok": False, "shown": len(opened), "tray": bool(self.tray.shown),
                        "detail": "恢复记录未能更新，请检查 ~/.rogmem 的写入权限后重试。"}
            if not opened and not remaining and self.keep_path and sys.platform == "win32":
                self._keep(add={w.key for w in self.windows.find() if self.windows.visible(w)})
            else:
                self._keep(add=opened)
            if not remaining:
                self.tray.dismiss()
            return {"ok": not remaining, "shown": len(opened), "tray": bool(self.tray.shown)}


def reconcile(service: Concealment) -> dict:
    """Repair the invariant after a restart: durable state wins over memory."""
    with service._lock:
        keys = read_state(service.state_path)["hidden"]
        if keys:
            service.adopt(keys)
            try:
                service.tray.present(service._tray_exited)
            except Exception:
                pass
            if service.tray.shown:
                return {"ok": True, "hidden": len(keys), "tray": True, "detail": ""}
            service.show()
            return {"ok": False, "hidden": len(service._hidden), "tray": False, "detail": "托盘未能恢复"}
        if service.tray.shown:
            service.tray.dismiss()
        return {"ok": True, "hidden": 0, "tray": False, "detail": ""}


def _terminate(proc) -> None:
    stop = getattr(proc, "terminate", None)
    if stop is None:
        return
    try:
        if getattr(proc, "stdin", None) is not None:
            proc.stdin.close()
            try:
                proc.wait(timeout=0.6)
                return
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            stop()
    except OSError:
        pass


def tray_command(executable: str, show_url: str) -> list[str]:
    exe = executable
    if exe.lower().endswith("pythonw.exe"):
        sibling = Path(exe).with_name("python.exe")
        if sibling.is_file():
            exe = str(sibling)
    return [exe, "-m", "rogmem.channel_conceal", "--tray", show_url]


def spawn_tray(show_url: str) -> subprocess.Popen:
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        # The venv launcher can be the tray's PPID and waits for the tray
        # itself. Only the actual door holds the write end of this pipe.
        kwargs["stdin"] = subprocess.PIPE
        kwargs["env"] = {**os.environ, "ROGMEM_TRAY_OWNER_PIPE": "1"}
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(tray_command(sys.executable, show_url), **kwargs)
    atexit.register(_terminate, proc)
    return proc


class ProcessTray:
    def __init__(self, show_url: str, spawn=None):
        self.show_url = show_url
        self._spawn = spawn or spawn_tray
        self._proc = None

    @property
    def shown(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def present(self, on_exit=None) -> None:
        if not loopback_show_url(self.show_url):
            raise ValueError("tray callback must be the local door")
        if self._proc is not None and self._proc.poll() is None:
            return
        proc = self._spawn(self.show_url)
        try:
            _wait_ready(proc)
        except Exception:
            _terminate(proc)
            raise
        self._proc = proc
        if on_exit is not None:
            def watch_exit():
                proc.wait()
                if getattr(proc, "stdin", None) is not None:
                    proc.stdin.close()
                if self._proc is proc:
                    on_exit()

            threading.Thread(target=watch_exit, daemon=True).start()

    def dismiss(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None or proc.poll() is not None:
            return
        timer = threading.Timer(0.6, _terminate, args=(proc,))
        timer.daemon = True
        timer.start()


def _wait_ready(proc) -> None:
    stream = getattr(proc, "stdout", None)
    if stream is None:
        raise OSError("tray readiness pipe unavailable")
    box: list[bytes] = []

    def read() -> None:
        try:
            box.append(stream.read(1))
        except Exception:
            box.append(b"")

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    thread.join(5)
    if not box or box[0] != b"1" or proc.poll() is not None:
        raise OSError("tray exited")


_service: Concealment | None = None
_service_lock = threading.Lock()


def shared_service(show_url: str) -> Concealment:
    global _service
    with _service_lock:
        if _service is None:
            _service = Concealment(live_windows(), ProcessTray(show_url), STATE_FILE, KEEP_FILE)
        else:
            _service.tray.show_url = show_url
        return _service


def hide_page(show_url: str, page_title: str = "") -> dict:
    if not loopback_show_url(show_url):
        return {"ok": False, "hidden": 0, "tray": False, "detail": ""}
    service = shared_service(show_url)
    return service.hide(page_title)


def show_page() -> dict:
    with _service_lock:
        service = _service
    if service is None:
        service = Concealment(live_windows(), ProcessTray(DOOR + SHOW_PATH), STATE_FILE, KEEP_FILE)
        try:
            reconcile(service)
        except Exception:
            pass
    return service.show()


def post_door(action: str, base: str = DOOR) -> bool:
    path = HIDE_PATH if action == "hide" else SHOW_PATH
    request = urllib.request.Request(base.rstrip("/") + path, data=b"", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    except Exception:
        return False
    return bool(isinstance(body, dict) and body.get("ok"))


def _post(show_url: str) -> bool:
    if not loopback_show_url(show_url):
        return False
    request = urllib.request.Request(show_url, data=b"", method="POST")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=10) as response:
            body = json.loads(response.read().decode("utf-8"))
    except Exception:
        return False
    return bool(isinstance(body, dict) and body.get("ok"))


def _signal_ready() -> None:
    try:
        sys.stdout.buffer.write(b"1")
        sys.stdout.buffer.flush()
    except Exception:
        pass


_TRAY_ASSETS_DIR = Path(__file__).resolve().parent / "assets"
TRAY_ICO_NAME = "tray_icon.ico"
TRAY_MAC_PNG_1X = "tray_icon_18.png"
TRAY_MAC_PNG_2X = "tray_icon_36.png"
_WIN_IMAGE_ICON = 1
_WIN_LR_LOADFROMFILE = 0x0010
_WIN_LR_DEFAULTSIZE = 0x0040
_WIN_SM_CXSMICON = 49
_WIN_SM_CYSMICON = 50
_WIN_IDI_APPLICATION = 32512
_MAC_TRAY_POINT_SIZE = 18.0


def tray_asset_path(name: str) -> Path | None:
    path = _TRAY_ASSETS_DIR / name
    return path if path.is_file() else None


def tray_mac_icon_paths() -> tuple[Path, ...]:
    paths: list[Path] = []
    for name in (TRAY_MAC_PNG_1X, TRAY_MAC_PNG_2X):
        found = tray_asset_path(name)
        if found is not None:
            paths.append(found)
    return tuple(paths)


def _load_win_tray_icon(user32, icon_path: Path | None = None) -> tuple[object, bool]:
    """Load the bundled multi-size ROGMEM .ico, or fall back to IDI_APPLICATION."""
    if icon_path is not None and icon_path.is_file():
        try:
            cx = int(user32.GetSystemMetrics(_WIN_SM_CXSMICON))
            cy = int(user32.GetSystemMetrics(_WIN_SM_CYSMICON))
        except Exception:
            cx = 0
            cy = 0
        flags = _WIN_LR_LOADFROMFILE
        if cx <= 0 or cy <= 0:
            cx = 0
            cy = 0
            flags |= _WIN_LR_DEFAULTSIZE
        try:
            hicon = user32.LoadImageW(None, str(icon_path), _WIN_IMAGE_ICON, cx, cy, flags)
            if hicon:
                return hicon, True
        except Exception:
            pass
    return user32.LoadIconW(None, _WIN_IDI_APPLICATION), False


def _destroy_win_tray_icon(user32, hicon, custom: bool) -> None:
    """Release only custom-loaded HICON handles; never DestroyIcon a shared system icon."""
    if not custom or not hicon:
        return
    try:
        user32.DestroyIcon(hicon)
    except Exception:
        pass


def _load_mac_tray_image(objc, send, ns, png_paths: tuple[Path, ...] | None = None):
    """Build a multi-representation 18pt NSImage (@1x/@2x) preserving ROGMEM brand colors."""
    import ctypes

    class _NSSize(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    candidates = tray_mac_icon_paths() if png_paths is None else png_paths
    existing = [path for path in candidates if path is not None and path.is_file()]
    if not existing:
        return None
    try:
        image_class = objc.objc_getClass(b"NSImage")
        data_class = objc.objc_getClass(b"NSData")
        rep_class = objc.objc_getClass(b"NSBitmapImageRep")
        if not image_class or not data_class or not rep_class:
            return None
        size = _NSSize(_MAC_TRAY_POINT_SIZE, _MAC_TRAY_POINT_SIZE)
        image = send(send(image_class, "alloc"), "initWithSize:", size)
        if not image:
            return None
        added = 0
        for path in existing:
            data = send(data_class, "dataWithContentsOfFile:", ns(str(path)))
            if not data:
                continue
            rep = send(rep_class, "imageRepWithData:", data)
            if not rep:
                continue
            send(rep, "setSize:", size, restype=None)
            send(image, "addRepresentation:", rep, restype=None)
            added += 1
        if added == 0:
            return None
        send(image, "setSize:", size, restype=None)
        send(image, "setTemplate:", ctypes.c_byte(0), restype=None)
        return image
    except Exception:
        return None


def _apply_mac_tray_icon(objc, send, ns, responds, button, png_paths: tuple[Path, ...] | None = None) -> str:
    """Attach the ROGMEM brand icon to the NSStatusBarButton, with smooth fallback."""
    import ctypes

    brand_image = _load_mac_tray_image(objc, send, ns, png_paths=png_paths)
    if button and brand_image:
        send(button, "setImage:", brand_image)
        return "brand"
    image = None
    image_class = objc.objc_getClass(b"NSImage")
    if button and image_class and responds(image_class, "imageWithSystemSymbolName:accessibilityDescription:"):
        image = send(image_class, "imageWithSystemSymbolName:accessibilityDescription:", ns("macwindow"), None)
    if button and image:
        send(image, "setTemplate:", ctypes.c_byte(1))
        send(button, "setImage:", image)
        return "symbol"
    if button:
        send(button, "setTitle:", ns("R"))
    return "title"


def _activate(show_url: str) -> bool:
    # Only the door knows which window this user hid. Never unminimize every
    # client window, or require a second set of accessibility grants for the icon.
    return _post(show_url)


def _win_tray(show_url: str) -> None:
    import ctypes
    from ctypes import wintypes as wt

    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    callback_msg = 0x0400 + 1
    clicked = {0x0202, 0x0203, 0x0205}
    wndproc_t = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wt.UINT),
            ("lpfnWndProc", wndproc_t),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wt.HINSTANCE),
            ("hIcon", wt.HICON),
            ("hCursor", wt.HANDLE),
            ("hbrBackground", wt.HBRUSH),
            ("lpszMenuName", wt.LPCWSTR),
            ("lpszClassName", wt.LPCWSTR),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("hWnd", wt.HWND),
            ("uID", wt.UINT),
            ("uFlags", wt.UINT),
            ("uCallbackMessage", wt.UINT),
            ("hIcon", wt.HICON),
            ("szTip", wt.WCHAR * 128),
            ("dwState", wt.DWORD),
            ("dwStateMask", wt.DWORD),
            ("szInfo", wt.WCHAR * 256),
            ("uVersion", wt.UINT),
            ("szInfoTitle", wt.WCHAR * 64),
            ("dwInfoFlags", wt.DWORD),
            ("guidItem", wt.BYTE * 16),
            ("hBalloonIcon", wt.HICON),
        ]

    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wt.ATOM
    user32.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
    ]
    user32.CreateWindowExW.restype = wt.HWND
    kernel32.GetModuleHandleW.restype = wt.HINSTANCE
    user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
    user32.LoadIconW.restype = wt.HICON
    user32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
    user32.LoadImageW.restype = wt.HANDLE
    user32.DestroyIcon.argtypes = [wt.HICON]
    user32.DestroyIcon.restype = wt.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wt.BOOL

    state: dict = {}

    def retire():
        icon = state.pop("icon", None)
        if icon is not None:
            shell32.Shell_NotifyIconW(2, ctypes.byref(icon))
        custom_hicon = state.pop("custom_hicon", None)
        _destroy_win_tray_icon(user32, custom_hicon, custom_hicon is not None)
        os_exit()

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == callback_msg and lparam in clicked and _activate(show_url):
            retire()
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = wndproc_t(wndproc)
    state["proc"] = proc
    instance = kernel32.GetModuleHandleW(None)
    window_class = WNDCLASSW()
    window_class.lpfnWndProc = proc
    window_class.hInstance = instance
    window_class.lpszClassName = "RogmemChannelTray"
    if not user32.RegisterClassW(ctypes.byref(window_class)):
        _abandon_tray()
        return
    hwnd = user32.CreateWindowExW(
        0, "RogmemChannelTray", "ROGMEM", 0, 0, 0, 0, 0, wt.HWND(-3), None, instance, None
    )
    if not hwnd:
        _abandon_tray()
        return
    icon = NOTIFYICONDATAW()
    icon.cbSize = ctypes.sizeof(icon)
    icon.hWnd = hwnd
    icon.uID = 1
    icon.uFlags = 1 | 2 | 4
    icon.uCallbackMessage = callback_msg
    hicon, custom_icon = _load_win_tray_icon(user32, tray_asset_path(TRAY_ICO_NAME))
    icon.hIcon = hicon
    icon.szTip = "ROGMEM"
    if not shell32.Shell_NotifyIconW(0, ctypes.byref(icon)):
        _destroy_win_tray_icon(user32, hicon, custom_icon)
        _abandon_tray()
        return
    state["icon"] = icon
    state["custom_hicon"] = hicon if custom_icon else None
    _watch_parent(retire)
    _signal_ready()
    message = wt.MSG()
    while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(message))
        user32.DispatchMessageW(ctypes.byref(message))


def os_exit() -> None:
    os._exit(0)


def _abandon_tray() -> None:
    try:
        sys.stdout.close()
    except Exception:
        pass
    os._exit(1)


def _mac_tray(show_url: str) -> None:
    import ctypes
    import ctypes.util

    objc_path = ctypes.util.find_library("objc")
    appkit_path = ctypes.util.find_library("AppKit") or "/System/Library/Frameworks/AppKit.framework/AppKit"
    if not objc_path:
        _abandon_tray()
        return
    objc = ctypes.cdll.LoadLibrary(objc_path)
    ctypes.cdll.LoadLibrary(appkit_path)
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.objc_allocateClassPair.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
    objc.objc_allocateClassPair.restype = ctypes.c_void_p
    objc.class_addMethod.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
    objc.class_addMethod.restype = ctypes.c_bool
    objc.objc_registerClassPair.argtypes = [ctypes.c_void_p]

    def sel(name: str):
        return objc.sel_registerName(name.encode())

    def send(obj, selector: str, *args, restype=ctypes.c_void_p):
        types: list = [ctypes.c_void_p, ctypes.c_void_p]
        values = []
        for arg in args:
            if arg is None:
                types.append(ctypes.c_void_p)
                values.append(None)
            elif isinstance(arg, bool):
                types.append(ctypes.c_byte)
                values.append(1 if arg else 0)
            elif isinstance(arg, int):
                types.append(ctypes.c_long)
                values.append(arg)
            elif isinstance(arg, bytes):
                types.append(ctypes.c_char_p)
                values.append(arg)
            elif isinstance(arg, float):
                types.append(ctypes.c_double)
                values.append(arg)
            else:
                types.append(type(arg))
                values.append(arg)
        prototype = ctypes.CFUNCTYPE(restype, *types)
        return prototype(("objc_msgSend", objc))(obj, sel(selector), *values)

    def responds(obj, name: str) -> bool:
        prototype = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
        return bool(prototype(("objc_msgSend", objc))(obj, sel("respondsToSelector:"), sel(name)))

    def ns(text: str):
        return send(send(objc.objc_getClass(b"NSString"), "alloc"), "initWithUTF8String:", text.encode())

    pool = send(send(objc.objc_getClass(b"NSAutoreleasePool"), "alloc"), "init")
    app = send(objc.objc_getClass(b"NSApplication"), "sharedApplication")
    send(app, "setActivationPolicy:", 1)  # accessory: menu bar only
    item = send(send(objc.objc_getClass(b"NSStatusBar"), "systemStatusBar"), "statusItemWithLength:", -1.0)
    if not item:
        _abandon_tray()
        return
    item = send(item, "retain")
    button = send(item, "button")
    if not button:
        _abandon_tray()
        return
    _apply_mac_tray_icon(objc, send, ns, responds, button)
    if button:
        send(button, "setToolTip:", ns("ROGMEM"))

    pair = objc.objc_allocateClassPair(objc.objc_getClass(b"NSObject"), b"RogmemTrayTarget", 0)
    if not pair:
        _abandon_tray()
        return
    clicked = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)

    def on_click(_self, _cmd, _sender):
        if _activate(show_url):
            os_exit()

    callback = clicked(on_click)
    if not objc.class_addMethod(pair, sel("click:"), ctypes.cast(callback, ctypes.c_void_p), b"v@:@"):
        _abandon_tray()
        return
    objc.objc_registerClassPair(pair)
    target = send(send(pair, "alloc"), "init")
    send(button, "setTarget:", target)
    send(button, "setAction:", ctypes.c_void_p(sel("click:")))
    if not target or send(button, "target") != target or send(button, "action") != sel("click:"):
        _abandon_tray()
        return
    _mac_tray.keep = (callback, target, item, pool)
    _signal_ready()
    send(app, "run")


def _parent_alive(pid: int) -> bool:
    """Is the door that spawned this tray still alive? Never let a tray outlive it."""
    if pid <= 0:
        return True
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes as wt

            k32 = ctypes.windll.kernel32
            k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            k32.OpenProcess.restype = wt.HANDLE
            k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
            k32.CloseHandle.argtypes = [wt.HANDLE]
            handle = k32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = wt.DWORD()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return os.getppid() == pid
    except OSError:
        return False


def _watch_parent(on_exit=os_exit) -> None:
    """A guardian recycling the door must not leave an orphan tray icon behind."""
    pid = os.getppid()

    def watch() -> None:
        if os.environ.get("ROGMEM_TRAY_OWNER_PIPE") == "1":
            try:
                while os.read(0, 1):
                    pass
            except OSError:
                pass  # broken pipe: the owner is gone
        else:
            # macOS and older doors that launch without a lifetime pipe.
            while _parent_alive(pid):
                threading.Event().wait(1)
        on_exit()

    threading.Thread(target=watch, daemon=True).start()


def run_tray(show_url: str) -> None:
    if not loopback_show_url(show_url):
        return
    if sys.platform == "win32":
        _win_tray(show_url)
    elif sys.platform == "darwin":
        _watch_parent()
        _mac_tray(show_url)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or args[0] != "--tray" or not loopback_show_url(args[1]):
        return 2
    run_tray(args[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
