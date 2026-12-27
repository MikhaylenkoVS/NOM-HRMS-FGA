"""Ступени надёжности для остатка: отбор, ложные цели, лепестки, z = 3."""

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("sklearn")

from tools.research import residual_ladder as rl


def test_best_returns_margin():
    rows = np.array([0, 0, 2])
    which, top, gap = rl.best(rows, np.array([1.0, 3.0, 2.0]), 3)
    assert which.tolist() == [1, -1, 2]
    assert top[0] == 3 and gap[0] == 2
    assert gap[2] > 50


def test_q_values_count_decoys():
    q = rl.q_values(np.array([5.0, 4.0, 1.0]), np.array([[2.0, 0.0, 0.0]] * 2))
    assert q[0] == 0 and q[1] == 0
    assert q[2] == pytest.approx(1 / 3)


def test_network_sees_ch2_neighbours():
    i = [np.ravel_multi_index(v, rl.SHAPE) for v in ((19, 20, 8), (21, 24, 8))]
    net = rl.Network({("", 1): (np.array(i), np.zeros(2))})
    middle = np.array([np.ravel_multi_index((20, 22, 8), rl.SHAPE)])
    n, _, _, _, both = net.at(("", 1), middle)
    assert n[0] == 2 and both[0] == 1


def test_lobe_zone_scales_with_mass():
    k = (600 / 400) ** 1.5 * 1e-3
    t = pd.DataFrame(
        {
            "x": [600.0, 600 + 1.8 * k, 600 + 4 * k],
            "intensity": [100.0, 2.0, 2.0],
            "snr": [100.0, 2.0, 2.0],
        }
    )
    assert rl.near_strong(t, t.iloc[1:], rl.LOBE).tolist() == [True, False]


def test_triple_seed_finds_only_real_triples():
    index, mz = rl.allowed(("", 3))
    c, h, o = np.unravel_index(index, rl.SHAPE)
    ok = (c >= 40) & (c < 48) & (h == c - 10 + c % 2) & (o >= 20) & (o < 28)
    x = np.sort(mz[ok])
    row, found = rl.triple_seed(x)
    assert len(row) >= 20
    assert set(found) <= set(index[ok])
    row, _ = rl.triple_seed(x * (1 + 1.75e-6))
    assert len(row) == 0


def test_sodium_chloride_formula():
    index, mz = rl.allowed(("ClNa", 1))
    j = np.flatnonzero(index == np.ravel_multi_index((21, 26, 12), rl.SHAPE))[0]
    assert mz[j] == pytest.approx(527.0937, abs=3e-4)
    assert rl.kmd.formula(("ClNa", 1), index[j]) == "C21H26O12ClNa"


def test_late_lobes_keep_named_peaks():
    base = 300 + np.arange(40) * 2.0
    k = (base / 400) ** 1.5 * 1e-3
    x = np.r_[base, base + 1.8 * k]
    t = pd.DataFrame({"x": x, "intensity": np.repeat([20.0, 2.0], 40)})
    t["snr"] = t["intensity"]
    part = t.iloc[40:].assign(stage=[1] * 5 + [4] * 35, lobe=False)
    out = rl.late_lobes(t.sort_values("x"), part)
    assert out["lobe"].tolist() == [False] * 5 + [True] * 35
