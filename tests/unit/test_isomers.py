"""Перебор позиционных изомеров с проверкой числа групп."""

import pytest

pytest.importorskip("rdkit")

from src.core.chemistry.fragment_combinations import (  # noqa: E402
    find_fragment_combinations,
)
from src.core.chemistry.isomers import count_groups, enumerate_isomers  # noqa: E402


def combination(cooh, oh, carbon, oxygen, ihd):
    found = find_fragment_combinations(
        {"C": carbon, "O": oxygen}, ihd, num_cooh=cooh, num_oh=oh
    )
    return next(c for c in found if c["bases"] == {"benzene": 1})


def test_hydroxybenzoic_acids():
    result = enumerate_isomers(combination(1, 1, 7, 3, 5))
    assert result.complete and len(result) == 3


def test_dihydroxybenzenedicarboxylic_acids():
    """C6H2(COOH)2(OH)2: по лемме Бёрнсайда 11 изомеров."""
    result = enumerate_isomers(combination(2, 2, 8, 6, 6))
    assert result.complete and len(result) == 11
    from rdkit import Chem

    assert len(set(result.smiles)) == 11
    for text in result.smiles:
        assert count_groups(Chem.MolFromSmiles(text)) == (2, 2)


def test_limit_is_reported():
    result = enumerate_isomers(combination(2, 2, 8, 6, 6), max_isomers=4)
    assert len(result) == 4 and not result.complete
