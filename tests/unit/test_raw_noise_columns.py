"""Шум и разрешение: от объекта Thermo до поиска серий."""

from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest

from src.core.io.raw_thermo_adapter import PEAK_COLUMNS, averaged_scan_to_df
from src.core.pipeline._segments import _merge_spectra
from src.core.spectrum import Spectrum, denoise, find_series, load_spectrum


def centroid(**changes):
    stream = dict(
        Masses=[200.0, 300.0],
        Intensities=[10.0, 90.0],
        Resolutions=[500_000.0, 0.0],
        Noises=[2.0, 3.0],
        Baselines=[1.0, 1.0],
        Charges=[0, 1],
    )
    stream.update(changes)
    return NS(HasCentroidStream=True, CentroidScan=NS(**stream))


def test_centroid_stream_keeps_instrument_columns():
    table = averaged_scan_to_df(centroid())
    assert list(table.columns) == list(PEAK_COLUMNS)
    assert table.snr.tolist() == [5.0, 30.0]
    assert table.fwhm[0] == pytest.approx(200 / 500_000)
    assert np.isnan(table.resolution[1]) and np.isnan(table.fwhm[1])


def test_profile_scan_has_no_invented_noise():
    scan = NS(
        HasCentroidStream=False,
        SegmentedScan=NS(Positions=[200.0, 200.1], Intensities=[1.0, 2.0]),
    )
    table = averaged_scan_to_df(scan)
    assert table[["noise", "resolution", "snr"]].isna().all().all()


def test_mismatched_array_is_an_error():
    with pytest.raises(ValueError, match="noise"):
        averaged_scan_to_df(centroid(Noises=[1.0]))


def test_empty_scan():
    empty = {k: [] for k in vars(centroid().CentroidScan)}
    assert averaged_scan_to_df(centroid(**empty)).empty


def test_noise_survives_load_and_denoise(tmp_path):
    n = 200
    table = pd.DataFrame(
        dict(
            mass=np.linspace(200, 600, n),
            intensity=np.r_[np.full(n - 20, 5.0), np.full(20, 500.0)],
            noise=np.arange(1.0, n + 1),
            resolution=400_000.0,
        )
    )
    path = tmp_path / "spectrum.json"
    table.to_json(path, orient="records")
    loaded = load_spectrum(str(path), mass_min=0, mass_max=1000)
    np.testing.assert_allclose(loaded.table["noise"], table["noise"])
    cleaned = denoise(loaded, force=2.0).table
    assert 0 < len(cleaned) <= n
    expected = np.interp(cleaned["mass"], table["mass"], table["noise"])
    np.testing.assert_allclose(cleaned["noise"], expected, rtol=1e-6)


def test_segment_noise_adds_in_quadrature():
    specs = [
        Spectrum(
            table=pd.DataFrame(
                dict(mass=[300.0], intensity=[y], noise=[s], resolution=[r])
            )
        )
        for y, s, r in ((10.0, 3.0, 1e5), (20.0, 4.0, 2e5))
    ]
    row = _merge_spectra(specs).table.iloc[0]
    assert (row.intensity, row.noise, row.resolution) == (30.0, 5.0, 2e5)


def test_noise_source_is_opt_in_and_checked():
    delta = 17.03448
    source = Spectrum(
        table=pd.DataFrame(
            dict(mass=[300.0], intensity=[1.0], brutto=["C15H8O7"], assign=[True])
        )
    )
    rng = np.random.default_rng(0)
    background = np.sort(rng.uniform(305, 330, 40))
    first = float(find_theoretical("C15H8O7") + delta)
    source.table["mass"] = first - delta
    target = Spectrum(
        table=pd.DataFrame(
            dict(
                mass=np.r_[background, first],
                intensity=np.r_[rng.uniform(1, 2, 40), 100.0],
                noise=80.0,
            )
        )
    )
    options = dict(ppm_tol=1.0, max_gaps=0, snr_min=3.0)
    mad = find_series(source, target, delta, **options)
    own = find_series(source, target, delta, noise_source="instrument", **options)
    assert mad.confirmed_length.max() == 1
    # По собственному шуму прибора S/N = 1.25: ступень не подтверждается.
    assert own.empty or own.confirmed_length.max() == 0
    with pytest.raises(ValueError, match="noise_source"):
        find_series(source, target, delta, noise_source="guess", **options)


def find_theoretical(brutto):
    from src.core.domain.molecule import parse_formula
    from src.core.spectrum._chem import exact_mass_from_counts
    from src.core.spectrum._generate import _neutral_to_ion_mass

    mass = exact_mass_from_counts(parse_formula(brutto))
    return _neutral_to_ion_mass(mass, "[M-H]-")
