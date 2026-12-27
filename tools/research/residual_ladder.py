"""Ступени надёжности для пиков, оставшихся после kmd_iterate.

Запуск: python -m tools.research.residual_ladder kmd.csv out.csv [--blind]

Вход — таблица kmd_iterate. Для каждого пика перебираются составы классов
CLASSES в окне 0.9 ppm; оценку даёт бустинг по признакам рядов, массы и
интенсивности, обученный отличать цели от тех же пиков со случайным сдвигом
1.5–12 мДа. Доля ложных q считается по сдвинутым пикам.
0. CHO с z = 3: дробная масса 0.33–0.42 или 0.66–0.76 и сосед с шагом 1/3.
1. q <= 5%, отрыв от второго варианта. 2. q <= 10%, то же.
3. q <= 20%. 4. Лучший кандидат, не доказательство. В variants — все прочие.
Ступени 3 и 4 — статус "неоднозначно": отнесение есть, формула не установлена.
Искажения на крыльях сильных пиков исключаются по избытку над фоном пар
(расстояние в мДа при m/z 400, масштаб m^1.5), P >= 0.5 и во всех третях масс.
"""

import argparse
from collections import Counter

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

import src.core.spectrum._posterior as post
import tools.research.kmd_iterate as kmd

kmd.HETERO.setdefault("Na", (22.98976928, 1))
SHAPE = kmd.SHAPE
CLASSES = [
    *((c, 1) for c in ("", "N", "S", "NN", "NS", "SS", "NNN", "NNS", "Cl", "P")),
    ("ClNa", 1),
    *((c, 2) for c in ("", "N", "S", "NN", "NS", "SS", "NNN", "NNS")),
    *((c, 3) for c in ("", "N", "S")),
]
TOL, DECOYS = 0.9, 6
STAGES = ((1, 0.05, 0.7, 5), (2, 0.10, 0.7, 4), (3, 0.20, -1.0, 1), (4, 2.0, -1.0, 1))
WING, WING_STEP = 3.6, 0.4
# масса SH4 - C3, Да; допуск разности двух масс, ppm
SH4_C3, SULFUR_PPM = 0.0033708, 0.9
ROW, CLS, IDX, PPM = range(4)


def allowed(cls):
    """Составы класса внутри химически разумной области."""
    g = kmd.grid(*cls)
    c, h, o = np.unravel_index(g.index, SHAPE)
    n = cls[0].count("N")
    dbe = c - h / 2 - n / 2 + 1
    ok = (h <= 2.05 * c + 2 + n) & (o <= c) & (o >= 0.08 * c)
    ok &= (dbe >= 0) & (c - h / 2 + 1 <= 0.9 * c)
    if cls[1] == 3:
        ok &= h >= 0.45 * c
    return g.index[ok], g.mz[ok]


def shifted(a, unit, sign):
    out = np.full_like(a, np.nan)
    dst, src = [], []
    for size, d in zip(a.shape, unit):
        d *= sign
        dst.append(slice(max(0, -d), size - max(0, d)))
        src.append(slice(max(0, d), size - max(0, -d)))
    out[tuple(dst)] = a[tuple(src)]
    return out


class Network:
    """Занятые составы и сводка по их соседям в рядах."""

    def __init__(self, assigned):
        self.taken, self.stats = {}, {}
        for cls, (index, logy) in assigned.items():
            g = np.full(SHAPE, np.nan, np.float32)
            g.ravel()[index] = logy
            near = np.array([shifted(g, u, s) for u in kmd.STEPS for s in (1, -1)])
            far = np.zeros(SHAPE, np.int8)
            for u in kmd.STEPS[:4]:
                for s in (1, -1):
                    far += np.isfinite(shifted(g, tuple(2 * v for v in u), s))
            has = np.isfinite(near)
            n = has.sum(0)
            mean = np.where(has, near, 0).sum(0) / np.maximum(n, 1)
            top = np.where(has, near, -9.0).max(0)
            both = (has[::2] & has[1::2]).sum(0)
            self.taken[cls] = np.isfinite(g).ravel()
            counts = (v.astype(np.int8).ravel() for v in (n, far, both))
            n8, far, both = counts
            sizes = [v.astype(np.float32).ravel() for v in (mean, top)]
            self.stats[cls] = [n8, *sizes, far, both]

    def at(self, cls, index):
        if cls not in self.stats:
            return np.zeros((5, len(index)))
        return np.array([v[index] for v in self.stats[cls]], dtype=float)


def candidates(x, snr, logy, net, assigned, allx, ally):
    """Строки: пик, класс, состав, |ppm|, признаки."""
    total = np.log(max(sum(len(v[0]) for v in assigned.values()), 1))
    out = []
    for number, cls in enumerate(CLASSES):
        index, mz = allowed(cls)
        first = np.searchsorted(mz, x)
        for d in (-1, 0):
            j = (first + d).clip(0, len(mz) - 1)
            ppm = np.abs(mz[j] - x) / x * 1e6
            row = np.flatnonzero(ppm < TOL)
            i = index[j[row]]
            if cls in net.taken:
                free = ~net.taken[cls][i]
                row, i = row[free], i[free]
            if not len(row):
                continue
            n, mean, top, far, both = net.at(cls, i)
            cho = ("", cls[1])
            twin = net.taken[cho][i] if cho in net.taken else np.zeros(len(i))
            parent = np.zeros(len(i))
            if "N" in cls[0].replace("Na", ""):
                q = x[row] - kmd.CH_TO_N / cls[1]
                k = post._nearest(allx, q)
                hit = np.abs(allx[k] - q) / q * 1e6 < 0.7
                parent = np.where(hit, np.log(ally[k]) - logy[row], -3)
            c, h, o = np.unravel_index(i, SHAPE)
            one = np.ones(len(i))
            size = len(assigned[cls][0]) if cls in assigned else 0
            out.append(
                np.c_[
                    row, one * number, i, ppm[row], n, far, both,
                    np.where(n > 0, logy[row] - mean, 0),
                    np.where(n > 0, logy[row] - top, 0),
                    net.at(cho, i)[0], twin, parent, h / c, o / c, c - h / 2 + 1, c,
                    one * (np.log(size + 1) - total), one * cls[1], snr[row],
                ]
            )  # fmt: skip
    return np.concatenate(out)


def options(x, assigned):
    """Все свободные составы в окне TOL для каждой массы, ближайшие первыми."""
    rows = [[] for _ in x]
    for cls in CLASSES:
        index, mz = allowed(cls)
        taken = assigned.get(cls, ([],))[0]
        lo = np.searchsorted(mz, x * (1 - TOL * 1e-6))
        hi = np.searchsorted(mz, x * (1 + TOL * 1e-6), side="right")
        for r in np.flatnonzero(hi > lo):
            for j in range(lo[r], hi[r]):
                if index[j] not in taken:
                    rows[r].append((abs(mz[j] - x[r]) / x[r] * 1e6, cls, int(index[j])))
    return [sorted(v) for v in rows]


def score(target, decoy):
    """Оценки целей и ложных; пики обучения и оценки не пересекаются."""
    data = np.r_[target, decoy]
    real = np.r_[np.ones(len(target), bool), np.zeros(len(decoy), bool)]
    fold = data[:, ROW].astype(int) % 5
    weight = np.where(real, 1.0, len(target) / len(decoy))
    out, use = np.zeros(len(data)), real.copy()
    for _ in range(3):
        for f in range(5):
            tr = (fold != f) & (~real | use)
            m = HistGradientBoostingClassifier(
                max_iter=150, learning_rate=0.07, max_leaf_nodes=12,
                min_samples_leaf=60, l2_regularization=5, random_state=0,
            )  # fmt: skip
            m.fit(data[tr, PPM:], real[tr], sample_weight=weight[tr])
            out[fold == f] = m.decision_function(data[fold == f, PPM:])
        use = real & (out > np.quantile(out[~real], 0.95))
    return out[: len(target)], out[len(target) :]


def best(rows, value, n):
    """Лучший кандидат каждого пика, его оценка и отрыв от второго."""
    order = np.lexsort((-value, rows))
    r = rows[order]
    first = np.r_[True, r[1:] != r[:-1]]
    which, top, second = np.full(n, -1), np.full(n, -99.0), np.full(n, -99.0)
    which[r[first]], top[r[first]] = order[first], value[order[first]]
    k = np.flatnonzero(first) + 1
    k = k[k < len(r)]
    k = k[~first[k]]
    second[r[k]] = value[order[k]]
    return which, top, top - second


def q_values(top, decoy):
    order = np.argsort(-top)
    false = np.searchsorted(np.sort(-decoy.ravel()), -top[order], side="right")
    rate = false / len(decoy) / np.arange(1, len(top) + 1)
    q = np.empty(len(top))
    q[order] = np.minimum.accumulate(rate[::-1])[::-1]
    return np.minimum(q, 1)


def wing_pairs(t, part):
    """Слабый пик и сильный сосед (S/N > 15, сильнее втрое) до 9 единиц.

    Пара «CHO — CHOS» с заменой C3 на SH4 пропускается: при z=2 (1.69 мДа,
    m/z около 400) и z=1 (3.37 мДа, около 640) она случайно ложится на m^1.5.
    """
    x, y, snr = (t[c].to_numpy() for c in ("x", "intensity", "snr"))
    out = []
    for row, (a, b, s) in enumerate(zip(part["x"], part["intensity"], part["snr"])):
        k = (a / 400) ** 1.5 * 1e-3
        lo, hi = np.searchsorted(x, [a - 9 * k, a + 9 * k])
        for j in lo + np.flatnonzero((y[lo:hi] > 3 * b) & (snr[lo:hi] > 15)):
            gap = a - x[j]
            if min(abs(gap - SH4_C3 / z) for z in (1, 2, 3)) > SULFUR_PPM * a * 1e-6:
                out.append((row, gap / k, snr[j], s))
    return np.array(out).reshape(-1, 4)


def excess(side, step, far, group, size):
    """1 - фон / наблюдение для каждой пары в ячейке (сторона, шаг, группа)."""
    base = np.bincount(group[far], minlength=size) / (2 * 4 / WING_STEP)
    p = np.zeros(len(group))
    for sign in (0, 1):
        for k in range(int(WING / WING_STEP)):
            cell = (side == sign) & (step == k)
            seen = np.bincount(group[cell], minlength=size)
            chance = 1 - (base + 0.5) / np.maximum(seen, 0.5)
            p[cell] = np.clip(chance, 0, 1)[group[cell]]
    return p


def wing_probability(t, part):
    """P(пик — искажение на крыле соседа) = 1 - фон / наблюдение.

    Ячейка: сторона, расстояние по 0.4 мДа, S/N соседа и S/N пика. Фон — те же
    пары на расстоянии 5–9 мДа. Искажение постоянно по частоте, его расстояние
    растёт как m^1.5, поэтому избыток нужен в каждой трети масс. Химические
    пары (C3/SH4 — 3.37 мДа) стоят на постоянном расстоянии и условие не проходят.
    """
    pairs = wing_pairs(t, part)
    p = np.zeros(len(part))
    if not len(pairs):
        return p
    row, d = pairs[:, 0].astype(int), pairs[:, 1]
    side, step = (d > 0).astype(int), np.floor(np.abs(d) / WING_STEP).astype(int)
    far = np.abs(d) >= 5
    group = 4 * np.digitize(pairs[:, 2], [40, 80, 160])
    group = group + np.digitize(pairs[:, 3], [1.6, 2.2, 3.0])
    chance = excess(side, step, far, group, 16)
    x = part["x"].to_numpy()[row]
    third = np.digitize(x, np.quantile(x, [1 / 3, 2 / 3]))
    local = excess(side, step, far, third, 3)
    for sign in (0, 1):
        for k in range(int(WING / WING_STEP)):
            cell = (side == sign) & (step == k)
            if len(set(third[cell])) < 3 or local[cell].min() < 0.4:
                chance[cell] = 0
    np.maximum.at(p, row, chance)
    return p


def triple_seed(x):
    """CHO с z = 3 по дробной массе и соседям с шагом 1/3."""
    index, mz = allowed(("", 3))
    c, h, o = np.unravel_index(index, SHAPE)
    ok = (h >= 0.5 * c) & (h <= 1.7 * c) & (o >= 0.2 * c) & (o <= 0.95 * c)
    index, mz = index[ok], mz[ok]
    part = x % 1
    window = ((part > 0.33) & (part < 0.42)) | ((part > 0.66) & (part < 0.76))
    links = np.zeros(len(x), int)
    for step in kmd.SERIES:
        for sign in (1, -1):
            q = x + sign * step / 3
            links += np.abs(x[post._nearest(x, q)] - q) / q * 1e6 < 0.8

    def fits(v):
        return np.abs(mz[post._nearest(mz, v)] - v) / v * 1e6 < 0.5

    pick = window & (links > 0)
    share = fits(x[pick]).mean() if pick.any() else 0
    wrong = np.mean([fits(x[pick] * (1 + s * 1e-6)).mean() for s in (-2, -1.5, 1.5, 2)])
    print(
        f"  CHO z=3: {pick.sum()} пиков, на сетке {share:.0%}, при сдвиге {wrong:.0%}"
    )
    if pick.sum() < 30 or share < 5 * wrong:
        return np.zeros(0, int), np.zeros(0, int)
    row = np.flatnonzero(pick & fits(x))
    i = index[post._nearest(mz, x[row])]
    _, u = np.unique(i, return_index=True)
    return row[u], i[u]


def known(t):
    """Назначенные составы: класс -> (индексы, ln интенсивности)."""
    out = {}
    logy = np.log(t["intensity"].to_numpy())
    for z, col in ((1, "brutto"), (2, "dianion_brutto"), (0, "kmd_formula")):
        for row in np.flatnonzero(t[col].notna()):
            n = {e: int(k or 1) for e, k in kmd.ATOM.findall(t[col].iat[row])}
            cls = "".join(e * n.get(e, 0) for e in ("Cl", "N", "P", "S"))
            cho = n["C"], n.get("H", 0), n.get("O", 0)
            key = cls, z or int(t["kmd_z"].iat[row])
            if key in CLASSES and cho[2] < SHAPE[2]:
                v = np.ravel_multi_index(cho, SHAPE), logy[row]
                out.setdefault(key, []).append(v)
    return {
        k: (np.array([a for a, _ in v]), np.array([b for _, b in v]))
        for k, v in out.items()
    }


def ladder(t, seed=0):
    """Таблица остатка со столбцами stage, q, cls, z, index, formula, variants."""
    allx, ally = t["x"].to_numpy(), t["intensity"].to_numpy()
    part = t[kmd.free_mask(t)].copy()
    n, assigned = len(part), known(t)
    x, snr = part["x"].to_numpy(), part["snr"].to_numpy()
    logy = np.log(part["intensity"].to_numpy())
    wing = wing_probability(t, part)
    lobe = wing >= 0.5
    print(f"  искажения на крыльях: {lobe.sum()}, ошибочно среди них ~", end="")
    print(f"{(1 - wing[lobe]).sum():.0f}")
    stage, q = np.full(n, -1), np.ones(n)
    number, index = np.full(n, -1), np.full(n, -1)

    def add(cls, i, y):
        a, b = assigned.get(cls, (np.zeros(0, int), np.zeros(0)))
        assigned[cls] = np.r_[a, i], np.r_[b, y]

    row, i = triple_seed(x)
    keep = ~np.isin(i, assigned.get(("", 3), ([],))[0])
    row, i = row[keep], i[keep]
    stage[row], q[row], index[row], number[row] = 0, 0.05, i, CLASSES.index(("", 3))
    lobe[row] = False
    add(("", 3), i, logy[row])
    rng = np.random.default_rng(seed)
    for level, limit, margin, rounds in STAGES:
        for _ in range(rounds):
            free = np.flatnonzero((stage < 0) & ~lobe)
            net = Network(assigned)
            args = snr[free], logy[free], net, assigned, allx, ally
            target = candidates(x[free], *args)
            decoy = [candidates(kmd.jitter(x[free], rng), *args) for _ in range(DECOYS)]
            a, b = score(target, np.concatenate(decoy))
            which, top, gap = best(target[:, ROW].astype(int), a, len(free))
            false, start = np.full((DECOYS, len(free)), -99.0), 0
            for k, d in enumerate(decoy):
                np.maximum.at(
                    false[k], d[:, ROW].astype(int), b[start : start + len(d)]
                )
                start += len(d)
            qv = q_values(top, false)
            order = np.argsort(-top)
            used, new = set(), {}
            for f in order:
                if which[f] < 0 or qv[f] > limit or gap[f] < margin:
                    continue
                c, i = target[which[f], [CLS, IDX]].astype(int)
                if (c, i) in used:
                    continue
                used.add((c, i))
                r = free[f]
                stage[r], q[r], number[r], index[r] = level, qv[f], c, i
                new.setdefault(CLASSES[c], []).append((i, logy[r]))
            if level < 3:
                for cls, v in new.items():
                    add(cls, *map(np.array, zip(*v)))
            print(f"  ступень {level}: +{len(used)}", flush=True)
            if len(used) < 0.004 * n:
                break
    part["stage"], part["q"], part["lobe"] = stage, q, lobe
    part["wing"] = wing
    part["cls"] = [CLASSES[k][0] if k >= 0 else "" for k in number]
    part["z"] = [CLASSES[k][1] if k >= 0 else 0 for k in number]
    part["index"] = index
    part["status"] = np.select(
        [lobe, stage < 0, stage <= 2],
        ["искажение", "без отнесения", "формула"],
        "неоднозначно",
    )
    part["formula"] = [
        kmd.formula(CLASSES[k], i) if k >= 0 else None for k, i in zip(number, index)
    ]
    assigned = {c: (set(np.asarray(v[0]).tolist()),) for c, v in assigned.items()}
    open_ = stage > 2
    found = options(np.where(open_, x, 1.0), assigned)
    part["n_options"] = [len(v) for v in found]
    part["variants"] = [
        "; ".join(
            f"{kmd.formula(c, i)} (z={c[1]})"
            for _, c, i in v
            if (c, i) != (CLASSES[k], own)
        )
        for v, k, own in zip(found, number, index)
    ]
    chance = [bool(v) for v in options(kmd.jitter(x[~lobe], rng), assigned)]
    part.attrs["chance"] = np.mean(chance)
    print(f"  кандидат у случайной массы: {np.mean(chance):.1%}")
    return part


def blind(t, share=0.2, top=6.0, runs=2):
    """Прячем известные слабые формулы и смотрим, вернутся ли они."""
    rng, count, wrong = np.random.default_rng(11), {}, Counter()
    named = t[["brutto", "dianion_brutto", "kmd_formula"]].notna().any(axis=1)
    pool = (named & t["iso_satellite_of"].isna() & (t["snr"] < top)).to_numpy()
    for run in range(runs):
        hide = pool & (rng.random(len(t)) < share)
        u, truth = t.copy(), {}
        for r in np.flatnonzero(hide):
            v = t.iloc[r]
            pair = v["kmd_formula"], int(v["kmd_z"])
            if not isinstance(pair[0], str):
                one = isinstance(v["brutto"], str)
                pair = (v["brutto"], 1) if one else (v["dianion_brutto"], 2)
            truth[t.index[r]] = (
                Counter({e: int(k or 1) for e, k in kmd.ATOM.findall(pair[0])}),
                pair[1],
            )
        u.loc[hide, ["brutto", "dianion_brutto", "kmd_formula"]] = None
        u.loc[hide, "kmd_z"] = 0
        u.loc[hide, "x"] *= 1 + rng.normal(0, 0.25, hide.sum()) * 1e-6
        got = ladder(u, seed=50 + run)
        cols = ["formula", "z", "stage", "lobe", "variants"]
        for r, f, z, s, lobe, more in got[cols].itertuples():
            if r in truth:
                n = count.setdefault("искажение" if lobe else int(s), [0, 0, 0])
                n[0] += 1
                atoms = {
                    e: int(k or 1) for e, k in kmd.ATOM.findall(f if s >= 0 else "")
                }
                ok = (Counter(atoms), z) == truth[r]
                n[1] += ok
                listed = [v.rsplit(" (z=", 1) for v in more.split("; ") if v]
                n[2] += ok or any(
                    int(c[:-1]) == truth[r][1]
                    and Counter({e: int(k or 1) for e, k in kmd.ATOM.findall(g)})
                    == truth[r][0]
                    for g, c in listed
                )
                if not ok:
                    wrong[int(s), truth[r][1], z] += 1
    print("  слепая {ступень: [всего, верно, есть в списке]}", count)
    print("  ошибки (ступень, z верный, z названный)", wrong.most_common(8))
    return count


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source")
    p.add_argument("out")
    p.add_argument("--blind", action="store_true")
    a = p.parse_args()
    t = pd.read_csv(a.source).sort_values("x").reset_index(drop=True)
    print(a.source, flush=True)
    part = ladder(t)
    part.to_csv(a.out, index=False)
    peaks = t["iso_satellite_of"].isna()
    print(part.groupby(["stage", "cls", "z"]).size().to_string())
    for limit in (0, 3, 3.5, 5):
        total = (peaks & (t["snr"] > limit)).sum()
        named = part.loc[part["snr"] > limit, "status"].value_counts().to_dict()
        print(f"  S/N>{limit}: всего {total}, в остатке {named}")
    if a.blind:
        blind(t)


if __name__ == "__main__":
    main()
