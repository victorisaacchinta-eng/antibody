"""The dashboard loop must survive a tick that raises, instead of ending and freezing the page."""

import asyncio
import logging

import pytest

import main
from engine import Engine
from sim import World


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(main, "engine", Engine())
    monkeypatch.setattr(main, "world", World())
    monkeypatch.setattr(main, "injected", {})


class _Stop(BaseException):
    """Ends the endless loop from the patched sleep."""


def test_loop_keeps_running_after_a_failed_tick(monkeypatch, caplog):
    real_tick, calls, sent = main.engine.tick, [], []

    def tick(now):
        calls.append(now)
        if len(calls) == 1:
            raise ValueError("bad tick")
        return real_tick(now)

    class Socket:
        async def send_json(self, payload):
            sent.append(payload)

    async def sleep(_):
        if len(calls) == 2:
            raise _Stop

    monkeypatch.setattr(main.engine, "tick", tick)
    monkeypatch.setattr(main, "sockets", {Socket()})
    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    with caplog.at_level(logging.ERROR, logger="antibody"), pytest.raises(_Stop):
        asyncio.run(main.loop())

    assert len(sent) == 1 and "services" in sent[0]
    assert "bad tick" in caplog.text
    assert not main.lock.locked()
