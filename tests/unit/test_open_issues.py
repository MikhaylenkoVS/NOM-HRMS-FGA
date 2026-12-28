"""Приёмка исправлений: форма серий, статус проверок RAW, отрезки, границы."""

import inspect
import math

import numpy as np
import pandas as pd
import pytest

from src.configs import CHEM, PIPELINE
from src.core.domain.spectrum import Spectrum
from src.core.pipeline import _run, _segments
from src.core.pipeline._helpers import raw_for, raw_shift
from src.core.series_ilp import decode_series
from src.core.spectrum._penalty import PenaltyWeights
from src.core.spectrum._series import _theor_ion_mass_cached, find_series
from src.core.spectrum._shape import NOT_TESTED, OK, VIOLATED, shape_check
from tools.diagnostics.penalty_calibration_f16 import _reweight, evaluate

CD3 = float(CHEM.derivatization_shifts["delta_cd3"])
M0 = _theor_ion_mass_cached("C20H20O8", "[M-H]-")


def spectrum(steps, noise=None, extra=()):
    rows = [(M0 + k * CD3, y) for k, y in steps] + list(extra)
    table = pd.DataFrame(rows, columns=["mass", "intensity"]).sort_values("mass")
    if noise:
        table["noise"] = noise
    return Spectrum(table=table.reset_index(drop=True))


def source(extra=()):
    rows = [(M0, 1e6, "C20H20O8", True)] + [(m, 1e5, None, False) for m in extra]
    columns = ["mass", "intensity", "brutto", "assign"]
    return Spectrum(table=pd.DataFrame(rows, columns=columns))


def search(deriv, src=None, **kw):
    return find_series(src or source(), deriv, CD3, ppm_tol=2.0, snr_min=0.0, **kw)


# ── форма распределения ──────────────────────────────────────────────────


@pytest.mark.parametrize("groups", [[0.9] * 6, [0.05] * 6, [0.99, 0.6, 0.2, 0.1]])
@pytest.mark.parametrize("ionization", [0.3, 1.0, 3.0])
def test_independent_groups_never_violate(groups, ionization):
    """Любая конверсия, разная у групп, и плавный множитель ионизации."""
    dist = np.array([1.0])
    for p in groups:
        dist = np.convolve(dist, [1 - p, p])
    steps = {k: (y * ionization**k * 1e6, 0.0) for k, y in enumerate(dist)}
    assert shape_check(steps)["status"] == OK


def test_foreign_peak_is_flagged_and_unknown_error_is_not_tested():
    steps = {0: (1e5, 0.01), 1: (1e4, 0.01), 2: (1e5, 0.01)}
    assert shape_check(steps)["status"] == VIOLATED
    steps[1] = (1e4, math.nan)
    assert shape_check(steps)["status"] == NOT_TESTED


def test_rising_series_is_kept():
    """Рост интенсивности при высокой конверсии нормален."""
    rising = spectrum(enumerate((1e4, 5e4, 2e5, 6e5)))
    row = search(rising, profile_check=True).iloc[0]
    assert row.confirmed_length == 3
    assert not any("intensity_profile" in d["penalties"] for d in row.step_details)


def test_shape_violation_keeps_the_series():
    odd = spectrum(enumerate((1e5, 1e4, 1e5)), noise=100.0)
    row = search(odd, profile_check=True, noise_source="instrument").iloc[0]
    assert row["shape"] == VIOLATED
    assert not row.profile_ok
    assert row.n_groups == 2


# ── статус проверок по RAW ───────────────────────────────────────────────


def test_missing_raw_is_reported():
    checks = search(spectrum([(1, 1e5)])).attrs["checks"]
    assert checks["наложения"].startswith("не выполнена")
    assert checks["профиль"].startswith("не выполнена")


def test_broken_raw_is_reported():
    checks = search(spectrum([(1, 1e5)]), raw_path="missing.raw").attrs["checks"]
    assert checks["профиль"].startswith("не выполнена")


def test_averaged_csv_is_not_used_as_raw():
    assert raw_for(None, "a.csv") is None
    assert raw_for(None, "a.RAW") == "a.RAW"
    assert raw_for("b.raw", "a.csv") == "b.raw"


def test_raw_is_read_on_its_own_mass_scale(monkeypatch):
    """После калибровки проверки обращаются к RAW по исходным массам."""
    asked = []

    class Resolver:
        def __init__(self, *args, **kwargs):
            pass

        def resolve(self, lo, hi):
            asked.append((lo + hi) / 2)
            return {"n_peaks": 2}

    monkeypatch.setattr("src.core.spectrum._profile_resolve.ProfileResolver", Resolver)
    calibrated = spectrum([(1, 1e5)])
    loaded = Spectrum(table=calibrated.table.assign(mass=lambda t: t.mass * 1.00001))
    shift = raw_shift(loaded, calibrated)
    search(calibrated, source([M0 + CD3]), raw_path="x.raw", raw_shift=shift)
    assert asked == [pytest.approx((M0 + CD3) * 1.00001, rel=1e-7)]
    assert raw_shift(loaded, loaded) is None


# ── отрезки хроматограммы ────────────────────────────────────────────────


def test_segments_pass_every_setting_through(tmp_path, monkeypatch):
    seen = []

    def fake(**kw):
        seen.append(kw)
        inspect.signature(_run.run_pipeline).bind(**kw)
        return _segments.PipelineRunResult(
            table=pd.DataFrame({"N_COOH": [1], "N_OH": [0]}),
            stats=_segments.PipelineStats(),
        )

    monkeypatch.setattr(_segments, "run_pipeline", fake)
    path = tmp_path / "s.csv"
    pd.DataFrame({"mass": [200.0, 300.0], "intensity": [1.0, 2.0]}).to_csv(
        path, index=False
    )
    options = dict(
        max_gaps=1,
        require_first_step=True,
        ratios_enabled=True,
        max_xc=0.5,
        series_engine="ilp",
        calibrate_masses=True,
    )
    res = _segments.run_pipeline_segmented(path, path, path, **options)
    assert not res.errors
    assert len(res.table) == 1
    assert options.items() <= seen[0].items()


def test_gui_settings_are_accepted_by_both_modes():
    names = set(inspect.signature(_run.run_pipeline).parameters)
    own = set(inspect.signature(_segments.run_pipeline_segmented).parameters)
    assert set(PIPELINE.run_pipeline_defaults) <= names
    assert own - {"options"} <= names | {"segment_width", "rt_min", "rt_max"}


# ── ILP: доказанная граница не больше длины ──────────────────────────────


def test_length_is_never_below_the_proven_bound():
    rng = np.random.default_rng(5)
    mz = np.sort(rng.uniform(250, 550, 400))
    truth = rng.integers(0, 5, len(mz))
    peaks = [
        (m + k * CD3, 10 ** rng.uniform(3, 6))
        for m, n in zip(mz, truth)
        for k in range(n + 1)
    ]
    table = pd.DataFrame(peaks, columns=["mass", "intensity"]).sort_values("mass")
    table["noise"] = 200.0
    roots = pd.DataFrame({"mz": mz, "O": 12})
    result = decode_series(roots, table, table.iloc[:0])
    t = result.table
    assert (t.N95_A > 0).sum() > 100
    for column in ("L_A", "Lmin_A", "M_A"):
        assert (t.N95_A <= t[column]).all(), column
    assert (t.L_A <= t.Lmax_A).all()


# ── калибровка штрафов и кэш ─────────────────────────────────────────────


def test_overlap_weight_changes_the_confirmed_length():
    overlapped = search(spectrum(enumerate((1e5, 1e5, 1e5))), source([M0 + 2 * CD3]))
    light = _reweight(overlapped, PenaltyWeights(source_overlap_max=1.0))
    heavy = _reweight(overlapped, PenaltyWeights(source_overlap_max=100.0))
    assert light.iloc[0].tolist() == [2, 2]
    assert heavy.iloc[0].tolist() == [1, 2]


def test_calibration_reports_both_lengths():
    found = search(spectrum(enumerate((1e5, 1e5, 1e5))))
    out = evaluate({"g": found}, {"g": found.iloc[:0]}, PenaltyWeights(), 85.0)
    assert out["g_confirmed_ge2"] == out["g_full_ge2"] == 1
    assert out["g_confirmed_fdr2"] == out["g_full_fdr2"] == 0.0


def test_allow_gaps_reaches_the_cache_key():
    """Синоним сводится к ``max_gaps`` до построения ключа."""
    text = inspect.getsource(_run.run_pipeline)
    key = text.index("_cache_key = hash(")
    assert text.index("if allow_gaps is False:") < key
    assert "max_gaps" in text[key : text.index("if use_cache and")]


def test_diagnostics_have_no_personal_paths(project_root):
    for path in (project_root / "tools").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "D:/Temp" not in text and "C:/Users" not in text, path.name


def test_vectorised_block_decoding_matches_the_loop():
    from src.core.formula_db import _packed as packed

    rng = np.random.default_rng(3)
    counts = rng.integers(0, [40, 8, 20, 3, 3], size=(4000, 5))
    codes = [packed.pack_c_n_o_s_p(*map(int, row)) for row in counts]
    raw = np.array(codes, dtype="<u4").tobytes()
    bounds = (40_000_000_000_000, 60_000_000_000_000, 100_000_000_000_000)
    slow = packed.decode_block(raw, *bounds)
    mass, atoms, h = packed.decode_arrays(raw, *bounds)
    assert len(slow) > 100
    assert mass.tolist() == [f["mass_u"] for f in slow]
    assert h.tolist() == [f["H"] for f in slow]
    assert atoms.tolist() == [[f[el] for el in packed.ELEMENTS] for f in slow]
    assert packed.byte_unshuffle_uint32_le(packed.byte_shuffle_uint32_le(raw)) == raw


def test_manifest_detects_a_changed_file(tmp_path):
    from tools.data_manifest import main

    data, manifest = tmp_path / "data", str(tmp_path / "m.json")
    data.mkdir()
    (data / "a.csv").write_text("1")
    assert main(["create", str(data), manifest]) == 0
    assert main(["check", str(data), manifest]) == 0
    (data / "a.csv").write_text("2")
    assert main(["check", str(data), manifest]) == 1


def test_two_series_proven_by_one_peak_stay_consistent():
    """Общий пик достаётся одной серии; граница второй снижается."""
    roots = pd.DataFrame({"mz": [M0, M0 + CD3], "O": [8, 8]})
    peaks = [(M0 + k * CD3, 1e6) for k in range(4)]
    table = pd.DataFrame(peaks, columns=["mass", "intensity"]).assign(noise=1e3)
    t = decode_series(roots, table, table.iloc[:0], calibrate_masses=False).table
    assert (t.N95_A <= t.L_A).all()
    assert (t.N95_A <= t.Lmin_A).all()
