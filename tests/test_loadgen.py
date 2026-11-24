"""Unit tests for the load generator's rate function."""

import random

import loadgen


def test_rate_follows_wave_and_stays_positive():
    rng = random.Random(1)
    period = loadgen.PERIOD_SECONDS
    peak = loadgen.current_rate(period / 4, rng)  # sin = +1
    trough = loadgen.current_rate(3 * period / 4, rng)  # sin = -1
    assert peak > trough
    assert min(loadgen.current_rate(t, rng) for t in range(0, 3600, 10)) >= 0.2
