"""Совместный разбор серий дериватизации: ILP и точные вероятности длин.

Ядро не читает файлы прибора: на входе таблица пиков и профиль прибора
(:class:`~src.core.series_ilp.instrument.InstrumentProfile`).

* ``peaks`` — таблица пиков и калибровка по соединениям исходного спектра;
* ``instrument`` — профиль прибора и его оценка по данным;
* ``model`` — кандидаты ступеней и альтернативные объяснения пиков;
* ``ilp`` — целочисленный оптимум по компонентам связности (HiGHS);
* ``posterior`` — точные вероятности длин и Loopy BP;
* ``decoder`` — единая точка входа :func:`decode_series`.
"""

from .decoder import DecodeResult, decode_series
from .instrument import InstrumentProfile, estimate_profile
from .model import SeriesParams
from .peaks import PeakList

__all__ = [
    "DecodeResult",
    "InstrumentProfile",
    "PeakList",
    "SeriesParams",
    "decode_series",
    "estimate_profile",
]
