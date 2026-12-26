"""Доказанность ступеней: таблицы, монотонность и отсечение сателлитов."""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.core.series_ilp import PeakList, SeriesParams, decode_series
from src.core.series_ilp.decoder import _within_oxygen
from src.core.series_ilp.model import satellite_sum
from src.core.series_ilp.peaks import C13_SHIFT, HD_SHIFT, SHIFT
from src.core.series_ilp.support import (
    FEATURES,
    INCREASING,
    certified,
    explain,
    load_model,
    step_support,
)


def frame(**values) -> pd.DataFrame:
    n = max(np.size(v) for v in values.values())
    out = pd.DataFrame({name: np.zeros(n) for name in FEATURES})
    out.insert(0, "seen", True)
    out.insert(0, "k", np.arange(1, n + 1))
    out.insert(0, "exp", "A")
    out.insert(0, "root_id", 0)
    return out.assign(**values)


def test_satellite_sum_adds_both_sources():
    x = 400.0
    peaks = PeakList.from_frame(
        pd.DataFrame(
            dict(
                mass=[x - HD_SHIFT, x - C13_SHIFT, x],
                intensity=[100.0, 1000.0, 300.0],
                noise=1.0,
            )
        )
    )
    params = SeriesParams()
    expected, _ = satellite_sum(peaks, "A", params)
    rho = params.profile.rho_hd["A"]
    assert np.isclose(expected[2], rho * 100 + 0.0108 * 0.045 * x * 1000)


def test_model_tables_are_consistent():
    model = load_model()
    assert 0.5 < model["level"] < 1
    for name, (edges, values) in model["tables"].items():
        assert len(values) == len(edges) + 1
        assert list(edges) == sorted(edges)
        if name in INCREASING:
            assert np.all(np.diff(values) >= -1e-4)


def test_contributions_sum_to_support():
    x = frame(p=[0.99], excess=[2.0], snr=[2.0])
    logit = load_model()["intercept"] + explain(x).to_numpy().sum()
    assert np.isclose(step_support(x)[0], 1 / (1 + np.exp(-logit)))


def test_support_does_not_grow_with_length():
    q = step_support(frame(p=[0.1, 0.9, 0.99], excess=[0.0, 3.0, 3.0]))
    assert np.all(np.diff(q) <= 0)


def test_missing_peak_is_never_certified():
    x = frame(p=[0.99, 0.99])
    x["seen"] = [True, False]
    assert certified(x, [0.99, 0.99]) == {(0, "A"): 1}


def test_weak_support_needs_exact_probability():
    x = frame(p=[0.99, 0.5])
    assert certified(x, [0.8, 0.8]) == {(0, "A"): 1}
    assert certified(x, [0.6, 0.6]) == {}


def test_joint_bound_respects_oxygen():
    x = pd.concat([frame(p=[1.0, 1.0]), frame(p=[1.0, 1.0]).assign(exp="B")])
    q = np.array([0.99, 0.92, 0.98, 0.95])
    sure = _within_oxygen({(0, "A"): 2, (0, "B"): 2}, x, q, np.array([4]))
    assert sure == {(0, "A"): 1, (0, "B"): 2}


def test_exchange_ladder_is_not_a_group():
    """Лестница H/D гомолога R+CH2 изобарна первой ступени R."""
    rng = np.random.default_rng(1)
    roots = np.sort(rng.uniform(250, 600, 120))
    lines = [(m, 300.0) for m in roots]
    ladder = SHIFT["A"] - np.arange(4) * HD_SHIFT
    for i, m in enumerate(roots):
        if i % 2:
            lines.append((m + SHIFT["A"], 200.0))
        else:
            lines += [(m + d, 200.0 * 0.8**j) for j, d in enumerate(ladder[::-1])]
    table = pd.DataFrame(lines, columns=["mass", "intensity"]).assign(noise=1.0)
    roots_table = pd.DataFrame(dict(mz=roots, O=6))
    params = SeriesParams()
    result = decode_series(
        roots_table, table, table.iloc[:0], params, calibrate_masses=False
    ).table
    assert result.N95_A[::2].mean() < 0.05
    assert result.N95_A[1::2].mean() > 0.9
