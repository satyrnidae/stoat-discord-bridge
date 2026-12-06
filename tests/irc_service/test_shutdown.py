"""close() must actually stop the IRC reactor thread.

irc's `process_forever()` has no exit condition and `_on_disconnect` schedules
a reconnect, so disconnecting alone left `start()` blocked in the executor
forever. `asyncio.run()` then hung in `shutdown_default_executor()` after any
other sender crashed: no traceback, no exit, no Docker restart.
"""

from __future__ import annotations

import threading

import pytest

from .conftest import _make_sender, FakeConnection, _patch_connection


async def test_close_stops_reactor_loop(monkeypatch):
    sender = _make_sender()
    client = sender._client
    monkeypatch.setattr(client, "_connect", lambda: None)

    thread = threading.Thread(target=client.start, daemon=True)
    thread.start()
    assert thread.is_alive()

    _patch_connection(monkeypatch, sender, FakeConnection(connected=False))
    await sender.close()

    thread.join(timeout=3)
    assert not thread.is_alive()


async def test_no_reconnect_after_close(monkeypatch):
    sender = _make_sender()
    client = sender._client
    reconnects: list[object] = []
    monkeypatch.setattr(client.recon, "run", lambda bot: reconnects.append(bot))

    _patch_connection(monkeypatch, sender, FakeConnection(connected=False))
    await sender.close()
    client._on_disconnect(None, None)

    assert reconnects == []
