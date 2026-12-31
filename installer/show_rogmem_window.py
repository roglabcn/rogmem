"""Toggle the 极空间 ROGMEM remote-access window from the desktop.

The page button hides it and leaves a tray icon. This shortcut asks the local
door to do the same, so Windows and Mac share that path. Closing the window
still kills the tunnel.
"""
from __future__ import annotations

import ctypes
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rogmem.channel_conceal import any_visible, applescript_string, live_windows, post_door, restore_hidden


def notify(text: str) -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(0, text, "ROGMEM", 0x40)
        except Exception:
            pass
        return
    if sys.platform != "darwin":
        return
    shown = text.replace("\r", " ").replace("\n", " ")
    subprocess.run(
        ["osascript", "-e", f'display dialog {applescript_string(shown)} with title "ROGMEM" buttons {{"好"}} default button 1'],
        check=False,
    )


def main() -> int:
    windows = live_windows()
    try:
        found = windows.find()
    except OSError:
        found = []
    if not found:
        notify("没找到 ROGMEM 远程访问窗口。请先在极空间里点一次「远程访问 → ROGMEM」。")
        return 1
    if any_visible(windows):
        if post_door("hide"):
            notify("已隐藏。点系统托盘图标可重新打开。不要点 × 关闭窗口。")
            return 0
        notify("本机门口没有在运行，窗口仍在。")
        return 1
    try:
        restore_hidden(windows)
    except OSError:
        notify("没有把窗口打开。")
        return 1
    post_door("show")
    notify("已重新打开。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
