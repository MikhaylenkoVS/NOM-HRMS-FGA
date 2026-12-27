"""Синтетический спектр известного состава: python -m tools.research.synthetic_spectrum src.csv

Формулы берутся из гладкой модели состава, не из назначений алгоритма.
Простой мир: ионы, 13C, шум, случайная ошибка массы. Физический мир
добавляет слияние близких пиков, дрейф калибровки, 13C2 и 18O. Параметры
подбираются по распределениям S/N, масс и расстояний между пиками; затем
классификатор проверяет, отличим ли результат от реального списка.
"""

import sys

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.model_selection import cross_val_score

import src.core.spectrum._posterior as post
from src.core.domain.molecule import parse_formula
from src.core.pipeline._calibration import _shifted, _source_calibration
from src.core.spectrum import FormulaSearchConfig, Spectrum, denoise, load_spectrum


def composition():
    c, h, o, k = np.meshgrid(
        np.arange(6, 45),
        np.arange(4, 70),
        np.arange(2, 25),
        np.arange(4),
        indexing="ij",
    )
    c, h, o, k = (v.ravel() for v in (c, h, o, k))
    n = np.select([k == 1, k == 2], [1, 2], 0)
    s = (k == 3).astype(int)
    ok = (h % 2 == n % 2) & (h <= 2 * c + 2 + n) & (o <= c)
    c, h, o, n, s, k = (v[ok] for v in (c, h, o, n, s, k))
    mass = 12 * c + 1.00782503207 * h + 15.99491461956 * o
    mass += 14.0030740048 * n + 31.972071 * s
    return np.c_[c, h, o, n, s], mass, k


def generate(theta, rng, world, tables):
    """``theta``: уровень, разброс, центр по C, доля z=2, число шумовых пиков."""
    level, spread, center, double, n_noise = theta
    counts, mass, k = tables
    c, h, o, _, s = counts.T.astype(float)
    smooth = level - ((c - center) / 9) ** 2 - ((o / c - 0.48) / 0.22) ** 2
    smooth -= ((h / c - 1.1) / 0.35) ** 2
    smooth -= np.array([0.0, 1.0, 1.5, 1.2])[k]
    parts = []
    for z in (1, 2):
        log = smooth + rng.normal(0, spread, len(c))
        if z == 2:
            log = log + np.log10(double) - np.maximum(0, (9 - o) / 3)
        mz = mass / z - 1.00727646688
        use = (log > 0) & (mz > 150) & (mz < 800)
        snr = 10 ** log[use]
        ion = np.flatnonzero(use)
        lines = [(0.0, np.ones(len(ion)))]
        a = 0.0108 * c[ion]
        lines.append((1.0033548, a))
        if world == "physical":
            lines += [(2.0067096, a**2 / 2), (2.0042449, 0.00205 * o[ion])]
            lines.append((1.9957959, 0.0447 * s[ion]))
        for number, (step, ratio) in enumerate(lines):
            tag = ion if number == 0 else np.full(len(ion), -2)
            parts.append(
                np.c_[mz[ion] + step / z, snr * ratio, tag, np.full(len(ion), z)]
            )
    noise = np.c_[
        rng.uniform(150, 800, int(n_noise)),
        2.3 + rng.exponential(0.6, int(n_noise)),
        np.full((int(n_noise), 2), -1),
    ]
    p = np.vstack([*parts, noise])
    p = p[p[:, 1] > 2.3]
    p[:, 0] *= 1 + rng.normal(0, 0.08 + 0.25 / p[:, 1]) * 1e-6
    p = p[np.argsort(p[:, 0])]
    if world == "physical":
        reach = 2.2e-3 * (p[:, 0] / 400) ** 1.5
        hidden = np.zeros(len(p), dtype=bool)
        for step in range(1, 9):
            near = p[step:, 0] - p[:-step, 0] < reach[:-step]
            left = p[:-step, 1] < p[step:, 1]
            hidden[:-step] |= near & left
            hidden[step:] |= near & ~left
        p = p[~hidden]
        knots = np.array([150, 200, 300, 550, 650, 800])
        drift = np.interp(p[:, 0], knots, [-1.5, -0.3, 0.1, 0.0, -0.5, -0.9])
        p[:, 0] *= 1 + drift * 1e-6
    table = pd.DataFrame(p, columns=["mass", "intensity", "ion", "z"])
    table["noise"] = 1.0
    return table


def features(mz, snr):
    gap = np.diff(mz) / mz[:-1] ** 1.5 * 8000
    log = np.log10(snr)
    left, right = np.r_[np.nan, gap], np.r_[gap, np.nan]
    return np.c_[
        mz,
        mz % 1,
        log,
        left,
        right,
        np.r_[np.nan, np.diff(log)],
        np.r_[np.diff(log), np.nan],
    ]


def distance(a, b):
    q = np.linspace(0.02, 0.98, 25)
    parts = [abs(np.log(len(a) / len(b)))]
    for col, scale in ((0, 100), (2, 0.3), (3, 3)):
        one, two = np.nanquantile(a[:, col], q), np.nanquantile(b[:, col], q)
        parts.append(np.mean(np.abs(one - two)) / scale)
    return sum(parts)


def score(table, counts, module):
    t = module.assign_posterior(Spectrum(table=table), FormulaSearchConfig(), 0, 1000)[
        0
    ]
    t = t.table
    true = t["ion"] >= 0
    named = t["brutto"].notna() | t["dianion_brutto"].notna()
    right = np.zeros(len(t), dtype=bool)
    for i in np.flatnonzero(true & named):
        row = t.iloc[i]
        text = row["brutto"] if row["ion_charge"] == 1 else row["dianion_brutto"]
        found = parse_formula(text)
        same = [found.get(e, 0) for e in "CHONS"] == counts[int(row["ion"])].tolist()
        right[i] = same and row["ion_charge"] == row["z"]
    return {
        "пиков": len(t),
        "ионов": int(true.sum()),
        "полнота": round(right.sum() / true.sum(), 3),
        "ошибочных": round((named & ~right).sum() / named.sum(), 3),
        "шуму": round(named[t["ion"] == -1].mean(), 3),
    }


def main(path, modules=(("код", post),), draws=300):
    src = load_spectrum(path, mass_min=0, mass_max=1000)
    _, peaks, info = _source_calibration(src, "[M-H]-")
    src = denoise(_shifted(src, peaks) if info.applied else src)
    t = src.table[src.table["mass"].between(150, 800)].sort_values("mass")
    real = features(t["mass"].to_numpy(), (t["intensity"] / t["noise"]).to_numpy())
    tables = composition()
    for world in ("simple", "physical"):
        rng = np.random.default_rng(5)
        best = (np.inf, None)
        for step in range(draws):
            if step < draws // 2:
                theta = rng.uniform([1, 0.2, 14, 0.03, 500], [3.5, 0.9, 30, 1.5, 12000])
            else:
                theta = best[1] * np.exp(rng.normal(0, 0.12, 5))
            fake = generate(theta, rng, world, tables)
            if len(fake) < 500:
                continue
            f = features(fake["mass"].to_numpy(), fake["intensity"].to_numpy())
            d = distance(real, f)
            if d < best[0]:
                best = (d, theta)
        fake = generate(best[1], rng, world, tables)
        f = features(fake["mass"].to_numpy(), fake["intensity"].to_numpy())
        x, y = np.vstack([real, f]), np.r_[np.ones(len(real)), np.zeros(len(f))]
        order = rng.permutation(len(x))
        model = HistGradientBoostingClassifier()
        auc = cross_val_score(model, x[order], y[order], cv=4, scoring="roc_auc").mean()
        print(f"{world}: расхождение {best[0]:.2f}, AUC {auc:.3f}", best[1].round(2))
        for name, module in modules:
            print("  ", name, score(fake.copy(), tables[0], module), flush=True)


if __name__ == "__main__":
    for item in sys.argv[1:]:
        print(item)
        main(item)
