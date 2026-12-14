import math
from types import SimpleNamespace

import pytest

from ascalon import metrics
from ascalon.stats import Sampler, quantile

BOUNDS = (1, 2, math.inf)


@pytest.fixture
def sampler():
    return Sampler(SimpleNamespace(session=SimpleNamespace(size_bytes=7)))  # pyright: ignore


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ((0, 0, 0), (10, 10, 10), 0.5),
        ((0, 0, 0), (0, 10, 10), 1.5),
        ((10, 10, 10), (10, 20, 20), 1.5),
        ((5, 5, 5), (5, 5, 5), None),
        ((0, 0, 0), (0, 0, 10), 2),
    ],
)
def test_quantile(before, after, expected):
    assert quantile(before, after, BOUNDS, 0.5) == expected


def test_points_are_limited_to_one_hour(sampler):
    for i in range(722):  # the first sample only gives a starting point
        sampler.sample(now=i * 5.0)
    points = sampler.points()
    assert len(points) == 720
    assert points[0]["time"] <= points[-1]["time"]


def test_rates_use_real_elapsed_time(sampler):
    sampler.sample(now=100.0)
    assert sampler.points() == []
    metrics.SEARCHES.inc(20)
    metrics.ROWS_SAVED.inc(50)
    sampler.sample(now=110.0)
    point = sampler.points()[-1]
    assert (point["searches"], point["rows_saved"], point["cache_bytes"]) == (2, 5, 7)
    assert point["search_p50"] is None
    assert point["memory_bytes"] > 1_000_000


def test_durations_of_searches_and_writes_are_separate(sampler):
    sampler.sample(now=0.0)
    metrics.REQUESTS.labels("POST", "/tables/{table}/search", 200).observe(0.03)
    metrics.REQUESTS.labels("POST", "/tables/{table}/rows", 200).observe(3)
    metrics.REQUESTS.labels("GET", "/tables", 200).observe(9)
    sampler.sample(now=5.0)
    point = sampler.points()[-1]
    assert 0.025 < point["search_p50"] <= point["search_p95"] <= 0.05
    assert 2.5 < point["write_p50"] <= point["write_p95"] <= 5
