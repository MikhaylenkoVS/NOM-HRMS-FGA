"""Порог GMM и назначение формул с учётом заряда иона."""

import numpy as np
import pandas as pd
import pytest

from src.core.spectrum import (
    FormulaSearchConfig,
    Spectrum,
    build_result_table,
    compute_noise_threshold,
    denoise,
)
from src.core.spectrum._posterior import (
    C13_STEP,
    _isotope_masked,
    accept,
    assign_posterior,
    build_lattice,
    dianion_rows,
    hidden_dianions,
    is_applicable,
    minor_satellites,
    weak_offset,
)


def _noise_and_signal(rng, n_noise=60000, n_signal=6000):
    return 10 ** np.concatenate(
        [rng.normal(0.0, 0.12, n_noise), rng.normal(1.2, 0.5, n_signal)]
    )


def test_threshold_lies_between_noise_and_signal():
    values = _noise_and_signal(np.random.default_rng(1))
    result = compute_noise_threshold(values)
    assert result.status == "ok"
    noise, signal = values[:60000], values[60000:]
    assert np.mean(noise > result.threshold) < 0.02
    assert np.mean(signal > result.threshold) > 0.90


def test_list_without_noise_is_not_cut():
    values = _noise_and_signal(np.random.default_rng(2))
    table = pd.DataFrame({"mass": np.linspace(200, 900, len(values))})
    table["intensity"], table["noise"] = 300.0 * values, 300.0
    full = denoise(Spectrum(table=table))
    assert 5000 < len(full.table) < 8000
    ready = Spectrum(table=table[values > 4.0].reset_index(drop=True))
    assert len(denoise(ready).table) == len(ready.table)


@pytest.fixture(scope="module")
def spectrum():
    """До 2500 ионов z = 1 и до 1500 ионов z = 2 с пиками 13C и ошибкой 0.1 ppm."""
    rng = np.random.default_rng(3)
    cfg = FormulaSearchConfig()
    ranges = tuple((e, *cfg.ranges[e]) for e in "CHONS")
    lattice = build_lattice(801.0, ranges, cfg.max_hc, cfg.max_oc)
    c, h, o, n, s = lattice.counts.T.astype(float)
    fulvic = (o / c > 0.25) & (o / c < 0.75) & (h / c > 0.7) & (h / c < 1.5)
    fulvic &= (n + s == 0) & (lattice.mz > 220) & (lattice.mz < 700)
    rows, truth = [], []
    for z, count in ((1, 2500), (2, 1500)):
        pool = np.flatnonzero(fulvic & (lattice.charge == z))
        for j in rng.choice(pool, min(count, len(pool)), replace=False):
            snr = 10 ** rng.uniform(1.0, 2.5)
            mz = lattice.mz[j] * (1 + rng.normal(0, 0.1) * 1e-6)
            rows.append((mz, snr))
            truth.append((mz, z, tuple(lattice.counts[j])))
            iso = snr * 0.0108 * c[j]
            if iso > 1:
                shift = C13_STEP / z
                rows.append(((mz + shift) * (1 + rng.normal(0, 0.1) * 1e-6), iso))
    table = pd.DataFrame(rows, columns=["mass", "intensity"])
    table["noise"] = 1.0
    return Spectrum(table=table), truth


def test_charge_and_formula_are_recovered(spectrum):
    src, truth = spectrum
    out, info = assign_posterior(src.copy(), FormulaSearchConfig())
    table = out.table.set_index("mass")
    from src.core.domain.molecule import parse_formula

    right = wrong = 0
    for mz, z, counts in truth:
        row = table.loc[mz]
        text = row["brutto"] if row["ion_charge"] == 1 else row["dianion_brutto"]
        if not isinstance(text, str):
            continue
        found = parse_formula(text)
        same = tuple(found.get(e, 0) for e in "CHONS") == counts
        right += same and row["ion_charge"] == z
        wrong += not (same and row["ion_charge"] == z)
    assert right > 0.8 * len(truth)
    assert wrong < 0.05 * (right + wrong)
    assert info["satellites"] > 1000


def test_shifted_masses_get_no_formulas(spectrum):
    src, _ = spectrum
    fake = src.copy()
    rng = np.random.default_rng(4)
    n = len(fake.table)
    fake.table["mass"] += rng.uniform(1.5e-3, 12e-3, n) * rng.choice([-1, 1], n)
    _, info = assign_posterior(fake, FormulaSearchConfig())
    assert info["singly"] + info["doubly"] < 0.02 * n


def test_dianions_do_not_enter_series_table(spectrum):
    src, _ = spectrum
    out, info = assign_posterior(src.copy(), FormulaSearchConfig())
    empty = pd.DataFrame()
    result = build_result_table(out, empty, empty)
    assert len(result) == info["singly"]
    extra = dianion_rows(out.table, result["brutto"])
    assert len(extra) > 0
    assert not set(extra["brutto"]) & set(result["brutto"])
    assert result["also_dianion"].any()


def test_accept_controls_expected_error():
    p = np.array([0.99, 0.98, 0.9, 0.7, 0.4])
    assert accept(p, 0.05).tolist() == [True, True, True, False, False]
    assert not accept(np.array([0.4, 0.3]), 0.5).any()


def test_needs_instrument_noise(spectrum):
    src, _ = spectrum
    assert is_applicable(src.table, "[M-H]-")
    assert not is_applicable(src.table, "[M+H]+")
    assert not is_applicable(src.table.drop(columns="noise"), "[M-H]-")


def test_masked_isotope_is_not_penalised():
    mz = np.array([400.0, 400.0 + C13_STEP - 1.5e-3])
    assert _isotope_masked(mz, np.array([100.0, 500.0]), 1)[0]
    assert not _isotope_masked(mz, np.array([100.0, 5.0]), 1)[0]
    far = np.array([400.0, 400.0 + C13_STEP - 6e-3])
    assert not _isotope_masked(far, np.array([100.0, 500.0]), 1)[0]


def test_local_calibration_follows_edges(spectrum):
    src, _ = spectrum
    bent = src.copy()
    mz = bent.table["mass"].to_numpy()
    true = np.interp(mz, [220, 400, 550, 700], [-0.6, 0.0, 0.0, 1.0])
    bent.table["mass"] = mz * (1 - true * 1e-6)
    _, straight = assign_posterior(src.copy(), FormulaSearchConfig())
    _, info = assign_posterior(bent, FormulaSearchConfig())
    total = straight["singly"] + straight["doubly"]
    assert info["singly"] + info["doubly"] > 0.95 * total


def test_minor_satellites_need_predicted_intensity():
    counts, charge = np.array([[20, 20, 10, 0, 1]]), np.array([1])
    mz = np.array([451.07, 451.07 + 1.9957959, 451.07 + 2 * C13_STEP])
    free = np.array([False, True, True])
    good = minor_satellites(
        mz, np.array([1000.0, 45.0, 23.0]), free, np.array([0]), counts, charge
    )
    assert good == {1: (0, "34S"), 2: (0, "13C2")}
    bad = np.array([1000.0, 400.0, 400.0])
    assert not minor_satellites(mz, bad, free, np.array([0]), counts, charge)


def test_same_mass_without_isotopes_has_no_charge():
    """X- и 2X2- при слабом сигнале: состав без выбора заряда."""
    rng = np.random.default_rng(6)
    cfg = FormulaSearchConfig()
    ranges = tuple((e, *cfg.ranges[e]) for e in "CHONS")
    lattice = build_lattice(801.0, ranges, cfg.max_hc, cfg.max_oc)
    c, h, o, n, s = lattice.counts.T.astype(float)
    pool = (lattice.charge == 1) & (n + s == 0) & (lattice.mz > 220)
    pool &= (lattice.mz < 500) & (o / c > 0.25) & (o / c < 0.75)
    j = np.flatnonzero(pool & (h / c > 0.7) & (h / c < 1.5))
    mz = lattice.mz[j] * (1 + rng.normal(0, 0.1, len(j)) * 1e-6)
    pairs = np.flatnonzero((lattice.charge == 2) & (n + s == 0))
    both = np.isin(np.round(lattice.mz[j], 6), np.round(lattice.mz[pairs], 6))
    table = pd.DataFrame({"mass": mz, "intensity": 5.0, "noise": 1.0})
    out, info = assign_posterior(Spectrum(table=table), cfg)
    family = out.table["formula_family"].notna().to_numpy()
    assert both.all()
    assert info["charge_unknown"] == family.sum()
    assert not (family & out.table["brutto"].notna()).any()


def test_half_step_satellite_of_mixed_peak():
    mz = np.array([361.0929, 361.0929 + C13_STEP / 2, 362.0963])
    free = np.array([False, True, False])
    signal = np.array([1000.0, 60.0, 180.0])
    assert hidden_dianions(mz, signal, free, np.array([0])) == {1: 0}
    mz[1] += 2e-3
    assert not hidden_dianions(mz, signal, free, np.array([0]))


def test_weak_offset_follows_weak_peaks_only():
    cfg = FormulaSearchConfig()
    ranges = tuple((e, *cfg.ranges[e]) for e in "CHONS")
    lattice = build_lattice(701.0, ranges, cfg.max_hc, cfg.max_oc)
    c, h, o = np.meshgrid(
        np.arange(12, 32), np.arange(10, 42, 2), np.arange(5, 16), indexing="ij"
    )
    mz = np.sort((c * 12 + h * 1.00782503 + o * 15.99491462 - 1.00727647).ravel())
    mz = mz[mz < 700]
    snr = np.where(np.random.default_rng(3).random(len(mz)) < 0.5, 5.0, 200.0)
    shifted = np.where(snr < 10, mz * (1 - 0.4e-6), mz)
    got = weak_offset(shifted, snr, lattice)
    inner = (mz > 350) & (mz < 600)
    assert np.median(got[inner & (snr < 10)]) == pytest.approx(0.4, abs=0.08)
    assert abs(np.median(got[inner & (snr > 10)])) < 0.05
    assert not weak_offset(shifted[:50], snr[:50], lattice).any()
