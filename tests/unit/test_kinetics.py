"""Модуль кинетики: точность свёртки, градиенты, ранжирование изомеров."""

from itertools import product

import numpy as np
import pytest

from src.core.kinetics import (
    SITE_TYPES,
    SiteParameters,
    count_sites,
    envelope,
    log_odds,
    rank_isomers,
)

pytest.importorskip("rdkit")
NAMES = [t[0] for t in SITE_TYPES]


def named(counts):
    return {n: int(c) for n, c in zip(NAMES, counts) if c}


@pytest.mark.parametrize(
    "smiles, expected",
    [
        ("OC(=O)c1ccccc1O", {"ArCOOH_oOH": 1, "ArOH_oCOOH": 1}),
        ("OC(=O)c1ccc(O)cc1", {"ArCOOH": 1, "ArOH": 1}),
        ("OCC(O)C(=O)O", {"AlkCOOH": 1, "AlkOH": 2}),
        ("OC(=O)C=C", {"COOH_other": 1}),
        ("COC(=O)c1ccccc1", {}),
    ],
)
def test_site_types(smiles, expected):
    assert named(count_sites(smiles)) == expected


def test_bad_smiles_is_an_error():
    with pytest.raises(ValueError):
        count_sites("C1CC")


def test_envelope_matches_cube_of_states():
    """Свёртка совпадает с интегрированием кинетики на кубе 2^N."""
    expm = pytest.importorskip("scipy.linalg").expm

    counts = [1, 2, 1, 0, 1, 1, 0, 0]
    rng = np.random.default_rng(0)
    p = SiteParameters(rng.uniform(0.2, 2, 8), rng.normal(0, 1, 8))
    kinds = [0, 1, 1, 2]
    states = list(product((0, 1), repeat=4))
    index = {s: i for i, s in enumerate(states)}
    k = np.zeros((16, 16))
    for s in states:
        for j in range(4):
            if not s[j]:
                t = (*s[:j], 1, *s[j + 1 :])
                k[index[t], index[s]] += p.v[kinds[j]]
                k[index[s], index[s]] -= p.v[kinds[j]]
    amount = expm(k * 0.9)[:, 0]
    signal = np.zeros(5)
    for s in states:
        free = sum(p.w[kinds[j]] for j in range(4) if not s[j])
        signal[sum(s)] += amount[index[s]] * np.exp(free)
    got = envelope(counts, log_odds(p, 0.9), "A")
    np.testing.assert_allclose(got, signal / signal.sum(), rtol=1e-10)


def test_rate_and_response_are_not_separable_at_one_time():
    """Разные v и w с одинаковым theta дают одну огибающую."""
    v1, v2 = np.full(8, 0.5), np.full(8, 1.5)
    a = SiteParameters(v1, np.zeros(8))
    b = SiteParameters(v2, np.log(np.expm1(v2)) - np.log(np.expm1(v1)))
    counts = [0, 3, 0, 0, 0, 0, 0, 0]
    same = [envelope(counts, log_odds(p, 1.0), "A") for p in (a, b)]
    later = [envelope(counts, log_odds(p, 2.0), "A") for p in (a, b)]
    np.testing.assert_allclose(*same)
    assert np.abs(later[0] - later[1]).max() > 0.05


ISOMERS = [
    "OC(=O)c1ccc(C(=O)O)cc1",
    "OC(=O)c1cccc(C(=O)O)c1",
    "OC(=O)Cc1ccc(C(=O)O)o1",
    "OC(=O)Cc1ccc(CC(=O)O)cc1",
]


def test_indistinguishable_isomers_share_one_class():
    table = rank_isomers(ISOMERS, {"A": [1.0, 1.0, 1.0]})
    assert [0, 1] in table.members.tolist()
    assert table.probability.sum() == pytest.approx(1)
    assert not table.calibrated.any()


def test_calibrated_parameters_recover_the_true_class():
    theta = np.array([-1.0, -1.0, 2.0, 0, 0, 0, 0, 0])
    truth = envelope(count_sites(ISOMERS[3]), theta, "A")
    table = rank_isomers(ISOMERS, {"A": truth}, theta, np.full(8, 0.2))
    assert table.members[0] == [3]
    assert table.probability[0] > 0.95


def test_no_data_returns_structure_shares():
    table = rank_isomers(ISOMERS, {})
    assert sorted(table.probability.round(6)) == [0.25, 0.25, 0.5]
    np.testing.assert_allclose(table.data_ratio, 1.0)


def test_too_long_series_excludes_everything():
    table = rank_isomers(ISOMERS, {"A": [1.0, 1.0, 1.0, 1.0]})
    assert table.probability.isna().all()


def test_torch_matches_numpy_and_gradients():
    torch = pytest.importorskip("torch")
    from src.core.kinetics.torch_model import fit_log_odds, log_envelope

    counts = np.array([[1, 2, 0, 1, 0, 2, 1, 0], [0, 0, 0, 0, 1, 0, 0, 0]])
    theta = torch.tensor(np.linspace(-2, 2, 8), requires_grad=True)
    for exp in "AB":
        got = log_envelope(counts, theta, exp).exp().detach().numpy()
        for row, c in zip(got, counts):
            want = envelope(c, theta.detach().numpy(), exp)
            np.testing.assert_allclose(row[: len(want)], want, rtol=1e-10)
            assert (row[len(want) :] == 0).all()

    def head(x):
        return log_envelope(counts[:1], x, "A")

    assert torch.autograd.gradcheck(head, (theta,))
    counts = np.array([[0, 2, 0, 0, 0, 0, 0, 0], [0, 1, 1, 0, 0, 0, 0, 0]])
    true = np.array([0, -0.7, 0.9, 0, 0, 0, 0, 0])
    data = [envelope(c, true, "A") for c in counts]
    fitted, error = fit_log_odds(counts, data, "A")
    np.testing.assert_allclose(fitted[1:3], true[1:3], atol=0.08)
    assert error[0] == pytest.approx(1.5) and error[1] < 0.3
