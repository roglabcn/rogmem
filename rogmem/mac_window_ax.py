"""Small, dependency-free AX binding for the Mac door, never loaded by the hub."""
from __future__ import annotations

import ctypes as c
import subprocess
import weakref
from contextlib import contextmanager


class MacAX:
    def __init__(self):
        ax = c.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ref, error = c.c_void_p, c.c_int32

        def bind(lib, name, result, *args):
            fn = getattr(lib, name)
            fn.argtypes, fn.restype = args, result
            return fn

        self._trusted = bind(ax, "AXIsProcessTrusted", c.c_bool)
        self._app = bind(ax, "AXUIElementCreateApplication", ref, c.c_int32)
        # Optional bridge for restart recovery only. Live actions use the AX element itself.
        self._number = (bind(ax, "_AXUIElementGetWindow", error, ref, c.POINTER(c.c_uint32))
                        if hasattr(ax, "_AXUIElementGetWindow") else None)
        self._copy = bind(ax, "AXUIElementCopyAttributeValue", error, ref, ref, c.POINTER(ref))
        self._set = bind(ax, "AXUIElementSetAttributeValue", error, ref, ref, ref)
        self._action = bind(ax, "AXUIElementPerformAction", error, ref, ref)
        self._retain = bind(cf, "CFRetain", ref, ref)
        self._release = bind(cf, "CFRelease", None, ref)
        self._type = bind(cf, "CFGetTypeID", c.c_ulong, ref)
        self._number_type = bind(cf, "CFNumberGetTypeID", c.c_ulong)()
        self._integer = bind(cf, "CFNumberGetValue", c.c_bool, ref, c.c_long, c.POINTER(c.c_int64))
        self._count = bind(cf, "CFArrayGetCount", c.c_long, ref)
        self._at = bind(cf, "CFArrayGetValueAtIndex", ref, ref, c.c_long)
        self._string = bind(cf, "CFStringCreateWithCString", ref, ref, c.c_char_p, c.c_uint32)
        self._text = bind(cf, "CFStringGetCString", c.c_bool, ref, c.c_char_p, c.c_long, c.c_uint32)
        self._true = ref.in_dll(cf, "kCFBooleanTrue").value
        self._false = ref.in_dll(cf, "kCFBooleanFalse").value

    @contextmanager
    def _owned(self, obj):
        if not obj:
            raise OSError("missing AX object")
        try:
            yield obj
        finally:
            self._release(obj)

    def _key(self, key):
        return self._owned(self._string(None, key, 0x08000100))  # kCFStringEncodingUTF8

    def _attribute(self, obj, key):
        value = c.c_void_p()
        with self._key(key) as name:
            error = self._copy(obj, name, c.byref(value))
        if error == -25211:  # kAXErrorAPIDisabled
            raise PermissionError("accessibility permission required")
        if error:
            raise OSError(f"{key!r}: AX error {error}")
        return self._owned(value.value)

    def front_pid(self) -> int:
        if not self._trusted():
            raise PermissionError("accessibility permission required")
        # NSWorkspace caches the foreground app in a process without an AppKit
        # event loop. Each lookup gets a fresh workspace, including the check
        # after the icon starts. Only this door reads or changes AX windows.
        script = "ObjC.import('Cocoa'); $.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier"
        try:
            result = subprocess.run(
                ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
                capture_output=True, timeout=3, check=True,
            )
            pid = int(result.stdout.strip())
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            raise ProcessLookupError("frontmost application unavailable") from exc
        if not 0 < pid <= 0x7fffffff:
            raise ProcessLookupError("invalid frontmost application pid")
        return pid

    @contextmanager
    def windows(self, pid):
        # The individual window references are borrowed from this array.
        if not self._trusted():
            raise PermissionError("accessibility permission required")
        with self._owned(self._app(pid)) as app, self._attribute(app, b"AXWindows") as windows:
            yield [self._at(windows, i) for i in range(self._count(windows))]

    def retain(self, window):
        retained = c.c_void_p(self._retain(window))
        weakref.finalize(retained, self._release, retained.value)
        return retained

    def title(self, window) -> str:
        text = c.create_string_buffer(8192)
        try:
            with self._attribute(window, b"AXTitle") as title:
                if self._text(title, text, len(text), 0x08000100):
                    return text.value.decode("utf-8")
        except PermissionError:
            raise
        except OSError:
            pass  # another window of the same app may have no title
        return ""

    def number(self, window) -> int:
        try:
            with self._attribute(window, b"AXWindowNumber") as value:
                n = c.c_int64()
                if self._type(value) == self._number_type and self._integer(value, 4, c.byref(n)) and n.value > 0:
                    return n.value  # kCFNumberSInt64Type
        except PermissionError:
            raise
        except OSError:
            pass
        number = c.c_uint32()
        if not self._number or self._number(window, c.byref(number)):
            return 0
        return number.value

    def minimized(self, window) -> bool:
        with self._attribute(window, b"AXMinimized") as flag:
            if flag not in (self._true, self._false):
                raise OSError("invalid AXMinimized")
            return flag == self._true

    def set_minimized(self, window, flag):
        with self._key(b"AXMinimized") as name:
            if self._set(window, name, self._true if flag else self._false):
                raise OSError("cannot set AXMinimized")

    def raise_window(self, pid, window):
        # Raising is best-effort; a focus restriction is not a failed restore.
        with self._owned(self._app(pid)) as app, self._key(b"AXFrontmost") as front, self._key(b"AXRaise") as action:
            self._set(app, front, self._true)
            self._action(window, action)
