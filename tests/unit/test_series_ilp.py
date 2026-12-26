"""Проверка ядра совместного разбора серий независимым полным перебором."""

from __future__ import annotations

import itertools

import numpy as np
import pandas as pd
import pytest

from src.core.series_ilp import (
    InstrumentProfile,
    PeakList,
    SeriesParams,
    decode_series,
    estimate_profile,
)
from src.core.series_ilp import ilp
from src.core.series_ilp.model import Chain, Problem, build_problems
from src.core.series_ilp.peaks import HD_SHIFT, SHIFT, calibrate
from src.core.series_ilp.posterior import (
    StateLimit,
    exact_optimum,
    exact_posterior,
    loopy_bp,
)

needs_highs = pytest.mark.skipif(not ilp.is_available(), reason="нет highspy")


def random_problem(rng, n_roots=2, n_peaks=4) -> Problem:
    chains, used = {}, set()
    for r in range(n_roots):
        for e in "AB":
            # Ступени одной серии разделены 17 или 45 Да, поэтому один пик не
            # может быть кандидатом двух ступеней.
            where = rng.integers(0, 4, n_peaks)
            size = int(rng.integers(0, 4))
            steps = [
                [(int(p), float(rng.normal(1, 2))) for p in np.flatnonzero(where == k)]
                for k in range(size)
            ]
            while steps and not steps[-1]:
                steps.pop()
            if any(not a and not b for a, b in zip(steps, steps[1:])) or not steps:
                continue
            gaps = [float(-rng.uniform(1, 4)) for _ in steps]
            bias = [float(rng.normal(0, 0.5)) for _ in steps]
            chains[(r, e)] = Chain(r, e, steps, gaps, bias)
            used |= {(e, p) for s in steps for p, _ in s}
    return Problem(
        roots=list(range(n_roots)),
        oxygen={r: int(rng.integers(1, 7)) for r in range(n_roots)},
        root_cost={r: float(rng.choice([0.0, -2.0])) for r in range(n_roots)},
        chains=chains,
        alternatives={
            k: [float(v) for v in rng.normal(0, 2, rng.integers(0, 3))] for k in used
        },
        capacity={k: int(rng.choice([1, 1, 2])) for k in used},
    )


def brute_force(problem: Problem):
    """Все разборы: список ``(ln веса, длины)`` без общих с ядром функций."""

    def chain_options(key):
        chain = problem.chains[key]
        for length in range(len(chain.steps) + 1):
            picks = [[None] * (k < length - 1) + chain.steps[k] for k in range(length)]
            for choice in itertools.product(*picks):
                empty = [c is None for c in choice]
                if any(a and b for a, b in zip(empty, empty[1:])):
                    continue
                w = sum(chain.bias[:length])
                w += sum(
                    chain.gaps[k] if c is None else c[1] for k, c in enumerate(choice)
                )
                yield length, w, [(key[1], c[0]) for c in choice if c]

    keys = list(problem.chains)
    out = []
    for combo in itertools.product(*(list(chain_options(k)) for k in keys)):
        lengths = {k: c[0] for k, c in zip(keys, combo)}
        weight = sum(c[1] for c in combo)
        ok = True
        for r in problem.roots:
            a, b = lengths.get((r, "A"), 0), lengths.get((r, "B"), 0)
            ok &= 2 * a + b <= problem.oxygen[r]
            weight += problem.root_cost[r] if a or b else 0.0
        count = {k: 0 for k in problem.alternatives}
        for c in combo:
            for peak in c[2]:
                count[peak] += 1
        if not ok or any(n > problem.capacity[k] for k, n in count.items()):
            continue
        free = [
            [0.0] + (problem.alternatives[k] if n < problem.capacity[k] else [])
            for k, n in count.items()
        ]
        for alternative in itertools.product(*free):
            out.append((weight + sum(alternative), lengths))
    return out


@needs_highs
def test_ilp_and_elimination_match_brute_force():
    rng = np.random.default_rng(0)
    checked = 0
    for _ in range(120):
        problem = random_problem(rng)
        if not problem.chains:
            continue
        best = max(w for w, _ in brute_force(problem))
        solution = ilp.solve_ilp(problem)
        assert solution.proven
        assert solution.objective == pytest.approx(best, abs=1e-6)
        assert exact_optimum(problem) == pytest.approx(best, abs=1e-9)
        checked += 1
    assert checked > 90


def test_exact_posterior_matches_brute_force():
    rng = np.random.default_rng(1)
    for _ in range(80):
        problem = random_problem(rng)
        if not problem.chains:
            continue
        every = brute_force(problem)
        weights = np.array([w for w, _ in every])
        log_z = np.logaddexp.reduce(weights)
        post = exact_posterior(problem)
        assert post.log_z == pytest.approx(log_z, abs=1e-9)
        for key, p in post.lengths.items():
            expected = np.zeros_like(p)
            for w, lengths in every:
                expected[lengths[key]] += np.exp(w - log_z)
            np.testing.assert_allclose(p, expected, atol=1e-9)


def test_loopy_bp_is_exact_on_trees():
    """Два корня с одним общим пиком — граф без циклов."""
    chains = {
        (0, "A"): Chain(0, "A", [[(0, 1.0)], [(1, 0.5)]], [-2.0, -2.0], [0.0, 0.0]),
        (1, "A"): Chain(1, "A", [[(1, 0.8), (2, 0.1)]], [-2.0], [0.0]),
    }
    problem = Problem(
        roots=[0, 1],
        oxygen={0: 4, 1: 4},
        root_cost={0: 0.0, 1: 0.0},
        chains=chains,
        alternatives={("A", 0): [0.3], ("A", 1): [], ("A", 2): [-0.5]},
        capacity={("A", p): 1 for p in range(3)},
    )
    exact, approx = exact_posterior(problem), loopy_bp(problem)
    assert approx.converged
    for key in exact.lengths:
        np.testing.assert_allclose(approx.lengths[key], exact.lengths[key], atol=1e-6)


def test_state_limit_is_reported():
    problem = random_problem(np.random.default_rng(3), n_roots=3)
    with pytest.raises(StateLimit):
        exact_posterior(problem, max_states=1)


# --- Сквозные проверки на построенных спектрах ---------------------------------


def spectrum(lines, seed=0, noise_peaks=300):
    """Пики ``(m/z, I)`` и редкий фон с шумом 1."""
    rng = np.random.default_rng(seed)
    mz = [m for m, _ in lines] + list(rng.uniform(250, 480, noise_peaks))
    intensity = [i for _, i in lines] + [4.0] * noise_peaks
    return pd.DataFrame(
        dict(mass=mz, intensity=intensity, noise=1.0, resolution=4e5)
    ).sort_values("mass", ignore_index=True)


ROOT = 301.03538
ROOTS = pd.DataFrame(dict(mz=[ROOT], O=[8]))


def test_decode_recovers_lengths():
    a = spectrum([(ROOT + k * SHIFT["A"], 100 / (k + 1)) for k in range(4)])
    b = spectrum([(ROOT + k * SHIFT["B"], 100 / (k + 1)) for k in range(3)], seed=1)
    out = decode_series(ROOTS, a, b, calibrate_masses=False)
    row = out.table.iloc[0]
    assert (row.L_A, row.L_B) == (3, 2)
    assert row.P_A > 0.95 and row.P_B > 0.95
    assert out.stats["mismatch"] == 0


def test_oxygen_limits_joint_length():
    a = spectrum([(ROOT + k * SHIFT["A"], 100) for k in range(4)])
    b = spectrum([(ROOT + k * SHIFT["B"], 100) for k in range(4)], seed=1)
    roots = ROOTS.assign(O=5)
    row = decode_series(roots, a, b, calibrate_masses=False).table.iloc[0]
    assert 2 * row.L_A + row.L_B <= 5
    free = SeriesParams(use_oxygen=False)
    row = decode_series(roots, a, b, free, calibrate_masses=False).table.iloc[0]
    assert (row.L_A, row.L_B) == (2, 3)


def test_exchange_ladder_widens_interval():
    """Пик, равный rho * I(-1.00628), даёт интервал, а не лишнюю группу."""
    x = ROOT + 2 * SHIFT["A"]
    lines = [(ROOT, 100), (ROOT + SHIFT["A"], 100), (x - HD_SHIFT, 100), (x, 78)]
    b = spectrum([(ROOT, 100)], seed=1)
    out = decode_series(ROOTS, spectrum(lines), b, calibrate_masses=False)
    row = out.table.iloc[0]
    assert row.Lmin_A == 1 and row.Lmax_A == 2
    assert row.P_A < 0.95


def test_virtual_root_needs_strong_evidence():
    roots = ROOTS.assign(virtual=True)
    empty = spectrum([], seed=2)
    found = []
    for steps in ((1,), (1, 2, 3)):
        lines = [(ROOT + k * SHIFT["A"], 50) for k in steps]
        a = spectrum(lines, noise_peaks=3000)
        out = decode_series(roots, a, empty, calibrate_masses=False)
        found.append(out.table.L_A[0])
    assert found == [0, 3]


def test_empty_spectra_do_not_fail():
    empty = pd.DataFrame(dict(mass=[], intensity=[]), dtype=float)
    out = decode_series(ROOTS, empty, empty)
    assert out.table.L_A[0] == 0 and not out.table.evidence_A[0]


def test_unshared_roots_form_separate_components():
    a = PeakList.from_frame(spectrum([(ROOT + SHIFT["A"], 50)]))
    problems = build_problems(
        {"A": a, "B": a}, [ROOT, ROOT + 50.3], [6, 6], SeriesParams()
    )
    assert all(len(p.roots) == 1 for p in problems)


def test_calibration_removes_quadratic_error():
    rng = np.random.default_rng(5)
    refs = np.sort(rng.uniform(250, 600, 600))
    t = (refs - 420) / 170
    error = 1.2 + 0.8 * t - 0.4 * t**2 + rng.normal(0, 0.1, len(refs))
    table = pd.DataFrame(
        dict(mass=refs * (1 + error * 1e-6), intensity=100.0, noise=1.0)
    )
    fixed, info = calibrate(PeakList.from_frame(table), refs)
    assert info.applied and info.sigma < 0.15
    _, dev = fixed.nearest(refs)
    assert np.abs(np.median(dev)) < 0.05 and np.median(np.abs(dev)) < 0.12


def test_calibration_refuses_few_references():
    table = pd.DataFrame(dict(mass=[300.0, 400.0, 500.0], intensity=9.0, noise=1.0))
    peaks, info = calibrate(PeakList.from_frame(table), [400.0])
    assert not info.applied and "опор" in info.reason
    np.testing.assert_array_equal(peaks.mz, [300.0, 400.0, 500.0])


def test_profile_round_trip_and_validation(tmp_path):
    path = tmp_path / "profile.json"
    profile = InstrumentProfile(name="x", sigma_ppm={"A": 0.1, "B": 0.2})
    profile.save(path)
    assert InstrumentProfile.load(path) == profile
    path.write_text('{"schema_version": 1, "sigma": 1}', encoding="utf-8")
    with pytest.raises(ValueError, match="неизвестные поля"):
        InstrumentProfile.load(path)
    path.write_text('{"schema_version": 9}', encoding="utf-8")
    with pytest.raises(ValueError, match="версия"):
        InstrumentProfile.load(path)


def test_profile_estimates_exchange_ratio():
    rng = np.random.default_rng(6)
    roots = np.sort(rng.uniform(260, 460, 60))
    lines = [(r + j * HD_SHIFT, 100 * 0.7**j) for r in roots for j in range(3)]
    peaks = PeakList.from_frame(spectrum(lines, noise_peaks=0))
    _, info = calibrate(peaks, roots, min_refs=10_000)
    sample = dict(
        name="s",
        roots=roots,
        peaks={"A": peaks, "B": peaks},
        calibration={"A": info, "B": info},
    )
    profile = estimate_profile([sample])
    assert profile.rho_hd["A"] == pytest.approx(0.7, abs=0.02)
    # Калибровка не применялась — сигма остаётся от базового профиля.
    assert profile.sigma_ppm["A"] == InstrumentProfile().sigma_ppm["A"]


def test_second_calibration_does_not_undo_the_first():
    """Повторная калибровка отсчитывается от исправленных масс."""
    refs = np.linspace(250, 650, 400)
    rng = np.random.default_rng(1)
    error = -2.0 + 0.001 * (refs - 450) + rng.normal(0, 0.1, len(refs))
    table = pd.DataFrame(
        dict(mass=refs * (1 + error * 1e-6), intensity=100.0, noise=1.0)
    )
    peaks = PeakList.from_frame(table)
    for _ in range(3):
        peaks, info = calibrate(peaks, refs)
        assert info.applied
        assert np.abs((peaks.mz - refs) / refs * 1e6).max() < 0.6
    np.testing.assert_allclose(np.sort(peaks.mz_raw), np.sort(table["mass"]))


@pytest.mark.parametrize(
    "prob, expected",
    [([1.0], 0), ([0.04, 0.5, 0.46], 1), ([0.06, 0.94], 0), ([0.01, 0.02, 0.97], 2)],
)
def test_lower_bound(prob, expected):
    from src.core.series_ilp.decoder import lower_bound

    assert lower_bound(prob) == expected
