"""Condor restarting must not stop the bots its sessions deployed."""

import asyncio
import types

from condor.agents.engine import TickEngine
from condor.runtime.loops import LoopSupervisor


class _Bots:
    def __init__(self):
        self.stopped = []

    async def get_active_bots_status(self):
        return {"data": {"acme-scalper-20261223": {}}}

    async def stop_and_archive_bot(self, name, **_):
        self.stopped.append(name)


def _engine(bots):
    engine = object.__new__(TickEngine)
    engine.agent_id = "acme.scalper_1"
    engine._shutting_down = False
    engine._running = True
    engine._task = None
    engine.ledger = types.SimpleNamespace(bases=lambda: ["acme-scalper"])

    async def _get_client():
        return types.SimpleNamespace(bot_orchestration=bots)

    async def _finish(state, reason):
        engine._running = False

    engine._get_client = _get_client
    engine._finish = _finish
    return engine


def _supervisor(engine, monkeypatch):
    supervisor = LoopSupervisor()
    supervisor._engines = {engine.agent_id: engine}
    monkeypatch.setattr(supervisor, "record", lambda *a, **k: None)
    return supervisor


def test_a_process_shutdown_leaves_the_bots_running(monkeypatch):
    bots = _Bots()
    engine = _engine(bots)
    asyncio.run(_supervisor(engine, monkeypatch).stop_all())
    assert not engine._running
    assert bots.stopped == []


def test_an_owner_stop_stops_the_bots(monkeypatch):
    bots = _Bots()
    engine = _engine(bots)
    asyncio.run(_supervisor(engine, monkeypatch).stop(engine.agent_id))
    assert bots.stopped == ["acme-scalper-20261223"]
