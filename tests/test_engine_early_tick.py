"""A running loop can be woken before its next scheduled tick (implementation 01).

The engine's ``_tick`` is replaced by a recorder, and the loop's frequency is an
hour, so any second tick a test sees within a second was an early one.
"""

import asyncio
import time

import pytest

from condor.agents import engine as engine_module
from condor.agents.prompts import build_wake_section
from condor.agents.risk import RiskState


class _FakeSupervisor:
    def record(self, *args, **kwargs):
        pass

    def record_tick(self, *args, **kwargs):
        pass

    def register(self, *args, **kwargs):
        pass

    def all(self):
        return {}


@pytest.fixture(autouse=True)
def _no_supervisor(monkeypatch):
    monkeypatch.setattr(engine_module, "_supervisor", lambda: _FakeSupervisor())


def _engine(tmp_path, monkeypatch, **config):
    from condor.agents.agent import Agent
    from condor.agents.engine import TickEngine
    from condor.agents.strategy import Strategy

    monkeypatch.setenv("CONDOR_AGENTS_ROOT", str(tmp_path / "agents"))
    monkeypatch.setenv("CONDOR_REPORTS_DIR", str(tmp_path / "reports"))
    strategy = Strategy(agent_slug="brigado", name="Grid")
    strategy.home.mkdir(parents=True, exist_ok=True)
    return TickEngine(
        agent=Agent(slug="brigado", name="Brigado"),
        strategy=strategy,
        config={"execution_mode": "loop", **config},
        chat_id=1,
        user_id=1,
    )


def _record_ticks(engine, monkeypatch) -> list[tuple[float, str]]:
    """Replace ``_tick`` with a recorder of (start time, trigger)."""
    ticks: list[tuple[float, str]] = []

    async def fake_tick():
        engine._last_tick_at = time.time()
        ticks.append((time.monotonic(), engine._tick_trigger))

    monkeypatch.setattr(engine, "_tick", fake_tick)
    return ticks


async def _until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


async def _stop(engine, task) -> None:
    engine._running = False
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _run(coro):
    return asyncio.run(coro)


def test_a_ring_while_sleeping_starts_a_tick_long_before_the_schedule(
    tmp_path, monkeypatch
):
    engine = _engine(tmp_path, monkeypatch, min_early_tick_gap_sec=0.1)
    ticks = _record_ticks(engine, monkeypatch)

    async def scenario():
        engine._running = True
        task = asyncio.create_task(engine._run_ticks(3600, "loop"))
        await _until(lambda: len(ticks) == 1)
        assert engine.request_early_tick("news: SOL ETF delayed") == "accepted"
        await _until(lambda: len(ticks) == 2)
        await _stop(engine, task)

    _run(scenario())
    assert ticks[0][1] == "schedule"
    assert ticks[1][1] == "early"


def test_the_minimum_gap_is_kept_after_the_previous_tick(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch, min_early_tick_gap_sec=0.5)
    ticks = _record_ticks(engine, monkeypatch)

    async def scenario():
        engine._running = True
        task = asyncio.create_task(engine._run_ticks(3600, "loop"))
        await _until(lambda: len(ticks) == 1)
        engine.request_early_tick("right after a tick")
        await _until(lambda: len(ticks) == 2)
        await _stop(engine, task)

    _run(scenario())
    assert ticks[1][0] - ticks[0][0] >= 0.45


def test_a_paused_run_ignores_the_bell(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch)
    engine._running = True
    engine._paused = True

    assert engine.request_early_tick("anything") == "paused"
    assert engine._wake_reasons == []
    assert not engine._wake.is_set()


def test_a_stopped_or_finished_run_ignores_the_bell(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch)
    assert engine.request_early_tick("not started") == "stopped"

    engine._running = True
    engine._shutting_down = True
    assert engine.request_early_tick("shutting down") == "stopped"


def test_single_tick_runs_ignore_the_bell(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch, execution_mode="dry_run")
    engine._running = True

    assert engine.request_early_tick("anything") == "single_tick"


def test_zero_per_hour_disables_the_bell(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch, max_early_ticks_per_hour=0)
    engine._running = True

    assert engine.request_early_tick("anything") == "disabled"


def test_the_hourly_cap_defers_reasons_to_the_regular_tick(tmp_path, monkeypatch):
    engine = _engine(
        tmp_path, monkeypatch, min_early_tick_gap_sec=0, max_early_ticks_per_hour=2
    )
    ticks = _record_ticks(engine, monkeypatch)

    async def scenario():
        engine._running = True
        task = asyncio.create_task(engine._run_ticks(1.0, "loop"))
        await _until(lambda: len(ticks) == 1)
        engine.request_early_tick("first")
        await _until(lambda: len(ticks) == 2)
        engine.request_early_tick("second")
        await _until(lambda: len(ticks) == 3)
        engine.request_early_tick("third, over the cap")
        await asyncio.sleep(0.2)
        assert len(ticks) == 3, "the cap held the third ring back"
        # The regular tick (1 s after the last one) carries it.
        await _until(lambda: len(ticks) == 4)
        await _stop(engine, task)

    _run(scenario())
    assert [t[1] for t in ticks] == ["schedule", "early", "early", "schedule"]
    assert any("third, over the cap" in r for r in engine._wake_reasons)


def test_a_ring_during_a_tick_runs_the_next_tick_right_after(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch, min_early_tick_gap_sec=0)
    ticks: list[tuple[float, str]] = []

    async def slow_tick():
        engine._last_tick_at = time.time()
        ticks.append((time.monotonic(), engine._tick_trigger))
        if len(ticks) == 1:
            engine.request_early_tick("arrived mid-tick")
            await asyncio.sleep(0.1)

    monkeypatch.setattr(engine, "_tick", slow_tick)

    async def scenario():
        engine._running = True
        task = asyncio.create_task(engine._run_ticks(3600, "loop"))
        await _until(lambda: len(ticks) == 2)
        await _stop(engine, task)

    _run(scenario())
    assert ticks[1][1] == "early"


def _prompt_building_ticks(engine, monkeypatch, during_prep=None, after_prompt=None):
    """A ``_tick`` that builds the real prompt, as a tick does, and records
    (start time, trigger, reasons the prompt showed). ``during_prep`` and
    ``after_prompt`` are called with the tick count before and after it."""
    ticks: list[tuple[float, str, list[str]]] = []

    async def fake_tick():
        engine._last_tick_at = time.time()
        n = len(ticks) + 1
        if during_prep:
            during_prep(n)
        engine._build_prompt({}, RiskState(), 0)
        ticks.append(
            (time.monotonic(), engine._tick_trigger, engine._tick_wake_reasons)
        )
        if after_prompt:
            after_prompt(n)

    monkeypatch.setattr(engine, "_tick", fake_tick)
    return ticks


def test_a_ring_during_tick_prep_is_delivered_without_an_extra_tick(
    tmp_path, monkeypatch
):
    engine = _engine(tmp_path, monkeypatch, min_early_tick_gap_sec=0.1)

    def during_prep(n):
        if n == 2:
            engine.request_early_tick("arrived while the tick was being prepared")

    ticks = _prompt_building_ticks(engine, monkeypatch, during_prep=during_prep)

    async def scenario():
        engine._running = True
        task = asyncio.create_task(engine._run_ticks(3600, "loop"))
        await _until(lambda: len(ticks) == 1)
        engine.request_early_tick("first")
        await _until(lambda: len(ticks) == 2)
        await asyncio.sleep(0.5)
        assert (
            len(ticks) == 2
        ), "no reasonless early tick after the one that delivered it"
        assert engine._early_limiter.used_last_hour(time.time()) == 1
        await _stop(engine, task)

    _run(scenario())
    assert any("being prepared" in r for r in ticks[1][2])


def test_a_ring_after_the_prompt_still_gets_its_own_early_tick(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch, min_early_tick_gap_sec=0.1)

    def after_prompt(n):
        if n == 1:
            engine.request_early_tick("arrived after the prompt was built")

    ticks = _prompt_building_ticks(engine, monkeypatch, after_prompt=after_prompt)

    async def scenario():
        engine._running = True
        task = asyncio.create_task(engine._run_ticks(3600, "loop"))
        await _until(lambda: len(ticks) == 2)
        await _stop(engine, task)

    _run(scenario())
    assert ticks[1][1] == "early"
    assert any("after the prompt" in r for r in ticks[1][2])


def test_status_keeps_the_early_label_until_the_next_tick_starts(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch, min_early_tick_gap_sec=0.1)
    ticks = _record_ticks(engine, monkeypatch)

    async def scenario():
        engine._running = True
        task = asyncio.create_task(engine._run_ticks(1.0, "loop"))
        await _until(lambda: len(ticks) == 1)
        engine.request_early_tick("manual: Tick now from the dashboard")
        await _until(lambda: len(ticks) == 2)
        await asyncio.sleep(0.2)  # sleeping toward the scheduled tick
        assert engine_module._early_tick_info(engine)["last_tick_trigger"] == "early"
        await _until(lambda: len(ticks) == 3)
        assert engine_module._early_tick_info(engine)["last_tick_trigger"] == "schedule"
        await _stop(engine, task)

    _run(scenario())
    assert [t[1] for t in ticks] == ["schedule", "early", "schedule"]


def test_a_stop_during_the_wait_ends_the_loop_promptly(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch)
    ticks = _record_ticks(engine, monkeypatch)

    async def scenario():
        engine._running = True
        task = asyncio.create_task(engine._run_ticks(3600, "loop"))
        await _until(lambda: len(ticks) == 1)
        started = time.monotonic()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert time.monotonic() - started < 1.0
        assert task.done()

    _run(scenario())
    assert len(ticks) == 1


def test_reasons_reach_the_prompt_once_then_clear(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch)
    engine._running = True
    engine.request_early_tick("high-impact news: SOL ETF delayed")
    engine._tick_trigger = "early"

    prompt = engine._build_prompt({}, RiskState(), 0)
    assert "[WOKEN EARLY]" in prompt
    assert "SOL ETF delayed" in prompt
    assert engine._wake_reasons == []

    engine._tick_trigger = "schedule"
    assert "[WOKEN EARLY]" not in engine._build_prompt({}, RiskState(), 0)


def test_a_blocked_tick_keeps_the_reasons_for_the_next_one(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch)
    engine._running = True
    engine.request_early_tick("cascade against your long")
    monkeypatch.setattr(engine, "_adopt_running_bots", _async(None))
    monkeypatch.setattr(engine.provider_registry, "run_core_providers", _async({}))
    monkeypatch.setattr(
        engine.risk,
        "get_state",
        lambda tracker, **kw: RiskState(is_blocked=True, block_reason="drawdown"),
    )
    monkeypatch.setattr(engine, "_notify", _async(None))

    assert asyncio.run(engine._gather_tick_context(object())) is None
    assert any("cascade" in r for r in engine._wake_reasons)


def test_the_journal_records_an_early_tick(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch)
    engine._tick_trigger = "early"
    engine._tick_wake_reasons = ["12:04 UTC manual: Tick now from the dashboard"]

    engine._journal_wake_reasons(7)

    text = engine.journal._path.read_text()
    assert "early_tick" in text
    assert "Tick now from the dashboard" in text


def test_reasons_are_trimmed_and_bounded(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch)
    engine._running = True
    for i in range(engine_module.MAX_WAKE_REASONS + 5):
        engine.request_early_tick(f"reason {i} " + "x" * 1000)

    assert len(engine._wake_reasons) == engine_module.MAX_WAKE_REASONS
    assert "reason 5 " in engine._wake_reasons[0]
    assert all(
        len(r) <= engine_module.MAX_WAKE_REASON_CHARS + 20 for r in engine._wake_reasons
    )


def test_request_early_tick_for_rings_only_that_agents_engines(monkeypatch):
    class _Eng:
        def __init__(self, agent, strategy):
            from types import SimpleNamespace

            self.agent = SimpleNamespace(slug=agent)
            self.strategy = SimpleNamespace(slug=strategy)
            self.rung: list[str] = []

        def request_early_tick(self, reason):
            self.rung.append(reason)
            return "accepted"

    mine_a = _Eng("news_flow_trader", "news_flow_operator")
    mine_b = _Eng("news_flow_trader", "other_loop")
    other = _Eng("directional_trader", "ema_trend_loop")
    monkeypatch.setattr(
        engine_module,
        "get_all_engines",
        lambda: {"a": mine_a, "b": mine_b, "c": other},
    )

    assert engine_module.request_early_tick_for("news_flow_trader", None, "x") == {
        "a": "accepted",
        "b": "accepted",
    }
    assert engine_module.request_early_tick_for(
        "news_flow_trader", "news_flow_operator", "y"
    ) == {"a": "accepted"}
    assert other.rung == []


def test_wake_section_titles():
    assert build_wake_section([], "early") == ""
    assert build_wake_section(None, "schedule") == ""
    assert build_wake_section(["a"], "early").startswith("[WOKEN EARLY]")
    assert build_wake_section(["a"], "schedule").startswith("[ALERTS SINCE LAST TICK]")


def _async(result):
    async def go(*args, **kwargs):
        return result

    return go
