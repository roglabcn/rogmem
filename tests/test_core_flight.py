"""Opening reads share one flight. A packet already in hand is not a timeout."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from rogmem import app


def _clear() -> None:
    with app._core_state_lock:
        app._core_kept.clear()
        app._core_flights.clear()


def test_one_opening_is_read_once():
    _clear()
    calls = {"n": 0}
    started = threading.Event()
    release = threading.Event()

    def run(budget, project, before):
        calls["n"] += 1
        started.set()
        assert release.wait(2)
        return "shared"

    original = app._run_core
    app._run_core = run
    try:
        async def both():
            return await asyncio.gather(
                app._answer_core(0, "share", ""),
                app._answer_core(0, "share", ""),
            )

        worker = threading.Thread(target=lambda: release.set() if started.wait(2) else None)
        worker.start()
        first, second = asyncio.run(both())
        worker.join(2)
        assert first == second == "shared"
        assert calls["n"] == 1
        again = asyncio.run(app._answer_core(0, "share", ""))
        assert again == "shared"
        assert calls["n"] == 1
    finally:
        release.set()
        app._run_core = original
        _clear()


def test_a_kept_packet_does_not_wait_on_a_slow_reread():
    _clear()
    key = app._core_identity(0, "kept", "")
    app._core_kept[key] = (time.time() - app._CORE_FRESH - 5, "already")
    release = threading.Event()

    def run(budget, project, before):
        assert release.wait(2)
        return "fresh"

    original = app._run_core
    app._run_core = run
    try:
        started = time.monotonic()
        got = asyncio.run(app._answer_core(0, "kept", ""))
        assert got == "already"
        assert time.monotonic() - started < 0.5
    finally:
        release.set()
        app._run_core = original
        _clear()


def test_core_times_out_only_when_nothing_is_kept(monkeypatch):
    _clear()
    monkeypatch.setattr(app, "_CORE_DEADLINE", 0.2)
    release = threading.Event()

    def run(budget, project, before):
        release.wait(2)
        return "late"

    original = app._run_core
    app._run_core = run
    try:
        with pytest.raises(RuntimeError, match="core timed out"):
            asyncio.run(app._answer_core(0, "nothing-kept", ""))
    finally:
        release.set()
        deadline = time.time() + 3
        while time.time() < deadline:
            with app._core_state_lock:
                pending = [item for item in app._core_flights.values() if not item.done()]
            if not pending:
                break
            time.sleep(0.02)
        app._run_core = original
        _clear()
