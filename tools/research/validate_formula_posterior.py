"""Проверка назначения формул: python -m tools.research.validate_formula_posterior src.csv ...

1. Изотоп как независимый свидетель: формулы выбираются без 13C, затем
   смотрим, где стоит пик 13C: на +1.0034 Да (z = 1) или +0.5017 Да (z = 2).
2. Ложные назначения: массы случайно сдвигаются на 1.5-12 мДа, верных
   формул не остаётся, всё назначенное ложно.
"""

import sys

import numpy as np

import src.core.spectrum._posterior as post
from src.core.pipeline._calibration import _shifted, _source_calibration
from src.core.spectrum import FormulaSearchConfig, denoise, load_spectrum


def main(paths):
    for path in paths:
        src = load_spectrum(path, mass_min=0, mass_max=1000)
        _, peaks, info = _source_calibration(src, "[M-H]-")
        src = denoise(_shifted(src, peaks) if info.applied else src)
        t = src.table.sort_values("mass")
        mz, y = t["mass"].to_numpy(), t["intensity"].to_numpy()
        snr = y / t["noise"].to_numpy()
        use = post.find_c13(mz, y)[0] < 0
        iso = [post._isotope_ratio(mz, y, post.C13_STEP / z) for z in (1, 2)]
        masked = [post._isotope_masked(mz, y, post.C13_STEP / z)[use] for z in (1, 2)]
        crowded = post._crowded(mz, y)[use]
        cfg = FormulaSearchConfig()
        lattice = post.build_lattice(
            1001.0, tuple((e, *cfg.ranges[e]) for e in "CHONS"), cfg.max_hc, cfg.max_oc
        )
        mz = mz * (1 + post.local_offset(mz, y, snr, lattice) * 1e-6)
        zero = np.zeros(use.sum())
        saved = post.CFG["isotope_min_snr"]
        post.CFG["isotope_min_snr"] = np.inf
        blind = post.posterior(mz[use], snr[use], zero, zero, lattice, crowded=crowded)
        post.CFG["isotope_min_snr"] = saved
        ok = post.accept(blind["P"].to_numpy(), post.CFG["fdr"])
        j = blind["index"].to_numpy()
        print(f"\n{path}: без изотопов назначено {ok.sum()}")
        for z in (1, 2):
            c13 = post.C13_RATIO * lattice.counts[j, 0]
            pick = ok & (lattice.charge[j] == z) & (c13 * snr[use] > 5)
            pick &= ~masked[z - 1]
            for k, step in enumerate(("1.0034", "0.5017")):
                r = iso[k][use][pick] / c13[pick]
                share = np.mean((r > 0.4) & (r < 1.8))
                print(f"  z={z}, пиков {pick.sum()}: 13C на +{step} у {share:.0%}")
        rng = np.random.default_rng(0)
        for _ in range(3):
            jump = rng.uniform(1.5e-3, 12e-3, use.sum()) * rng.choice(
                [-1, 1], use.sum()
            )
            x = mz[use] + jump
            o = np.argsort(x)
            fake = post.posterior(
                x[o],
                snr[use][o],
                iso[0][use][o],
                iso[1][use][o],
                lattice,
                [m[o] for m in masked],
                crowded[o],
            )
            n = post.accept(fake["P"].to_numpy(), post.CFG["fdr"]).sum()
            print(f"  сдвинутые массы: назначено {n}")


if __name__ == "__main__":
    main(sys.argv[1:])
