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


def wings(shift, n=200):
    base = 200 + np.arange(n) * 2.0
    k = (base / 400) ** 1.5 * 1e-3
    t = pd.DataFrame({"x": np.r_[base, base + shift * k]})
    t["intensity"] = t["snr"] = np.repeat([100.0, 2.0], n)
    return t.sort_values("x"), t.iloc[n:]


def test_wing_excess_is_found():
    assert (rl.wing_probability(*wings(-1.8)) > 0.9).all()


def test_constant_mass_offset_is_chemistry():
    k = ((200 + np.arange(200) * 2.0) / 400) ** 1.5
    assert (rl.wing_probability(*wings(1.7 / k)) == 0).all()


def test_sulfur_pairs_are_not_wings():
    """SH4/C3 при z=2 около m/z 400 и z=1 около 640 подражает m^1.5."""
    t, _ = wings(0.0)
    x = t["x"].to_numpy()[::2]
    k = (x / 400) ** 1.5 * 1e-3
    gap = np.where(x < 500, rl.SH4_C3 / 2, rl.SH4_C3)
    assert (rl.wing_probability(*wings(gap / k)) == 0).all()


def test_uniform_neighbours_are_not_wings():
    shift = np.random.default_rng(0).uniform(-9, 9, 200)
    assert (rl.wing_probability(*wings(shift)) >= 0.5).mean() < 0.1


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


def test_options_skip_taken_and_sort_by_error():
    index, mz = rl.allowed(("", 1))
    x = np.array([mz[5000], 1.0])
    near, none = rl.options(x, {})
    assert near[0][1:] == (("", 1), int(index[5000])) and none == []
    assert [v[0] for v in near] == sorted(v[0] for v in near)
    left = rl.options(x, {("", 1): ({int(index[5000])},)})[0]
    assert near[0] not in left
