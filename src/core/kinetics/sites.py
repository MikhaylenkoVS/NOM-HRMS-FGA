"""Реакционные центры молекулы: типы COOH и OH по SMARTS."""

from __future__ import annotations

from functools import lru_cache

import numpy as np

_COOH = "[CX3](=O)([OX2H1])"

#: ``(тип, опыт, SMARTS)`` от частного к общему; гидроксил получает первый
#: подошедший тип. Последний тип опыта собирает все остальные группы.
SITE_TYPES = (
    ("ArCOOH_oOH", "A", f"[$({_COOH}-c:c-[OX2H1])]"),
    ("ArCOOH", "A", f"[$({_COOH}-c)]"),
    ("AlkCOOH", "A", f"[$({_COOH}-[CX4])]"),
    ("COOH_other", "A", f"[$({_COOH})]"),
    ("ArOH_oCOOH", "B", f"[$([OX2H1]-c:c-{_COOH})]"),
    ("ArOH", "B", "[$([OX2H1]-c)]"),
    ("AlkOH", "B", "[$([OX2H1]-[CX4])]"),
    ("OH_other", "B", "[$([OX2H1]-[#6;!$([CX3]=O)])]"),
)


@lru_cache(maxsize=1)
def _patterns():
    from rdkit import Chem

    return [Chem.MolFromSmarts(smarts) for _, _, smarts in SITE_TYPES]


def count_sites(mol) -> np.ndarray:
    """Число центров каждого типа; принимает ``Mol`` или SMILES."""
    from rdkit import Chem

    if isinstance(mol, str):
        text, mol = mol, Chem.MolFromSmiles(mol)
        if mol is None:
            raise ValueError(f"SMILES не разобран: {text!r}")
    counts = np.zeros(len(SITE_TYPES), dtype=int)
    seen: set = set()
    limit = max(1000, mol.GetNumAtoms())
    for i, pattern in enumerate(_patterns()):
        # Каждый SMARTS описывает один атом: C карбоксила либо O гидроксила.
        found = mol.GetSubstructMatches(pattern, maxMatches=limit)
        atoms = {match[0] for match in found} - seen
        counts[i] = len(atoms)
        seen |= atoms
    return counts


def site_matrix(molecules) -> np.ndarray:
    """Матрица «молекула × тип центра» — вход дифференцируемой модели."""
    rows = [count_sites(m) for m in molecules]
    return np.array(rows, dtype=int).reshape(len(rows), len(SITE_TYPES))
