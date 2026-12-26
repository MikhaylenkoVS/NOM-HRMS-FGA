"""Оценить профиль прибора по триплетам спектров и записать его в JSON.

Пример::

    python tools/calibrate_instrument.py --name orbitrap-elite \\
        --set F16 f16_n.json f16_cd3.json f16_cd3co.json \\
        --set F14 f14_n.json f14_cd3.json f14_cd3co.json \\
        --out orbitrap-elite.json

Вход — усреднённые спектры (JSON из RAW, CSV, XLSX) с колонками ``mass``,
``intensity`` и, если есть, ``noise``, ``resolution``. Для другого прибора
меняется только профиль: ``--resolution-power 1`` для FT-ICR, ``0`` для TOF.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.series_ilp.decoder import calibrate_derivatives  # noqa: E402
from src.core.series_ilp.instrument import (  # noqa: E402
    InstrumentProfile,
    estimate_profile,
)
from src.core.series_ilp.peaks import PeakList  # noqa: E402
from src.core.series_ilp.roots import (  # noqa: E402
    assign_roots,
    calibrate_source,
    reference_formulas,
)
from src.core.spectrum import load_spectrum  # noqa: E402


def read_peaks(path: str, sep: str = ",") -> PeakList:
    """Спектр с диска → :class:`PeakList` (S/N не ниже 3)."""
    spectrum = load_spectrum(path, sep=sep, mass_min=0.0, mass_max=2000.0)
    return PeakList.from_frame(spectrum.table)


def prepare(name, source, dmet, dacet, formulas) -> dict:
    """Калибровка триплета и надёжные корни для :func:`estimate_profile`."""
    source, info = calibrate_source(source, formulas)
    roots = assign_roots(source, formulas)
    strong = roots.loc[roots.snr > 15, "mz"].to_numpy()
    peaks, calibration = calibrate_derivatives({"A": dmet, "B": dacet}, strong)
    return dict(
        name=name,
        source=source,
        source_calibration=info,
        root_table=roots,
        roots=roots.loc[roots.reliable, "mz"].to_numpy(),
        peaks=peaks,
        calibration=calibration,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--set",
        nargs=4,
        action="append",
        required=True,
        metavar=("NAME", "SRC", "CD3", "CD3CO"),
    )
    parser.add_argument("--name", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--sep", default=",")
    parser.add_argument("--resolution-power", type=float, default=0.5)
    args = parser.parse_args(argv)

    formulas = reference_formulas()
    samples = []
    for name, *paths in args.set:
        spectra = [read_peaks(p, args.sep) for p in paths]
        sample = prepare(name, *spectra, formulas)
        samples.append(sample)
        print(f"{name}: надёжных корней {len(sample['roots'])}")
        infos = {"исходный": sample["source_calibration"], **sample["calibration"]}
        for label, info in infos.items():
            state = (
                f"сигма {info.sigma:.2f} ppm, сдвиг {info.offset_ppm:+.2f} ppm, "
                f"опор {info.n_refs}"
                if info.applied
                else f"не применена: {info.reason}"
            )
            print(f"  {label}: {state}")
    base = InstrumentProfile(resolution_power=args.resolution_power)
    profile = estimate_profile(samples, args.name, base)
    profile.save(args.out)
    print(f"Профиль записан: {args.out}")
    for exp in "AB":
        print(
            f"  опыт {exp}: сигма {profile.sigma_ppm[exp]:.2f} ppm, "
            f"rho(H/D) {profile.rho_hd[exp]:.2f}, разброс {profile.s_hd[exp]:.2f}, "
            f"пар лестницы {profile.n_hd[exp]}"
        )
    print(f"  R(400) = {profile.r400:.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
