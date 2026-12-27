"""ThermoRAW → averaged CSV bridge via RawFileReader (.NET), MPL-2.0.

Replaces the GPL-3.0 COM bridge with a clean-room
implementation using Thermo Fisher's RawFileReader .NET library and
``pythonnet``.

Requirements (Windows only):
    * ``pythonnet>=3.0``
    * RawFileReader v5 DLLs in ``thermo/`` (4 files).
    * .NET Framework 4.7.1 or later.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import asdict
from typing import Callable

import numpy as np
import pandas as pd

from src.core.io.scan_check import check_scans

logger = logging.getLogger(__name__)

# ── Lazy state ───────────────────────────────────────────────────────────────

_RAW_AVAILABLE: bool | None = None  # None = not probed yet
_RAW_ERROR: str | None = None


# ── DLL resolution ────────────────────────────────────────────────────────────


def _thermo_dll_dir() -> str:
    """Path to the directory containing the RawFileReader .NET DLLs."""
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, "thermo")
    return os.path.join(os.path.dirname(__file__), "..", "..", "..", "thermo")


_REQUIRED_DLLS = [
    "ThermoFisher.CommonCore.Data.dll",
    "ThermoFisher.CommonCore.RawFileReader.dll",
    "ThermoFisher.CommonCore.BackgroundSubtraction.dll",
    "ThermoFisher.CommonCore.MassPrecisionEstimator.dll",
]


def _check_dlls() -> tuple[bool, str | None]:
    """Verify all required DLLs are present."""
    dll_dir = _thermo_dll_dir()
    missing = []
    for name in _REQUIRED_DLLS:
        if not os.path.isfile(os.path.join(dll_dir, name)):
            missing.append(name)
    if missing:
        return False, f"Missing RawFileReader DLLs in {dll_dir}: {', '.join(missing)}"
    return True, None


# ── Public API ────────────────────────────────────────────────────────────────


def is_available() -> bool:
    """Check whether ThermoRAW processing is available on this machine."""
    global _RAW_AVAILABLE, _RAW_ERROR
    if _RAW_AVAILABLE is not None:
        return _RAW_AVAILABLE

    # 1. DLL presence
    ok, err = _check_dlls()
    if not ok:
        _RAW_ERROR = err
        _RAW_AVAILABLE = False
        return False

    # 2. pythonnet + CLR probe
    try:
        import clr  # noqa: F401
        import System  # noqa: F401
    except Exception as exc:
        _RAW_ERROR = f"pythonnet / CLR not available: {exc}"
        _RAW_AVAILABLE = False
        return False

    _RAW_AVAILABLE = True
    _RAW_ERROR = None
    return True


def availability_error() -> str | None:
    """Return a human-readable error if RAW support is unavailable, else None."""
    if _RAW_AVAILABLE is None:
        is_available()  # probe
    return _RAW_ERROR


# ── Peak table ───────────────────────────────────────────────────────────────

#: Метаданные центроида Thermo: имя колонки → имя массива в ``CentroidScan``.
_CENTROID_FIELDS = {
    "resolution": "Resolutions",
    "noise": "Noises",
    "baseline": "Baselines",
    "charge": "Charges",
}

#: Полный набор колонок усреднённого спектра. ``fwhm`` = mass / resolution (Да);
#: ``snr`` = intensity / noise.
PEAK_COLUMNS = ("mass", "intensity", *_CENTROID_FIELDS, "fwhm", "snr")


def _to_array(values) -> np.ndarray:
    """.NET-массив (или ``None``) → ``ndarray`` of float."""
    return np.array([] if values is None else list(values), dtype=float)


def empty_peak_table() -> pd.DataFrame:
    """Пустая таблица с тем же набором колонок, что и у непустого спектра."""
    return pd.DataFrame({c: pd.Series(dtype=float) for c in PEAK_COLUMNS})


def averaged_scan_to_df(avg_scan) -> pd.DataFrame:
    """Перевести усреднённый скан Thermo в таблицу :data:`PEAK_COLUMNS`.

    Неположительные ``resolution`` и ``noise`` означают «нет данных» и
    заменяются на ``NaN``. Отсутствующий необязательный массив даёт колонку
    ``NaN``; массив другой длины — ошибка, потому что тогда нельзя доказать,
    какому пику принадлежит значение.
    """
    if avg_scan.HasCentroidStream:
        stream = avg_scan.CentroidScan
        mass = _to_array(stream.Masses)
        data = {"mass": mass, "intensity": _to_array(stream.Intensities)}
        for column, field in _CENTROID_FIELDS.items():
            values = _to_array(getattr(stream, field, None))
            data[column] = values if values.size else np.full(mass.size, np.nan)
    else:
        mass = _to_array(avg_scan.SegmentedScan.Positions)
        data = {
            "mass": mass,
            "intensity": _to_array(avg_scan.SegmentedScan.Intensities),
        }
        for column in _CENTROID_FIELDS:
            data[column] = np.full(mass.size, np.nan)

    for column, values in data.items():
        if values.size != mass.size:
            raise ValueError(
                f"Thermo: длина массива '{column}' ({values.size}) не равна "
                f"числу пиков ({mass.size})"
            )

    table = pd.DataFrame(data)
    for column in ("resolution", "noise"):
        table[column] = table[column].where(table[column] > 0)
    table["fwhm"] = table["mass"] / table["resolution"]
    table["snr"] = table["intensity"] / table["noise"]
    return table[list(PEAK_COLUMNS)]


# ── Core: average RAW → CSV ───────────────────────────────────────────────────


def average_raw_to_json(
    raw_path: str,
    rt_min: float,
    rt_max: float,
    output: str | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> str:
    """Average a ThermoRAW file over [rt_min, rt_max] and write a JSON table.

    Parameters
    ----------
    raw_path : str
        Path to the ``.raw`` file.
    rt_min, rt_max : float
        Retention-time window (minutes).
    output : str or None
        Target path; auto-generated from *raw_path* when ``None``.
    progress_callback : callable or None
        Called with status messages during processing.

    Returns
    -------
    str
        Absolute path to the written JSON file.
    """
    if rt_min >= rt_max:
        raise ValueError(f"rt_min ({rt_min}) must be < rt_max ({rt_max})")

    if not os.path.isfile(raw_path):
        raise FileNotFoundError(f"RAW file not found: {raw_path}")

    if not is_available():
        raise RuntimeError(f"RawFileReader not available: {_RAW_ERROR}")

    _log(progress_callback, f"Opening {raw_path} …")

    df = average_raw_to_df(raw_path, rt_min, rt_max, progress_callback)

    if output is None:
        base = os.path.splitext(os.path.basename(raw_path))[0]
        output = os.path.join(os.path.dirname(raw_path) or ".", f"{base}_averaged.json")

    output = os.path.abspath(output)
    df.to_json(output, orient="records")
    _log(progress_callback, f"Written {len(df)} peaks → {output}")
    return output


def average_raw_to_df(
    raw_path: str,
    rt_min: float,
    rt_max: float,
    progress_callback: Callable[[str], None] | None = None,
    check: bool = True,
) -> pd.DataFrame:
    """Average a ThermoRAW file over [rt_min, rt_max] → DataFrame.

    Columns: :data:`PEAK_COLUMNS`. For profile-only data the instrument
    columns are ``NaN`` (Thermo stores them only in the centroid stream).

    With ``check`` every scan is verified by
    :func:`src.core.io.scan_check.check_scans` first; the verdicts are kept in
    ``DataFrame.attrs["scan_check"]``.
    """
    if not is_available():
        raise RuntimeError(f"RawFileReader not available: {_RAW_ERROR}")

    import clr

    dll_dir = _thermo_dll_dir()
    sys.path.insert(0, dll_dir)

    clr.AddReference("ThermoFisher.CommonCore.Data")
    clr.AddReference("ThermoFisher.CommonCore.RawFileReader")
    clr.AddReference("ThermoFisher.CommonCore.BackgroundSubtraction")
    clr.AddReference("ThermoFisher.CommonCore.MassPrecisionEstimator")

    from ThermoFisher.CommonCore.Data.Business import Device
    from ThermoFisher.CommonCore.RawFileReader import RawFileReaderAdapter

    _log(progress_callback, "Connecting to RawFileReader …")

    raw_file = RawFileReaderAdapter.FileFactory(raw_path)
    try:
        if not raw_file.IsOpen or raw_file.IsError:
            raise RuntimeError(f"Cannot open RAW file: {raw_file.FileError}")

        raw_file.SelectInstrument(Device.MS, 1)

        first_scan = raw_file.RunHeaderEx.FirstSpectrum
        last_scan = raw_file.RunHeaderEx.LastSpectrum
        _log(
            progress_callback,
            f"Scans: {first_scan}–{last_scan}, RT window: {rt_min:.2f}–{rt_max:.2f} min",
        )

        # Find scan range for the RT window
        start_scan = _scan_at_rt(raw_file, rt_min, first_scan, last_scan, "first")
        end_scan = _scan_at_rt(raw_file, rt_max, first_scan, last_scan, "last")
        _log(progress_callback, f"RT → scans {start_scan}–{end_scan}")

        if start_scan > end_scan:
            raise ValueError(
                f"No scans in RT window [{rt_min:.2f}, {rt_max:.2f}]. "
                f"File RT range: [{raw_file.RunHeaderEx.StartTime:.4f}, {raw_file.RunHeaderEx.EndTime:.4f}]"
            )

        _log(progress_callback, f"Averaging {end_scan - start_scan + 1} scans …")
        table = _average_scan_range(
            raw_file, start_scan, end_scan, progress_callback, check
        )
        _log(progress_callback, f"Averaged spectrum: {len(table)} peaks")
    finally:
        raw_file.Dispose()

    return table


def average_raw_segments(
    raw_path: str,
    segments: list[tuple[float, float]],
    progress_callback: Callable[[str], None] | None = None,
    check: bool = True,
) -> list[pd.DataFrame]:
    """Average a ThermoRAW file inside each RT segment.

    Opens the file once, then averages every ``(start, end)`` segment with
    the same method as :func:`average_raw_to_df`.

    Returns one DataFrame (columns :data:`PEAK_COLUMNS`) per segment;
    segments without scans produce an empty DataFrame.
    """
    if not is_available():
        raise RuntimeError(f"RawFileReader not available: {_RAW_ERROR}")

    if not segments:
        raise ValueError("segments must not be empty")

    import clr

    dll_dir = _thermo_dll_dir()
    sys.path.insert(0, dll_dir)

    clr.AddReference("ThermoFisher.CommonCore.Data")
    clr.AddReference("ThermoFisher.CommonCore.RawFileReader")
    clr.AddReference("ThermoFisher.CommonCore.BackgroundSubtraction")
    clr.AddReference("ThermoFisher.CommonCore.MassPrecisionEstimator")

    from ThermoFisher.CommonCore.Data.Business import Device
    from ThermoFisher.CommonCore.RawFileReader import RawFileReaderAdapter

    raw_file = RawFileReaderAdapter.FileFactory(raw_path)
    try:
        if not raw_file.IsOpen or raw_file.IsError:
            raise RuntimeError(f"Cannot open RAW file: {raw_file.FileError}")

        raw_file.SelectInstrument(Device.MS, 1)
        first_scan = raw_file.RunHeaderEx.FirstSpectrum
        last_scan = raw_file.RunHeaderEx.LastSpectrum

        results: list[pd.DataFrame] = []
        for idx, (rt0, rt1) in enumerate(segments, 1):
            _log(
                progress_callback,
                f"Segment {idx}/{len(segments)}: RT {rt0:.2f}–{rt1:.2f} min",
            )
            start_scan = _scan_at_rt(raw_file, rt0, first_scan, last_scan, "first")
            end_scan = _scan_at_rt(raw_file, rt1, first_scan, last_scan, "last")
            if start_scan > end_scan:
                results.append(empty_peak_table())
                continue
            results.append(
                _average_scan_range(
                    raw_file, start_scan, end_scan, progress_callback, check
                )
            )
        return results
    finally:
        raw_file.Dispose()


def _average_scan_range(
    raw_file, start_scan: int, end_scan: int, progress_callback=None, check: bool = True
) -> pd.DataFrame:
    """Average scans ``[start_scan, end_scan]`` with Thermo's 5 ppm method.

    If the check finds nothing, this is exactly ``AverageScansInScanRange``.
    """
    from ThermoFisher.CommonCore.Data import ToleranceUnits, Extensions
    from ThermoFisher.CommonCore.Data.Interfaces import IScanFilter

    options = Extensions.DefaultMassOptions(raw_file)
    options.ToleranceUnits = ToleranceUnits.ppm
    options.Tolerance = 5.0

    scan_filter = IScanFilter(raw_file.GetFilterForScanNumber(start_scan))
    verdicts = (
        _check_scan_range(raw_file, start_scan, end_scan, scan_filter) if check else []
    )
    kept = {v.scan: v.factor for v in verdicts if v.action != "drop"}
    changed = [v for v in verdicts if v.action != "keep"]
    for verdict in changed:
        logger.warning("%s", verdict)
        _log(progress_callback, str(verdict))

    if changed and kept:
        avg_scan = _average_aligned(raw_file, kept, options)
    else:
        avg_scan = Extensions.AverageScansInScanRange(
            raw_file, start_scan, end_scan, scan_filter, options
        )
    table = averaged_scan_to_df(avg_scan)
    table.attrs["scan_check"] = [asdict(v) for v in verdicts]
    return table


def _check_scan_range(raw_file, start_scan: int, end_scan: int, scan_filter):
    """Measure every scan of the range that passes *scan_filter*."""
    numbers = [
        int(n)
        for n in raw_file.GetFilteredScanEnumerator(scan_filter)
        if start_scan <= n <= end_scan
    ]
    peaks, tic = [], []
    for number in numbers:
        stream = raw_file.GetCentroidStream(number, False)
        mass = _to_array(stream.Masses if stream is not None else None)
        if mass.size:
            peaks.append(
                np.array(
                    [mass, _to_array(stream.Intensities), _to_array(stream.Noises)]
                )
            )
        else:
            peaks.append(np.empty((3, 0)))
        tic.append(float(raw_file.GetScanStatsForScanNumber(number).TIC))
    return check_scans(numbers, peaks, tic)


_READER_CLASS = None


def _reader_class():
    """Python class for Thermo's ``IScanCreator`` (defined once per process)."""
    global _READER_CLASS
    if _READER_CLASS is not None:
        return _READER_CLASS

    from System import Array, Double
    from ThermoFisher.CommonCore.Data.Interfaces import IScanCreator

    def scaled(values, factor):
        return Array[Double]((_to_array(values) * factor).tolist())

    class AlignedScanReader(IScanCreator):
        """Hands scans to Thermo's averager with corrected masses."""

        __namespace__ = "NomHrmsFga"

        def __init__(self, raw_file, factors):
            self.raw_file = raw_file
            self.factors = factors
            self.numbers = []

        def Initialize(self, scan_numbers, cache_limit):
            self.numbers = [int(n) for n in scan_numbers]

        def CreateSegmentedScan(self, index):
            number = self.numbers[index]
            stats = self.raw_file.GetScanStatsForScanNumber(number)
            scan = self.raw_file.GetSegmentedScanFromScanNumber(number, stats)
            if self.factors[number] != 1.0:
                scan.Positions = scaled(scan.Positions, self.factors[number])
            return scan

        def CreateCentroidStream(self, index):
            number = self.numbers[index]
            stream = self.raw_file.GetCentroidStream(number, False)
            if self.factors[number] != 1.0:
                stream.Masses = scaled(stream.Masses, self.factors[number])
            return stream

    _READER_CLASS = AlignedScanReader
    return _READER_CLASS


def _average_aligned(raw_file, factors: dict[int, float], options):
    """Average the scans in *factors*, multiplying their masses first."""
    from System import Int32
    from System.Collections.Generic import List
    from ThermoFisher.CommonCore.Data.Business import ScanAveragerFactory

    numbers = List[Int32]()
    for number in sorted(factors):
        numbers.Add(number)
    averager = ScanAveragerFactory.GetScanAverager(raw_file)
    averager.ScanReader = _reader_class()(raw_file, factors)
    return averager.AverageScans(numbers, options, False)


# ── Helpers ────────────────────────────────────────────────────────────────────


def _scan_at_rt(raw_file, target_rt: float, first: int, last: int, mode: str) -> int:
    """Binary-search for the scan closest to *target_rt* minutes.

    Parameters
    ----------
    mode : ``"first"``
        Return the first scan ≥ target_rt.
    mode : ``"last"``
        Return the last scan ≤ target_rt.
    """
    lo, hi = first, last
    while lo < hi:
        mid = (lo + hi) // 2
        rt = raw_file.RetentionTimeFromScanNumber(mid)
        if rt < target_rt:
            lo = mid + 1
        else:
            hi = mid
    if mode == "last":
        while lo > first and raw_file.RetentionTimeFromScanNumber(lo) > target_rt:
            lo -= 1
        while lo < last and raw_file.RetentionTimeFromScanNumber(lo + 1) <= target_rt:
            lo += 1
    return lo


def _log(cb: Callable[[str], None] | None, msg: str) -> None:
    if cb:
        cb(msg)
