"""EarlyTickLimiter: when a loop may be woken before its schedule (implementation 01)."""

from condor.agents.early_tick import (
    DEFAULT_MAX_PER_HOUR,
    DEFAULT_MIN_GAP_SEC,
    EarlyTickLimiter,
)


def test_allowed_now_when_the_last_tick_started_long_enough_ago():
    limiter = EarlyTickLimiter(min_gap_sec=60, max_per_hour=6)

    assert limiter.earliest_allowed(now=1000.0, last_tick_start=900.0) == 1000.0


def test_the_minimum_gap_pushes_an_early_tick_back():
    limiter = EarlyTickLimiter(min_gap_sec=60, max_per_hour=6)

    assert limiter.earliest_allowed(now=1000.0, last_tick_start=980.0) == 1040.0


def test_the_hourly_cap_refuses_until_the_oldest_early_tick_is_an_hour_old():
    limiter = EarlyTickLimiter(min_gap_sec=0, max_per_hour=2)
    limiter.record_early_start(1000.0)
    limiter.record_early_start(2000.0)

    assert limiter.earliest_allowed(now=3000.0, last_tick_start=0.0) is None
    assert limiter.used_last_hour(3000.0) == 2
    # The first one leaves the window at 1000 + 3600.
    assert limiter.earliest_allowed(now=4600.0, last_tick_start=0.0) == 4600.0
    assert limiter.used_last_hour(4600.0) == 1


def test_zero_per_hour_turns_early_ticks_off():
    limiter = EarlyTickLimiter(min_gap_sec=0, max_per_hour=0)

    assert not limiter.enabled
    assert limiter.earliest_allowed(now=1000.0, last_tick_start=0.0) is None


def test_from_config_reads_the_loop_settings():
    limiter = EarlyTickLimiter.from_config(
        {"min_early_tick_gap_sec": 0.5, "max_early_ticks_per_hour": 3}
    )

    assert limiter.min_gap_sec == 0.5
    assert limiter.max_per_hour == 3


def test_from_config_falls_back_to_defaults_for_missing_or_bad_values():
    for config in (
        {},
        {"min_early_tick_gap_sec": "soon", "max_early_ticks_per_hour": None},
        {"min_early_tick_gap_sec": -5, "max_early_ticks_per_hour": -1},
        {"min_early_tick_gap_sec": float("nan")},
    ):
        limiter = EarlyTickLimiter.from_config(config)
        assert limiter.min_gap_sec == DEFAULT_MIN_GAP_SEC, config
        assert limiter.max_per_hour == DEFAULT_MAX_PER_HOUR, config
