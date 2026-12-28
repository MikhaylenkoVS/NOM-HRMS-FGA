"""Проверка ядра ``series_ilp`` на реальных и полусинтетических спектрах.

    python tools/research/validate_series_ilp.py real  --config sets.json
    python tools/research/validate_series_ilp.py synth --config sets.json
    python tools/research/validate_series_ilp.py prior --config sets.json

``sets.json``: ``{"F16": ["n.json", "cd3.json", "cd3co.json"], ...}``. Веса
модели здесь не подбираются.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.core.series_ilp import peaks as peak_module  # noqa: E402
from src.core.series_ilp.decoder import decode_series, lower_bound  # noqa: E402
from src.core.series_ilp.instrument import (  # noqa: E402
    InstrumentProfile,
    estimate_profile,
)
from src.core.series_ilp.model import SeriesParams, build_problems  # noqa: E402
from src.core.series_ilp.peaks import C13_SHIFT, HD_SHIFT, SHIFT  # noqa: E402
from src.core.series_ilp.posterior import exact_posterior, loopy_bp  # noqa: E402
from src.core.series_ilp.prior import evidence, fit_prior  # noqa: E402
from src.core.series_ilp.roots import reference_formulas  # noqa: E402
from src.core.spectrum import find_series  # noqa: E402
from tools.calibrate_instrument import prepare, read_peaks  # noqa: E402


class _Source:
    def __init__(self, table):
        self.table = table


def load(config):
    formulas = reference_formulas()
    paths = json.loads(Path(config).read_text(encoding="utf-8"))
    return [
        prepare(name, *[read_peaks(p) for p in three], formulas)
        for name, three in paths.items()
    ]


def params_for(sample, **options) -> SeriesParams:
    """Профиль, оценённый по самому набору (без ручной разметки)."""
    base = InstrumentProfile()
    base.sigma_ppm = {"A": 0.15, "B": 0.15}
    profile = estimate_profile([sample], sample["name"], base)
    profile.sigma_ppm = {e: max(0.15, v) for e, v in profile.sigma_ppm.items()}
    return SeriesParams(profile=profile, **options)


def baseline(peaks, roots, ppm=2.0, snr_min=0.0):
    """Длины текущего ``find_series`` без порога S/N."""
    source = _Source(
        pd.DataFrame(dict(brutto=roots.formula, mass=roots.mz, assign=True))
    )
    index = {round(x, 6): i for i, x in enumerate(roots.mz)}
    out = {}
    for e in "AB":
        target = _Source(
            pd.DataFrame(dict(mass=peaks[e].mz, intensity=peaks[e].intensity))
        )
        found = find_series(
            source, target, SHIFT[e], ppm_tol=ppm, max_gaps=0, snr_min=snr_min
        )
        out[e] = np.zeros(len(roots), int)
        for x, n in zip(found.mass_src, found.n_groups):
            out[e][index[round(x, 6)]] = n
    return out


def run_real(samples):
    for s in samples:
        params, roots = params_for(s), s["root_table"]
        result = decode_series(roots, *s["peaks"].values(), params)
        t, stats = result.table, result.stats
        print(f"\n{s['name']}: корней {len(roots)}", end=", ")
        keys = "components max_roots unproven cross_checked mismatch loopy seconds"
        print(", ".join(f"{k}={stats[k]}" for k in keys.split()))
        for e in "AB":
            seen = t[f"evidence_{e}"]
            sure = np.bincount(t[f"N95_{e}"], minlength=4).tolist()
            counts = np.bincount(t[f"L_{e}"], minlength=6).tolist()
            print(
                f"  {e}: длины {counts}, P(N>=k)>=0.95: {sure}, "
                f"серий с кандидатами {seen.sum()}"
            )
        decoy, naive, sure_decoy = [], [], []
        real = dict(SHIFT)
        try:
            for offset in (0.031, -0.031, 0.053, -0.053, 0.083, -0.083):
                SHIFT.update({e: v + offset for e, v in real.items()})
                fake = decode_series(
                    roots, *s["peaks"].values(), params, calibrate_masses=False
                )
                decoy.append(fake.table[["L_A", "L_B"]].to_numpy().sum())
                sure_decoy.append(fake.table[["N95_A", "N95_B"]].to_numpy().sum())
                naive.append(sum(v.sum() for v in baseline(s["peaks"], roots).values()))
        finally:
            SHIFT.update(real)
        assert peak_module.SHIFT is SHIFT
        total = t[["L_A", "L_B"]].to_numpy().sum()
        old = sum(v.sum() for v in baseline(s["peaks"], roots).values())
        print(f"  ложные/найденные ступени: ILP {np.mean(decoy) / total:.2%}", end="")
        sure = t[["N95_A", "N95_B"]].to_numpy().sum()
        print(f", нижняя граница {np.mean(sure_decoy) / sure:.2%}", end="")
        print(f", find_series ±2 ppm {np.mean(naive) / old:.2%}")
        t.insert(0, "formula", roots.formula.to_numpy())
        yield s["name"], t


def _merge(mz, y, r400=411_000.0):
    """Слить пики ближе 0.8 FWHM в один уширенный центроид."""
    order = np.argsort(mz)
    mz, y = mz[order], y[order]
    mz, y = mz[y > 0.5], y[y > 0.5]
    width = mz**1.5 / (r400 * 20.0)
    group = np.r_[0, np.cumsum(np.diff(mz) > 0.8 * width[1:])]
    total = np.bincount(group, y)
    center = np.bincount(group, y * mz) / total
    spread = np.bincount(group, y * (mz - center[group]) ** 2) / total
    width = np.sqrt((center**1.5 / (r400 * 20.0)) ** 2 + 5.55 * spread)
    return center, total, center / width


def synthesize(
    formulas,
    rng,
    noise_peaks=1500,
    first=0.62,
    decay=0.8,
    first_s=0.25,
    decay_s=0.15,
    sigma=0.22,
    conversion=1.0,
    groups=1.0,
    spread=0.2,
    n_max=5,
    flat=0.0,
):
    """Спектры опытов А и Б с известными длинами; шум равен 1.

    Огибающая биномиальная, лестница H/D (``first``, ``decay``) и 13C добавлены
    каждому иону. ``conversion`` и ``groups`` — множители степени превращения и
    доли групп, ``spread`` — разброс интенсивностей, ``flat`` > 0 заменяет
    огибающую случайной.
    ``obs_e`` — номер последней ступени, чей собственный сигнал не ниже 3,
    ``own_e`` — не ниже 2 (такой ион ещё может дать пик выше порога).
    """
    from scipy.stats import binom

    t = formulas.reset_index(drop=True).copy()
    m, oxygen, mz = len(t), t.O.to_numpy(), t.mz.to_numpy()
    ratio = np.clip(0.25 + 0.5 * oxygen / t.C.to_numpy(), 0.1, 0.7) * groups
    a = np.minimum(rng.binomial(n_max, ratio), oxygen // 2)
    b = np.minimum(rng.binomial(n_max, 0.35 * groups, m), oxygen - 2 * a)
    a[rng.random(m) < 0.12] = 0
    b[rng.random(m) < 0.15] = 0
    base = t.intensity.to_numpy() / np.median(t.intensity) * 25
    out = {}
    for e, n in (("A", a), ("B", b)):
        shape = (6, 6) if e == "A" else (5, 7)
        rate = np.clip(rng.beta(*shape, m) * conversion, 0.05, 0.9)
        start = np.exp(rng.normal(np.log(max(first, 1e-6)), first_s, m))
        fall = np.exp(rng.normal(np.log(decay), decay_s, (m, 5))).cumprod(1)
        ladder = np.c_[np.ones(m), start[:, None] * np.c_[np.ones(m), fall]]
        ladder *= np.arange(7) <= np.clip(t.H.to_numpy() - 2 * n, 0, 6)[:, None]
        ladder /= ladder.sum(1, keepdims=True)
        lines, heights = [], []
        observed, present = np.zeros(m, int), np.zeros(m, int)
        for k in range(n.max() + 1):
            y = base * binom.pmf(k, n, rate) * np.exp(rng.normal(0, spread, m))
            if flat:
                y = base / (n + 1) * np.exp(rng.normal(0, flat, m))
            if e == "A":
                last = np.where(
                    b == 0, rng.uniform(0.05, 0.3, m), rng.uniform(0.5, 1, m)
                )
                y = np.where((k == n) & (n > 0), y * last, y)
            else:
                y *= 0.85**k
            y = np.where(k <= n, y, 0.0)
            observed[(y * ladder[:, 0] >= 3) & (k <= n)] = k
            present[(y * ladder[:, 0] >= 2) & (k <= n)] = k
            for j in range(7):
                x = mz + k * SHIFT[e] + j * HD_SHIFT
                lines += [x, x + C13_SHIFT]
                heights += [
                    y * ladder[:, j],
                    y * ladder[:, j] * 0.0108 * t.C.to_numpy(),
                ]
        lines.append(
            rng.choice(mz, noise_peaks)
            + rng.integers(-20, 60, noise_peaks)
            + rng.normal(0, 0.035, noise_peaks)
        )
        heights.append(rng.lognormal(np.log(5), 0.6, noise_peaks))
        c, y, resolution = _merge(np.concatenate(lines), np.concatenate(heights))
        y = np.maximum(y + rng.normal(0, 1, len(y)), 0.1)
        error = rng.normal(0, np.sqrt(sigma**2 + (1.3 / y.clip(3)) ** 2))
        out[e] = pd.DataFrame(
            dict(mass=c * (1 + error * 1e-6), intensity=y, noise=1.0)
        ).assign(resolution=resolution)
        t[f"true_{e}"], t[f"obs_{e}"], t[f"own_{e}"] = n, observed, present
    return out, t


def pooled_formulas(samples):
    table = pd.concat([s["root_table"] for s in samples])
    group = table.groupby("formula")
    good = group.reliable.transform("max") | (group.mz.transform("size") >= 2)
    table = table[good].sort_values("intensity", ascending=False)
    return table.drop_duplicates("formula").sort_values("mz", ignore_index=True)


def reliability(p, ok):
    """Доля верных по корзинам заявленной вероятности."""
    edges = [0, 0.5, 0.7, 0.8, 0.9, 0.95, 0.99, 1.0001]
    frame = pd.DataFrame(dict(p=p, ok=ok, bin=pd.cut(p, edges, right=False)))
    return frame.groupby("bin", observed=True).agg(
        n=("ok", "size"), stated=("p", "mean"), right=("ok", "mean")
    )


def run_synth(samples, seeds=3):
    formulas = pooled_formulas(samples)
    print(f"формул {len(formulas)}")
    rows, train = [], None
    for seed in range(seeds):
        peaks, t = synthesize(formulas, np.random.default_rng(seed))
        lists = {e: peak_module.PeakList.from_frame(p, 3.0) for e, p in peaks.items()}
        profile_input = dict(name="synth", roots=t.mz.to_numpy(), peaks=lists)
        calibrated, info = {}, {}
        for e in "AB":
            refs = np.concatenate([t.mz + k * SHIFT[e] for k in (0, 1, 2)])
            calibrated[e], info[e] = peak_module.calibrate(lists[e], refs)
        profile_input.update(peaks=calibrated, calibration=info)
        params = params_for(profile_input)
        result = decode_series(t, *calibrated.values(), params, calibrate_masses=False)
        problems = build_problems(calibrated, t.mz, t.O, params)
        post = {}
        gap = []
        for problem in problems:
            exact = exact_posterior(problem).lengths
            post.update(exact)
            if len(problem.roots) > 1:
                approx = loopy_bp(problem).lengths
                gap += [np.abs(approx[k] - exact[k]).max() for k in exact]
        old = baseline(calibrated, t)
        methods = {
            "find_series": old,
            "ILP": {e: result.table[f"L_{e}"].to_numpy() for e in "AB"},
            "MAP по P": {
                e: np.array(
                    [
                        int(np.argmax(post[(r, e)])) if (r, e) in post else 0
                        for r in range(len(t))
                    ]
                )
                for e in "AB"
            },
        }
        if train is None:
            data = [(calibrated, t, params)]
            train = {c: fit_prior(data, c) for c in (True, False)}
        for constant, prior in train.items():
            found = decode_series(
                t,
                *calibrated.values(),
                params,
                calibrate_masses=False,
                bias=prior.bias(t, params),
            ).table
            name = f"априорный блок, {'константа' if constant else 'состав'}"
            methods[name] = {e: found[f"M_{e}"].to_numpy() for e in "AB"}
        for name, lengths in methods.items():
            row = dict(seed=seed, method=name)
            for e in "AB":
                row[f"obs_{e}"] = np.mean(lengths[e] == t[f"obs_{e}"])
                row[f"true_{e}"] = np.mean(lengths[e] == t[f"true_{e}"])
            rows.append(row)
        plain = {}
        for problem in build_problems(
            calibrated, t.mz, t.O, replace(params, use_hd=False)
        ):
            plain.update(exact_posterior(problem).lengths)
        print(
            f"\nseed {seed}: Loopy BP против точного, вероятность: макс. "
            f"{max(gap):.1e}, медиана {np.median(gap):.1e}, n={len(gap)}"
        )
        for label, source in (("с H/D", post), ("без H/D", plain)):
            for level in (0.9, 0.95, 0.99):
                k = {key: lower_bound(p, level) for key, p in source.items()}
                ok = [t[f"true_{e}"].iloc[r] >= v for (r, e), v in k.items() if v]
                print(
                    f"  {label}, P(N>=k)>={level}: утверждений {len(ok)} "
                    f"из {len(k)}, верно {np.mean(ok):.1%}"
                )
        keys = list(post)
        truth = np.array([t[f"obs_{e}"].iloc[r] for r, e in keys])
        p = np.array([post[k].max() for k in keys])
        ok = np.array([np.argmax(post[k]) for k in keys]) == truth
        print(f"  точная длина\n{reliability(p, ok).round(3).to_string()}")
    table = pd.DataFrame(rows).drop(columns="seed").groupby("method", sort=False)
    print("\n", table.mean().round(3).to_string())


def run_prior(samples):
    data = [(s["peaks"], s["root_table"], params_for(s)) for s in samples]
    for i, s in enumerate(samples):
        train = [d for j, d in enumerate(data) if j != i]
        values = {}
        for constant in (True, False):
            started = time.perf_counter()
            prior = fit_prior(train, constant)
            value, lengths, exact = evidence(*data[i][:2], data[i][2], prior)
            values[constant] = value
            mean = {
                e: np.sum(
                    [p @ np.arange(len(p)) for (_, x), p in lengths.items() if x == e]
                )
                / len(s["root_table"])
                for e in "AB"
            }
            print(
                f"{s['name']} отложен, {'константа' if constant else 'состав'}: "
                f"ln Z {value:.1f}, точно {exact}, средняя длина "
                f"{mean['A']:.2f}/{mean['B']:.2f}, {time.perf_counter() - started:.0f} с, "
                f"EM {[round(h) for h in prior.history]}"
            )
        gain = values[False] - values[True]
        print(f"  прирост {gain:+.1f} ({gain / len(s['root_table']):+.4f} на корень)")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("mode", choices=["real", "synth", "prior"])
    parser.add_argument("--config", required=True)
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    samples = load(args.config)
    if args.mode == "real":
        for name, table in run_real(samples):
            if args.out:
                Path(args.out).mkdir(parents=True, exist_ok=True)
                table.to_csv(Path(args.out) / f"series_{name}.csv", index=False)
    elif args.mode == "synth":
        run_synth(samples)
    else:
        run_prior(samples)


if __name__ == "__main__":
    main()
