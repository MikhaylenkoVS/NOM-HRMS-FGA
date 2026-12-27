"""Проверка сканов: сдвиг, потеря сигнала, внутренний разнобой."""

import numpy as np
import pytest

from src.core.io.scan_check import check_scans

RNG = np.random.default_rng(7)
MASS = np.sort(RNG.uniform(200, 700, 300))
HEIGHT = RNG.lognormal(4, 1, 300) + 20


def scan(shift=0.0, scale=1.0, jitter=0.05):
    """Скан с общим сдвигом (число) или сдвигом каждого пика (массив), ppm."""
    noise = RNG.normal(0, jitter, MASS.size)
    mass = MASS * (1 + (shift + noise) * 1e-6)
    return np.array([mass, HEIGHT * scale, np.ones(MASS.size)])


def run(changed, tic=None, n=10):
    peaks = [scan() for _ in range(n)]
    peaks[4] = changed
    tics = np.ones(n)
    if tic is not None:
        tics[4] = tic
    return check_scans(range(1, n + 1), peaks, tics)


def test_clean_scans_are_kept_untouched():
    verdicts = run(scan())
    assert {v.action for v in verdicts} == {"keep"}
    assert {v.factor for v in verdicts} == {1.0}


@pytest.mark.parametrize("shift", [-1.98, 0.6, 7.0])
def test_common_shift_is_aligned(shift):
    peaks = scan(shift)
    verdicts = run(peaks)
    assert [v.scan for v in verdicts if v.action != "keep"] == [5]
    assert verdicts[4].action == "align"
    residual = (peaks[0] * verdicts[4].factor / MASS - 1) * 1e6
    assert abs(np.median(residual)) < 0.02


def test_small_drift_is_not_touched():
    assert run(scan(0.12))[4].action == "keep"


def test_shift_is_measured_against_majority_when_reference_scan_is_the_bad_one():
    verdicts = run(scan(2.0), tic=1.5)
    assert [v.scan for v in verdicts if v.action == "align"] == [5]


def test_split_scan_is_dropped():
    split = np.where(np.arange(MASS.size) % 2, 0.0, 0.8)
    assert run(scan(split))[4].action == "drop"


def test_scan_without_signal_is_dropped():
    assert run(np.empty((3, 0)), tic=0.0003)[4].action == "drop"


def test_weak_shifted_scan_is_dropped_but_weak_good_scan_is_kept():
    assert run(scan(1.0), tic=0.3)[4].action == "drop"
    assert run(scan(), tic=0.3)[4].action == "keep"


def test_different_composition_is_kept():
    other = scan()
    other[0] += 0.37
    verdict = run(other)[4]
    assert (verdict.action, verdict.n_anchors < 20) == ("keep", True)


def test_two_scans_cannot_be_compared():
    verdicts = check_scans([1, 2], [scan(), scan(3.0)], [1.0, 1.0])
    assert {v.action for v in verdicts} == {"keep"}


def test_no_scans_and_no_peaks():
    empty = np.empty((3, 0))
    assert check_scans([], [], []) == []
    assert len(check_scans([1, 2, 3], [empty] * 3, [0.0] * 3)) == 3


def test_length_mismatch_is_an_error():
    with pytest.raises(ValueError):
        check_scans([1], [], [1.0])
