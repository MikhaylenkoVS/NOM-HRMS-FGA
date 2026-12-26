"""Сквозной запуск: инструмент калибровки, этап пайплайна, априорный блок."""

import numpy as np
import pandas as pd
import pytest

from src.core.pipeline._calibration import calibrate_triple, offset_warning
from src.core.pipeline._series_ilp import add_series_ilp
from src.core.pipeline._run import run_pipeline
from src.core.series_ilp import InstrumentProfile, SeriesParams
from src.core.series_ilp.peaks import SHIFT, PeakList
from src.core.series_ilp.prior import LengthPrior, evidence, fit_prior
from src.core.series_ilp.roots import formula_text, reference_formulas
from src.core.spectrum import Spectrum

FORMULAS = reference_formulas(280, 420)
CHO = FORMULAS[(FORMULAS.N == 0) & (FORMULAS.S == 0) & (FORMULAS.O >= 5)]


def sample(n=150, cooh=2, oh=1):
    """``n`` соединений с одинаковыми сериями без посторонних пиков."""
    roots = CHO.iloc[:: len(CHO) // n].head(n).reset_index(drop=True)
    roots["brutto"] = [formula_text(r) for _, r in roots.iterrows()]
    spectra = {}
    for exp, size in (("A", cooh), ("B", oh)):
        steps = [roots.mz + k * SHIFT[exp] for k in range(size + 1)]
        mass = np.sort(np.concatenate(steps))
        spectra[exp] = pd.DataFrame(dict(mass=mass, intensity=100.0, noise=1.0))
    return roots, spectra


def test_stage_adds_columns_and_keeps_old_ones():
    roots, spectra = sample()
    result = pd.DataFrame(dict(brutto=roots.brutto, N_COOH=9, N_OH=9))
    result.loc[len(result)] = [None, 0, 0]
    dmet, dacet = (Spectrum(table=spectra[e]) for e in "AB")
    out, notes = add_series_ilp(result, dmet, dacet, "[M-H]-")
    assert (out[["N_COOH", "N_OH"]].iloc[:-1] == 9).all().all()
    named = out.iloc[:-1]
    assert (named.ILP_N_COOH == 2).mean() > 0.9
    assert (named.ILP_N_OH == 1).mean() > 0.9
    assert (named.ILP_N_COOH_min <= named.ILP_N_COOH_max).all()
    assert out.iloc[-1].filter(like="ILP_").isna().all()
    assert any("профиль прибора не задан" in n for n in notes)


def test_unknown_engine_is_rejected():
    with pytest.raises(ValueError, match="series_engine"):
        run_pipeline(series_engine="magic")


def test_calibration_tool_writes_a_loadable_profile(tmp_path):
    from tools.calibrate_instrument import main

    roots, spectra = sample(400)
    source = pd.DataFrame(dict(mass=roots.mz, intensity=100.0, noise=1.0))
    paths = []
    for name, table in (("s", source), ("a", spectra["A"]), ("b", spectra["B"])):
        paths.append(str(tmp_path / f"{name}.csv"))
        table.to_csv(paths[-1], index=False)
    out = tmp_path / "profile.json"
    args = ["--set", "demo", *paths, "--name", "demo", "--out", str(out)]
    assert main(args) == 0
    profile = InstrumentProfile.load(out)
    assert profile.name == "demo" and profile.datasets == ["demo"]


def test_prior_learns_composition_dependence():
    """Длина 2 у лёгких, 0 у тяжёлых: признаки состава повышают evidence."""
    pytest.importorskip("scipy")
    roots, spectra = sample()
    heavy = roots.mz > roots.mz.median()
    a = spectra["A"]
    drop = np.concatenate([roots.mz[heavy] + k * SHIFT["A"] for k in (1, 2)])
    a = a[~a.mass.round(5).isin(np.round(drop, 5))]
    peaks = {"A": PeakList.from_frame(a), "B": PeakList.from_frame(spectra["B"])}
    params = SeriesParams()
    data = [(peaks, roots, params)]
    value = {}
    for constant in (True, False):
        prior = fit_prior(data, constant, iterations=3)
        assert prior.history == sorted(prior.history)
        value[constant] = evidence(*data[0], prior)[0]
    assert value[False] > value[True] + 10


def test_prior_respects_oxygen():
    prior = LengthPrior({"A": np.zeros((1, 11)), "B": np.zeros((1, 13))}, True)
    roots = pd.DataFrame(dict(mz=[300.0], C=[15], H=[8], O=[3]))
    p = np.exp(prior.log_prob(roots, "A")[0])
    np.testing.assert_allclose(p[:2], 0.5)
    assert (p[2:] == 0).all()


def shifted_sample(ppm):
    roots, spectra = sample(400)
    source = pd.DataFrame(dict(mass=roots.mz, intensity=100.0, noise=1.0))
    tables = [source, spectra["A"], spectra["B"]]
    return roots, [Spectrum(table=t.assign(mass=t.mass * (1 + ppm))) for t in tables]


def test_mass_calibration_removes_a_common_offset():
    roots, spectra = shifted_sample(-1.7e-6)
    src, dmet, _, notes = calibrate_triple(*spectra, "[M-H]-")
    error = (src.table.mass.to_numpy() - roots.mz.to_numpy()) / roots.mz * 1e6
    assert np.abs(error).max() < 0.05
    nearest = np.abs(dmet.table.mass.to_numpy()[:, None] - roots.mz.to_numpy()).min(0)
    assert (nearest / roots.mz * 1e6).max() < 0.05
    assert len(notes) == 3 and "-1.70 ppm" in notes[0]


def test_offset_is_reported_when_calibration_is_off():
    _, (src, _, _) = shifted_sample(-1.7e-6)
    assert "--calibrate-masses" in offset_warning(src, "[M-H]-", 1.0)
    _, (src, _, _) = shifted_sample(0.0)
    assert offset_warning(src, "[M-H]-", 1.0) is None
    src.table = src.table.drop(columns="noise")
    assert offset_warning(src, "[M-H]-", 1.0) is None
