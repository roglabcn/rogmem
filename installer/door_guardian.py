"""rogmem door guardian — hosted by Windows Task Scheduler, independent of any host.

Only health probes, entrance discovery and process re-launch. No keys, no memory
data, no production port/hub changes, no re-enrollment. Runs forever; when the
door dies (host closed, crash) it re-launches it, re-discovers the hub entrance
when the NAS tunnel port drifts, and recycles a wedged forwarder whose listener
is alive but no longer answers /healthz.

The tunnel window is the user's. This loop does not hide or show it; the page
button does. Closing that window still kills the tunnel, so the guardian never
closes it either.

High-level fix (12-03, after reflecting on Plan A):
  * LAYERING. A missing hub entrance is an EXTERNAL fault (the tunnel window was
    closed, NAS rebooting, user has not clicked remote access yet). It is never
    a reason to kill our own 18780 forwarder. Only an INTERNAL fault — listener
    alive, /healthz wedged, entrance still reachable — justifies recycling. The
    old code mixed the two and could take 18780 down for the entire window in
    which the tunnel was being re-opened.
  * POLICY IS PURE. decide() / streak_after() have no side effects, so the
    layering is regression-testable instead of being inferred from a log.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent  # deployed as ~/.rogmem/door_guardian.py
ROGMEM = HOME / ".rogmem"
HUB_FILE = ROGMEM / "hub"
ENTRANCES = ROGMEM / "entrances.json"
LOG = ROGMEM / "door_guardian.log"
DOOR_LOG = ROGMEM / "door.log"
LOCK = ROGMEM / "door_guardian.lock"

DOOR_PORT = 18780
SCAN_START, SCAN_END = 10000, 10050
CHECK_INTERVAL = 20
PROBE_TIMEOUT = 4.0
SCAN_TIMEOUT = 0.6
LOG_MAX = 1024 * 1024
DOOR_LOG_MAX = 512 * 1024
LAUNCH_COOLDOWN = 25  # never spawn more than one door per cooldown window
BUSY_STUCK_LIMIT = 5  # net unhealthy checks (a healthy probe decays by 1) => recycle a wedged door
WAIT_LOG_EVERY = 15   # cycles between "waiting for entrance" lines (5 min), avoid log spam

# The guardian runs under pythonw.exe (no console); the door child should use
# the matching python.exe so stdout/stderr can be redirected to door.log.
# Override with ROGMEM_PYTHON when the interpreter lives somewhere else.
PY = os.environ.get("ROGMEM_PYTHON") or sys.executable.replace("pythonw.exe", "python.exe")
DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log(msg: str) -> None:
    try:
        if LOG.is_file() and LOG.stat().st_size > LOG_MAX:
            LOG.replace(LOG.with_suffix(".log.1"))
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {msg}\n")
    except OSError:
        pass


def write_json_atomic(path: Path, value) -> None:
    """Replace a small state file without ever exposing a half-written JSON doc."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(value), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def read_hwnd_set(path: Path) -> set[int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {int(x) for x in data} if isinstance(data, list) else set()
    except Exception:
        return set()


def probe(base: str, timeout: float = PROBE_TIMEOUT) -> dict | None:
    """GET /healthz. Returns the parsed body or None. Never raises."""
    try:
        req = urllib.request.Request(
            base.rstrip("/") + "/healthz", headers={"Accept": "application/json"}
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8-sig"))
    except Exception:
        return None


def remembered_hub() -> str:
    try:
        return HUB_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def same_hub(data: dict | None, hub: str) -> bool:
    if not isinstance(data, dict):
        return False
    if not hub:
        return data.get("service") == "rogmem"
    return data.get("service") == "rogmem" and data.get("hub") == hub


def find_entrance(hub: str) -> str:
    """The NAS tunnel port drifts on reboot. Re-discover it by hub identity."""
    try:
        remembered = json.loads(ENTRANCES.read_text(encoding="utf-8"))
    except Exception:
        remembered = []
    candidates = [str(x) for x in remembered if isinstance(x, str)] if isinstance(remembered, list) else []
    candidates += [f"http://127.0.0.1:{p}" for p in range(SCAN_START, SCAN_END + 1)]
    seen: set[str] = set()
    for base in candidates:
        b = base.rstrip("/")
        if b in seen:
            continue
        seen.add(b)
        data = probe(b, SCAN_TIMEOUT if b not in candidates[:len(remembered)] else PROBE_TIMEOUT)
        if same_hub(data, hub):
            return b
    return ""


def remember(origin: str) -> None:
    """Keep only the one live entrance: extra entries cause multi-hop response splicing."""
    write_json_atomic(ENTRANCES, [origin])


def current_origin() -> str:
    """The entrance the running door was launched with (single entry by contract)."""
    try:
        remembered = json.loads(ENTRANCES.read_text(encoding="utf-8"))
        return str(remembered[0]) if isinstance(remembered, list) and remembered else ""
    except Exception:
        return ""


def port_open() -> bool:
    """Is anything still listening on 18780? Separates a dead door from a busy one."""
    try:
        with socket.create_connection(("127.0.0.1", DOOR_PORT), timeout=1.0):
            return True
    except OSError:
        return False


def door_state(hub: str) -> str:
    """healthy | busy | dead.

    A large core packet or a forwarding exception can make /healthz time out
    while the door is very much alive. Re-launching then only spawns a doomed
    second forwarder that fails to bind 18780. Only a missing listener is dead.
    """
    if same_hub(probe(f"http://127.0.0.1:{DOOR_PORT}"), hub):
        return "healthy"
    return "busy" if port_open() else "dead"


def decide(state: str, origin: str, current: str, streak: int, cooldown_ok: bool) -> str:
    """Pure policy, no side effects. Returns one action for this cycle.

    The layering is the whole point:

    * ``origin == ""`` — the hub entrance is unreachable. This is EXTERNAL. The
      door is innocent; killing it would take 18780 down exactly when the user
      is about to re-open remote access. Never kill, never launch, just wait.
    * ``origin != current`` — the tunnel drifted to a new port. Swap the door.
    * ``state == "dead"`` and entrance exists — our own process died. Launch.
    * ``state == "busy"`` for long enough AND the entrance is reachable — this
      is INTERNAL (wedged forwarder). Recycle.
    * healthy — do nothing.
    """
    if not origin:
        return "wait_entrance"
    if origin != current:
        return "swap"
    if state == "dead":
        return "launch" if cooldown_ok else "noop"
    if state == "busy" and streak >= BUSY_STUCK_LIMIT:
        return "recycle"
    return "noop"


def streak_after(state: str, action: str, streak: int) -> int:
    """Unhealthy evidence counts ONLY against an internal fault.

    While waiting for an external entrance, /healthz failures say nothing about
    the door. Accumulating them would make the first blip after the tunnel comes
    back look like a long-lived wedge and trigger an immediate recycle.
    """
    if action == "wait_entrance":
        return 0
    if state == "healthy":
        return max(0, streak - 1)
    return streak + 1


def launch(origin: str, hub: str) -> None:
    args = [PY, "-m", "rogmem", "channel", "--origin", origin, "--session"]
    if hub:
        args += ["--hub", hub]
    try:
        # The door emits noisy forward-layer tracebacks. It MUST NOT share the
        # guardian log: a child inheriting that fd writes from its own file
        # position and overwrites guardian events (that is why "launched door"
        # used to disappear). Give it a separate, size-capped file instead.
        if DOOR_LOG.is_file() and DOOR_LOG.stat().st_size > DOOR_LOG_MAX:
            DOOR_LOG.write_bytes(b"")
        with DOOR_LOG.open("ab") as out:
            subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                cwd=str(HOME),
                creationflags=DETACHED,
                close_fds=True,
            )
        log(f"launched door -> {origin}")
    except Exception as e:
        log(f"launch failed: {type(e).__name__}: {e}")


def door_pid() -> int:
    """PID listening on 18780, via netstat (stdlib only, no psutil dependency)."""
    try:
        res = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, text=True, timeout=8, creationflags=NO_WINDOW,
        )
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[-2].upper() == "LISTENING" and parts[1].endswith(f":{DOOR_PORT}"):
                return int(parts[-1])
    except Exception:
        pass
    return 0


def kill_stuck_door() -> bool:
    """Recycle a wedged forwarder so a fresh one can own 18780."""
    pid = door_pid()
    if not pid:
        return False
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True, timeout=8, creationflags=NO_WINDOW,
        )
        log(f"killed stuck door pid={pid}")
        return True
    except Exception as e:
        log(f"kill stuck door failed: {type(e).__name__}: {e}")
        return False


def single_instance() -> bool:
    """Only one guardian. A stale lock from a dead process is reclaimed by mtime."""
    if os.name != "nt":
        return True
    import msvcrt

    try:
        fh = LOCK.open("a+b")
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        globals()["_LOCK_FH"] = fh
        return True
    except OSError:
        return False


def piggyback_incidents(home: Path | None = None, *, timeout: float = 2.0, opener=None) -> int:
    """Piggyback-upload any pending local black-box host incidents when hub is reachable."""
    try:
        from rogmem.host_incidents import piggyback_upload

        return piggyback_upload(home or Path.home(), timeout=timeout, opener=opener)
    except Exception:
        return 0


def _record_hub_unreachable(home: Path | None = None, *, target_url: str = "", detail: str = "") -> None:
    try:
        from rogmem.host_incidents import record_incident

        record_incident(
            home or Path.home(),
            host_name="door_guardian",
            error_category="connection_failed",
            error_code="HUB_UNREACHABLE",
            target_url=target_url,
            detail=detail,
        )
    except Exception:
        return


def run() -> None:
    hub = remembered_hub()
    log(f"guardian start pid={os.getpid()} hub_known={bool(hub)}")
    unhealthy_streak = 0
    last_launch = 0.0
    last_piggyback = 0.0
    last_state = ""
    wait_cycles = 0
    while True:
        try:
            state = door_state(hub)
            if state != last_state:
                log(f"door state -> {state}")
                last_state = state

            # find_entrance() probes the remembered one first, so a healthy
            # cycle costs one local request; the 10000-10050 sweep only runs
            # when that entrance is gone.
            origin = find_entrance(hub)
            action = decide(
                state, origin, current_origin(), unhealthy_streak,
                time.monotonic() - last_launch >= LAUNCH_COOLDOWN,
            )
            triggered_streak = unhealthy_streak
            unhealthy_streak = streak_after(state, action, unhealthy_streak)

            if action == "wait_entrance":
                # EXTERNAL fault. Do NOT kill or re-launch the door: 18780 must
                # stay listening so the first request after the tunnel returns
                # is served immediately. Log sparingly.
                wait_cycles += 1
                if wait_cycles == 1 or wait_cycles % WAIT_LOG_EVERY == 0:
                    log(f"waiting for hub entrance (door {state}, {wait_cycles} cycles); door untouched")
                    _record_hub_unreachable(target_url=current_origin(), detail=f"door={state} cycles={wait_cycles}")
            elif action == "swap":
                log(f"entrance drift -> {origin}")
                remember(origin)
                if state != "dead":
                    kill_stuck_door()
                    time.sleep(1.5)
                launch(origin, hub)
                last_launch = time.monotonic()
                last_state = ""
                wait_cycles = 0
            elif action == "launch":
                remember(origin)
                launch(origin, hub)
                last_launch = time.monotonic()
                wait_cycles = 0
            elif action == "recycle":
                # INTERNAL fault only: entrance reachable, listener alive,
                # /healthz wedged long enough. Recycle and re-launch.
                log(f"door wedged after {triggered_streak} unhealthy checks (entrance {origin} reachable), recycling")
                kill_stuck_door()
                unhealthy_streak = 0
                time.sleep(1.5)
                remember(origin)
                launch(origin, hub)
                last_launch = time.monotonic()
                wait_cycles = 0
            else:  # noop
                wait_cycles = 0
                if origin and (time.monotonic() - last_piggyback >= 60.0):
                    piggyback_incidents()
                    last_piggyback = time.monotonic()
        except Exception as e:
            log(f"loop error: {type(e).__name__}: {e}")
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    if not single_instance():
        log("another guardian holds the lock, exit")
        sys.exit(0)
    try:
        run()
    except Exception as e:
        log(f"fatal: {type(e).__name__}: {e}")
