"""Проверка формы распределения интенсивностей по ступеням серии.

Если группы реагируют независимо, пусть и с разной конверсией, то для любых
трёх соседних ступеней ``I(k-1) * I(k+1) / I(k)**2 < k / (k + 1)`` при любом
числе групп. Множитель ионизации, меняющийся от ступени к ступени в одно и то
же число раз, сокращается. Рост интенсивности сам по себе нарушением не
является: при высокой конверсии он нормален.

Нарушение — повод проверить серию (примесь 13C, H/D, чужой пик), а не удалять
её.
"""

from __future__ import annotations

import math

#: Воспроизводимость интенсивности сильных пиков между половинами сканов.
REPEATABILITY = 0.02
#: Превышение предела в стандартных отклонениях, после которого ставится флаг.
Z_FLAG = 3.0

NOT_TESTED = "не проверена"
OK = "согласуется"
VIOLATED = "нарушена"


def shape_check(steps: dict, z_flag: float = Z_FLAG) -> dict:
    """Проверить серию.

    Parameters
    ----------
    steps : dict
        ``{k: (интенсивность, относительная погрешность)}``; ``k = 0`` —
        непрореагировавшее соединение в спектре производного. Ступени с
        неизвестной погрешностью не проверяются.

    Returns
    -------
    dict
        ``status``, ``step`` (центральная ступень худшей тройки), ``excess``
        (отношение к пределу) и ``z``.
    """
    good = {
        int(k): (float(y), float(rel))
        for k, (y, rel) in steps.items()
        if y > 0 and math.isfinite(rel)
    }
    worst = None
    for k in sorted(good):
        if k < 1 or k - 1 not in good or k + 1 not in good:
            continue
        (y0, r0), (y1, r1), (y2, r2) = good[k - 1], good[k], good[k + 1]
        excess = y0 * y2 / y1**2 * (k + 1) / k
        error = math.sqrt(r0**2 + r2**2 + 4 * r1**2 + 6 * REPEATABILITY**2)
        z = math.log(excess) / error
        if worst is None or z > worst["z"]:
            worst = dict(step=k, excess=excess, z=z)
    if worst is None:
        return dict(status=NOT_TESTED, step=None, excess=math.nan, z=math.nan)
    return dict(status=VIOLATED if worst["z"] > z_flag else OK, **worst)
