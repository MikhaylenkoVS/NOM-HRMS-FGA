"""Формулы неназначенных пиков по гомологическим рядам (KMD).

Запуск: python -m tools.research.kmd_iterate src.csv [out.csv]

Исследовательская надстройка над assign_posterior, в конвейер не встроена.
1. Итерации: у пика есть соседи по CH2, O, H2, CO2, CO с формулой того же
   класса; порог опоры подбирается по случайно сдвинутым массам (FDR 5%).
2. Целые ряды: класс даёт среднее отклонение ряда; у дианионов класс и заряд
   проверяет пик 13C на +0.5017 Да.
3. z = 3: ряды с шагом 1/3. 4. Вторая калибровочная ветвь ниже m/z 205.
Уровни: "надёжно" — есть независимое свидетельство, "вероятно" — только масса
и ряд.
"""

import re
import sys
from collections import Counter
from functools import lru_cache

import numpy as np

import src.core.spectrum._posterior as post
from src.core.pipeline._calibration import _shifted, _source_calibration
from src.core.spectrum import FormulaSearchConfig, denoise, load_spectrum

SHAPE = NC, NH, NO = 100, 190, 80
STEPS = ((1, 2, 0), (0, 0, 1), (0, 2, 0), (1, 0, 2), (1, 0, 1))
SERIES = (14.01565006, 15.99491462, 2.01565006, 43.98982924)
H, O, ELECTRON = 1.00782503207, 15.99491461956, 5.4857990946e-4
CH_TO_N = 0.9952493
# элемент: масса, вклад в чётность H
HETERO = {
    "N": (14.0030740048, 1),
    "S": (31.972071, 0),
    "Cl": (34.96885268, 1),
    "P": (30.97376163, 1),
    "D": (2.0141017778, 1),
}
# (нужно соседей, допуск ppm), от мягкого условия к строгому
LIMITS = ((1, 0.4), (2, 0.4), (1, 0.25), (2, 0.25), (3, 0.4), (2, 0.15), (3, 0.15))
CLASSES = [
    ("", 1), ("N", 1), ("S", 1), ("", 2), ("N", 2), ("S", 2), ("NN", 1),
    ("NS", 1), ("NN", 2), ("NS", 2), ("SS", 1), ("NNN", 1), ("Cl", 1),
    ("P", 1), ("D", 1), ("DD", 1), ("DDD", 1), ("D", 2), ("DD", 2), ("", 3),
    ("N", 3), ("S", 3),
]  # fmt: skip
WHOLE = [
    ("", 1), ("N", 1), ("S", 1), ("NN", 1), ("NS", 1), ("SS", 1), ("NNN", 1),
    ("Cl", 1), ("", 2), ("N", 2), ("S", 2), ("NN", 2), ("NS", 2),
]  # fmt: skip
ATOM = re.compile(r"([A-Z][a-z]?)(\d*)")


class Grid:
    """Все составы одного класса и заряда, упорядоченные по m/z."""

    def __init__(self, hetero, z):
        c, h, o = np.meshgrid(*map(np.arange, SHAPE), indexing="ij")
        atoms = [HETERO[e] for e in ATOM.sub(r"\1 ", hetero).split()]
        full = h + sum(v for _, v in atoms)
        mass = c * 12.0 + h * H + o * O + sum(m for m, _ in atoms)
        mz = mass / z - (H - ELECTRON)
        ok = (c >= 4) & (o >= 1) & (o <= 1.05 * c) & (h >= 0.3 * c) & (h >= z)
        ok &= (full % 2 == 0) & (full <= 2.1 * c + 2) & (mz < 1000)
        if z > 1:
            ok &= (c >= 8) & (o >= 3)
        index = np.flatnonzero(ok)
        order = np.argsort(mz.ravel()[index])
        self.index = index[order]
        self.mz = mz.ravel()[self.index]

    def near(self, x, tol):
        j = post._nearest(self.mz, x)
        ppm = (self.mz[j] - x) / x * 1e6
        return np.where(np.abs(ppm) < tol, self.index[j], -1), ppm


grid = lru_cache(maxsize=None)(Grid)


def value_at(values, index):
    """Значения по индексам; индекс -1 (нет узла) даёт 0."""
    return np.where(index >= 0, values[index], 0)


def formula(cls, index):
    c, h, o = np.unravel_index(index, SHAPE)
    extra = Counter(ATOM.sub(r"\1 ", cls[0]).split())
    tail = "".join(e + (str(n) if n > 1 else "") for e, n in sorted(extra.items()))
    return f"C{c}H{h}O{o}{tail}"


def support(occupied):
    """Сколько из десяти соседей по рядам занято (для всей сетки сразу)."""
    total = np.zeros(SHAPE, dtype=np.int8)
    for unit in STEPS:
        for sign in (1, -1):
            dst, src = [], []
            for size, d in zip(SHAPE, unit):
                d *= sign
                dst.append(slice(max(0, -d), size - max(0, d)))
                src.append(slice(max(0, d), size - max(0, -d)))
            total[tuple(dst)] += occupied[tuple(src)]
    return total


def occupied_grid(index):
    out = np.zeros(SHAPE, dtype=bool)
    out.ravel()[np.asarray(index, dtype=int)] = True
    return out


def jitter(x, rng, part=None):
    shift = rng.uniform(1.5e-3, 12e-3, len(x)) * rng.choice([-1, 1], len(x))
    return x + (shift if part is None else shift * part)


def components(x, z, ppm=0.3):
    """Номер связного ряда для каждого пика упорядоченного списка."""
    parent = np.arange(len(x))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for step in SERIES:
        q = x + step / z
        j = post._nearest(x, q)
        for i in np.flatnonzero(np.abs(x[j] - q) / q * 1e6 < ppm):
            parent[root(i)] = root(j[i])
    return np.array([root(i) for i in range(len(x))], dtype=int)


def load(path):
    src = load_spectrum(path, mass_min=0, mass_max=1000)
    _, peaks, info = _source_calibration(src, "[M-H]-")
    src = denoise(_shifted(src, peaks) if info.applied else src)
    cfg = FormulaSearchConfig()
    t = post.assign_posterior(src, cfg, 0, 1000)[0].table
    t = t.sort_values("mass").reset_index(drop=True)
    lattice = post.build_lattice(
        1001.0, tuple((e, *cfg.ranges[e]) for e in "CHONS"), cfg.max_hc, cfg.max_oc
    )
    mz, y = t["mass"].to_numpy(), t["intensity"].to_numpy()
    t["snr"] = y / t["noise"].to_numpy()
    off = post.local_offset(mz, y, t["snr"].to_numpy(), lattice)
    off = off + post.weak_offset(mz * (1 + off * 1e-6), t["snr"].to_numpy(), lattice)
    t["x"] = mz * (1 + off * 1e-6)
    t["kmd_formula"], t["kmd_z"], t["kmd_class"] = None, 0, ""
    t["kmd_index"], t["level"], t["how"] = -1, "", ""
    return t


def free_mask(t):
    known = t["brutto"].notna() | t["dianion_brutto"].notna()
    known |= t["iso_satellite_of"].notna() | t["formula_family"].notna()
    return (~known & t["kmd_formula"].isna()).to_numpy()


def anchors(t):
    out = {}
    for z, col in ((1, "brutto"), (2, "dianion_brutto")):
        for f in t[col].dropna():
            n = {e: int(k or 1) for e, k in ATOM.findall(f)}
            cls = "N" * n.get("N", 0) + "S" * n.get("S", 0), z
            cho = n["C"], n.get("H", 0), n.get("O", 0)
            if cho[2] < NO:
                out.setdefault(cls, []).append(np.ravel_multi_index(cho, SHAPE))
    for cls, z, i in t.loc[
        t["kmd_index"] >= 0, ["kmd_class", "kmd_z", "kmd_index"]
    ].to_numpy():
        out.setdefault((cls, z), []).append(i)
    return out


def store(t, rows, cls, index, level, how):
    for row, i in zip(rows, index):
        t.loc[row, ["kmd_formula", "kmd_z", "kmd_class"]] = [
            formula(cls, i),
            cls[1],
            cls[0],
        ]
        t.loc[row, ["kmd_index", "level", "how"]] = [i, level, how]


def isotope_veto(t, rows, cls, index):
    """13C открыт, должен быть виден, но его нет или он вдвое сильнее нужного."""
    mz, y, z = t["mass"].to_numpy(), t["intensity"].to_numpy(), cls[1]
    ratio = post._isotope_ratio(mz, y, post.C13_STEP / z)[rows]
    masked = post._isotope_masked(mz, y, z)[rows].astype(bool)
    want = post.C13_RATIO * np.where(
        index >= 0, np.unravel_index(np.maximum(index, 0), SHAPE)[0], 0
    )
    seen = want * t["snr"].to_numpy()[rows] > 5
    return seen & ~masked & ((ratio < 0.35 * want) | (ratio > 2.2 * want))


def grow(t, rows, x, rng, veto=True, fdr=0.05):
    """Один прогон итераций. Возвращает номер класса и индекс состава."""
    n, snr = len(x), t["snr"].to_numpy()[rows]
    y, every, level = (
        t["intensity"].to_numpy(),
        t["x"].to_numpy(),
        np.digitize(snr, [3, 5]),
    )
    base = {k: occupied_grid(v) for k, v in anchors(t).items()}
    got, index = np.full(n, -1), np.zeros(n, dtype=int)
    near = [grid(*k).near(x, 0.4) for k in CLASSES]
    traps = [jitter(x, rng) for _ in range(6)]
    trap = [[grid(*k).near(v, 0.4) for v in traps] for k in CLASSES]
    block = []
    for k, (j, _) in zip(CLASSES, near):
        bad = isotope_veto(t, rows, k, j) if veto else np.zeros(n, dtype=bool)
        if "N" in k[0]:  # тот же состав с CH вместо N должен быть сильнее
            q = x - CH_TO_N / k[1]
            i = post._nearest(every, q)
            bad |= (np.abs(every[i] - q) / q * 1e6 >= 0.5) | (y[i] <= y[rows])
        block.append(bad)
    for _ in range(15):
        free = got < 0
        ok = np.zeros((len(CLASSES), n), dtype=bool)
        score = np.zeros((len(CLASSES), n), dtype=int)
        for ci, k in enumerate(CLASSES):
            j, ppm = near[ci]
            occ = base.get(k, np.zeros(SHAPE, dtype=bool)).copy()
            occ.ravel()[index[got == ci]] = True
            firm = support(occ).ravel()
            occ.ravel()[j[free & (j >= 0) & (snr > 3)]] = True
            soft = support(occ).ravel()
            firm_at = value_at(firm, j)
            score[ci] = value_at(soft, j)
            for q in range(3):
                pool = free & (level == q)
                for need, tol in LIMITS:
                    base_ok = pool & (firm_at >= need) & (np.abs(ppm) < tol)
                    hit = None
                    for total in range(3, 11):
                        take = base_ok & (score[ci] >= total)
                        if take.sum() < 8:
                            break
                        false = np.mean(
                            [
                                np.sum(
                                    pool
                                    & (np.abs(e) < tol)
                                    & (value_at(soft, v) >= total)
                                    & (value_at(firm, v) >= need)
                                )
                                for v, e in trap[ci]
                            ]
                        )
                        if (false + 0.5) / take.sum() <= fdr:
                            hit = take
                            break
                    if hit is not None:
                        ok[ci] |= hit
                        break
            ok[ci] &= ~block[ci]
        best = ok.argmax(axis=0)
        rival = score.copy()
        rival[best, np.arange(n)] = -9
        good = (ok.sum(axis=0) == 1) & free
        good &= rival.max(axis=0) <= score[best, np.arange(n)] - 2
        new = 0
        for ci in np.unique(best[good]):
            j = near[ci][0]
            taken = set(index[got == ci])
            occ = base.get(CLASSES[ci], np.zeros(SHAPE, dtype=bool)).ravel()
            for i in sorted(
                np.flatnonzero(good & (best == ci)), key=lambda i: -y[rows[i]]
            ):
                if j[i] not in taken and not occ[j[i]]:
                    taken.add(j[i])
                    got[i], index[i] = ci, j[i]
                    new += 1
        if not new:
            break
    return got, index


def iterate(t, runs, need, first):
    """Повторы с разными ловушками: берём то, что повторилось need раз."""
    rows = np.flatnonzero(free_mask(t))
    x = t["x"].to_numpy()[rows]
    out = [grow(t, rows, x, np.random.default_rng(q)) for q in range(runs)]
    key = np.array([np.where(g >= 0, g * 10**8 + i, -1) for g, i in out])
    best = np.array([Counter(col).most_common(1)[0][0] for col in key.T])
    keep = ((key == best).sum(axis=0) >= need) & (best >= 0)
    rng, rate = np.random.default_rng(7), []
    for _ in range(4):
        part = rng.random(len(x)) < 0.2
        got = grow(t, rows, jitter(x, rng, part), rng, veto=False)[0] >= 0
        rate.append((got[part].mean(), got[~part].mean()))
    for ci in np.unique(best[keep] // 10**8):
        w = keep & (best // 10**8 == ci)
        cls = CLASSES[ci]
        sure = cls == ("", 2) or (first and cls in (("N", 1), ("S", 1), ("N", 2)))
        store(
            t,
            rows[w],
            cls,
            best[w] % 10**8,
            "надёжно" if sure else "вероятно",
            "итерации KMD",
        )
    a, b = np.mean(rate, axis=0)
    print(f"  итерации: принято {keep.sum()}, случайных {100 * a / max(b, 1e-9):.1f}%")
    return int(keep.sum())


def limits(t):
    """Границы H/C и O/C (2-98%) по назначенным формулам класса."""
    known, out = anchors(t), {}
    for k in WHOLE:
        v = known.get(k, [])
        v = v if len(v) >= 60 else known.get(("", k[1]), [])
        if len(v):
            c, h, o = np.unravel_index(np.array(v), SHAPE)
            out[k] = np.quantile(h / c, [0.02, 0.98]), np.quantile(o / c, [0.02, 0.98])
    return out


def series_class(x, z, box):
    """Класс целого ряда: единственный с почти нулевым средним отклонением."""
    found = []
    for k in WHOLE:
        if k[1] != z or k not in box:
            continue
        j, ppm = grid(*k).near(x, 0.6)
        hit = j >= 0
        if hit.mean() < 0.85:
            continue
        c, h, o = np.unravel_index(j[hit], SHAPE)
        hc, oc = box[k]
        if hc[0] <= np.median(h / c) <= hc[1] and oc[0] <= np.median(o / c) <= oc[1]:
            med = np.median(ppm[hit])
            found.append((abs(med) + 0.04 * sum(map(str.isupper, k[0])), med, k, j))
    found.sort(key=lambda r: r[0])
    if not found or abs(found[0][1]) > 0.18:
        return None
    if len(found) > 1 and found[1][0] - found[0][0] < 0.12:
        return None
    return found[0]


def isotope_share(t, rows, z, index):
    """Доля пиков ряда с 13C нужной силы и то же на сдвинутом шаге."""
    mz, y = t["mass"].to_numpy(), t["intensity"].to_numpy()
    want = post.C13_RATIO * np.unravel_index(np.maximum(index, 0), SHAPE)[0]
    use = (want * t["snr"].to_numpy()[rows] > 3) & (index >= 0)

    def share(step):
        q = mz[rows] + step
        a, b = (
            np.searchsorted(mz, q * (1 - 1.5e-6)),
            np.searchsorted(mz, q * (1 + 1.5e-6)),
        )
        r = np.array([y[i:j].max() if j > i else 0.0 for i, j in zip(a, b)]) / y[rows]
        return ((r > 0.5 * want) & (r < 2 * want))[use].mean() if use.any() else 0.0

    step = post.C13_STEP / z
    return (
        use.sum(),
        share(step),
        np.mean([share(step + d) for d in (-7e-3, -5e-3, 5e-3, 7e-3)]),
    )


def whole_series(t, box):
    free = free_mask(t) & (t["snr"] > 4).to_numpy()
    rng, total, null, size = np.random.default_rng(5), 0, 0.0, 0
    x = t["x"].to_numpy()
    for spacing, z in ((2, 2), (1, 1), (1, 2)):
        rows = np.flatnonzero(free)
        group = components(x[rows], spacing)
        for g, n in Counter(group).most_common():
            if n < 8:
                break
            part = rows[group == g]
            shifts = rng.uniform(1.5e-3, 12e-3, 20) * rng.choice([-1, 1], 20)
            null += n * np.mean(
                [series_class(x[part] + d, z, box) is not None for d in shifts]
            )
            size += n
            best = series_class(x[part], z, box)
            if best is None:
                continue
            _, _, cls, j = best
            tested, share, control = isotope_share(t, part, z, j)
            proven = tested >= 5 and share >= 0.5 and control <= 0.25 * share
            if spacing != z and not proven:
                continue
            taken = set(anchors(t).get(cls, []))
            ok = np.array(
                [i >= 0 and i not in taken and not taken.add(i) for i in j], dtype=bool
            )
            level = "надёжно" if proven and cls[0] == "" else "вероятно"
            note = (
                f"13C {share:.0%} против {control:.0%}"
                if tested >= 5
                else "13C не проверить"
            )
            store(t, part[ok], cls, j[ok], level, f"целый ряд, {note}")
            free[part[ok]] = False
            total += ok.sum()
    print(
        f"  целые ряды: принято {total}, случайно опознаётся {null / max(size, 1):.0%} пиков"
    )
    return int(total)


def triple(t):
    """CHO с z = 3: ряды не короче пяти с шагом 1/3, |ppm| < 0.5."""
    rows = np.flatnonzero(free_mask(t) & (t["snr"] > 3).to_numpy())
    x = t["x"].to_numpy()[rows]
    size = Counter(group := components(x, 3))
    j, _ = grid("", 3).near(x, 0.5)
    linked = support(occupied_grid(j[j >= 0])).ravel()[np.maximum(j, 0)] >= 2
    ok = np.array([size[g] >= 5 for g in group], dtype=bool) & (j >= 0) & linked
    store(t, rows[ok], ("", 3), j[ok], "надёжно", "ряд z=3")
    print(f"  z=3: {ok.sum()}")


def second_branch(t, top=205.0):
    """Повтор тех же CHO-ионов со сдвигом масс на несколько ppm (край диапазона)."""
    rows = np.flatnonzero(free_mask(t) & (t["x"] < top).to_numpy())
    x, snr = t["x"].to_numpy()[rows], t["snr"].to_numpy()[rows]

    def pick(shift):
        out = {}
        for z in (1, 2):
            j, _ = grid("", z).near(x * (1 - shift * 1e-6), 0.4)
            s = support(occupied_grid(j[(j >= 0) & (snr > 3)])).ravel()
            c, h, o = np.unravel_index(np.maximum(j, 0), SHAPE)
            fit = (
                (j >= 0)
                & (s[np.maximum(j, 0)] >= 3)
                & (o <= 0.9 * c)
                & (h <= 1.8 * c + 2)
            )
            for i in np.flatnonzero(fit):
                out.setdefault(i, (z, j[i]))
        return out

    scan = {s: len(pick(s)) for s in np.arange(-6, 6.05, 0.1) if abs(s) > 1.5}
    shift = max(scan, key=scan.get)
    rest = [n for s, n in scan.items() if abs(s - shift) > 1.5]
    if scan[shift] < 20 or max(rest) > 0.05 * scan[shift]:
        return
    for i, (z, j) in pick(shift).items():
        store(
            t,
            [rows[i]],
            ("", z),
            [j],
            "надёжно",
            f"вторая ветвь калибровки, {shift:+.1f} ppm",
        )
    print(
        f"  вторая ветвь {shift:+.1f} ppm: {scan[shift]}, при других сдвигах не больше {max(rest)}"
    )


def main(path, out=None):
    t = load(path)
    print(path)
    box = limits(t)
    iterate(t, runs=5, need=4, first=True)
    triple(t)
    for _ in range(4):
        if whole_series(t, box) + iterate(t, runs=3, need=3, first=False) < 10:
            break
    second_branch(t)
    peaks, left = t["iso_satellite_of"].isna(), free_mask(t)
    print(t[t["kmd_z"] > 0].groupby(["level", "kmd_class", "kmd_z"]).size().to_string())
    for name, w in (
        ("все", t["snr"] > 0),
        ("S/N>5", t["snr"] > 5),
        ("S/N<=3", t["snr"] <= 3),
    ):
        a, b = (left & w).sum(), (peaks & w).sum()
        print(f"  без формулы, {name}: {a} из {b} ({a / b:.1%})")
    if out:
        t.drop(columns="kmd_index").to_csv(out, index=False)
    return t


if __name__ == "__main__":
    main(*sys.argv[1:3])
