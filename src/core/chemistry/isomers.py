"""Перебор позиционных изомеров для комбинации фрагментов.

:func:`assemble_molecule_from_combination` строит одну структуру на
комбинацию. Здесь перебираются все способы соединить те же фрагменты и группы;
повторы убираются по каноническому SMILES, а число COOH и OH в каждой
структуре проверяется по SMARTS.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache

from ._fragment import MoleculeFragment
from .fragments import ALL_FRAGMENTS, create_cooh, create_oh

COOH_SMARTS = "[CX3](=[OX1])[OX2H1]"
OH_SMARTS = "[OX2H1;!$([OX2H1][CX3]=[OX1])]"

#: Фрагменты, нестойкие в условиях пробоподготовки: пероксиды, карбаминовые
#: кислоты, гем-диолы. Такие структуры не предлагаются.
UNSTABLE_SMARTS = {
    "пероксид": "[OX2]-[OX2]",
    "карбаминовая кислота": "[#7]-[CX3](=[OX1])[OX2H1]",
    "гем-диол": "[CX4]([OX2H1])[OX2H1]",
}


@lru_cache(maxsize=None)
def _pattern(smarts: str):
    from rdkit import Chem

    return Chem.MolFromSmarts(smarts)


@dataclass
class IsomerSet:
    """Результат перебора. ``complete`` ложно, если сработал предел."""

    smiles: list[str] = field(default_factory=list)
    molecules: list[MoleculeFragment] = field(default_factory=list)
    rejected: Counter = field(default_factory=Counter)
    complete: bool = True

    def __len__(self) -> int:
        return len(self.smiles)


def _bare_mol(fragment: MoleculeFragment, label_points: bool):
    """RDKit-молекула без координат; точки присоединения — метка изотопа."""
    from rdkit import Chem

    orders = {
        1: Chem.BondType.SINGLE,
        2: Chem.BondType.DOUBLE,
        3: Chem.BondType.TRIPLE,
    }
    mol = Chem.RWMol()
    for index, symbol in enumerate(fragment.atoms):
        atom = Chem.Atom(symbol)
        if label_points:
            atom.SetIsotope(100 + fragment.attachment_counts.get(index, 0))
        mol.AddAtom(atom)
    for i, j, order in fragment.bonds:
        mol.AddBond(i, j, orders[order])
    mol = mol.GetMol()
    Chem.SanitizeMol(mol)
    return mol


def _state_key(fragment: MoleculeFragment) -> str:
    from rdkit import Chem

    return Chem.MolToSmiles(_bare_mol(fragment, label_points=True))


def _distinct_points(fragment: MoleculeFragment) -> list[int]:
    """По одному представителю от каждого класса симметричных точек."""
    from rdkit import Chem

    mol = _bare_mol(fragment, label_points=True)
    ranks = list(Chem.CanonicalRankAtoms(mol, breakTies=False))
    chosen: dict[int, int] = {}
    for index in fragment.attachment_counts:
        chosen.setdefault(ranks[index], index)
    return list(chosen.values())


def count_groups(mol) -> tuple[int, int]:
    """Число COOH и спиртовых/фенольных OH в молекуле RDKit."""
    return (
        len(mol.GetSubstructMatches(_pattern(COOH_SMARTS), maxMatches=1000)),
        len(mol.GetSubstructMatches(_pattern(OH_SMARTS), maxMatches=1000)),
    )


def enumerate_isomers(
    combination: dict, max_isomers: int = 500, max_states: int = 20_000
) -> IsomerSet:
    """Все различные структуры из фрагментов ``combination``.

    Порядок присоединения базовых фрагментов не фиксируется, поэтому
    достижимо любое дерево связей. ``max_isomers`` и ``max_states``
    ограничивают размер перебора; при срабатывании ``complete`` ложно.
    """
    from rdkit import Chem

    result = IsomerSet()
    parts = {name: ALL_FRAGMENTS[name]() for name in combination["bases"]}
    parts["__cooh"], parts["__oh"] = create_cooh(), create_oh()
    left = Counter(combination["bases"])
    stages = [left, Counter(__cooh=combination["cooh"], __oh=combination["oh"])]
    # Группы не открывают новых точек, поэтому их можно ставить последними.
    if not sum(stages[0].values()):
        stages = [stages[1]]

    first = stages[0]
    layer = {}
    for name in (n for n, c in first.items() if c > 0):
        rest = first - Counter({name: 1})
        layer[(_state_key(parts[name]), tuple(sorted(rest.items())))] = (
            parts[name],
            rest,
        )
    for number, stage in enumerate(stages):
        if number:
            layer = {
                (key[0], tuple(sorted(stage.items()))): (mol, +stage)
                for key, (mol, _) in layer.items()
            }
        while any(rest for _, rest in layer.values()):
            following = {}
            for mol, rest in layer.values():
                # Группы равноправны, порядок фиксируем; фрагменты — любой.
                names = sorted(rest) if number == 0 else sorted(rest)[:1]
                for name in names:
                    for mine in _distinct_points(mol):
                        for other in _distinct_points(parts[name]):
                            new = mol.connect_to(parts[name], mine, other)
                            new_rest = rest - Counter({name: 1})
                            key = (_state_key(new), tuple(sorted(new_rest.items())))
                            following.setdefault(key, (new, new_rest))
                    if len(following) >= max_states:
                        result.complete = False
                        break
                if len(following) >= max_states:
                    break
            layer = following
            if not layer:
                return result

    seen = set()
    wanted = (combination["cooh"], combination["oh"])
    for fragment, _ in layer.values():
        mol = _bare_mol(fragment, label_points=False)
        smiles = Chem.MolToSmiles(mol)
        if smiles in seen:
            continue
        seen.add(smiles)
        reason = next(
            (
                name
                for name, smarts in UNSTABLE_SMARTS.items()
                if mol.HasSubstructMatch(_pattern(smarts))
            ),
            None,
        )
        if reason is None and count_groups(mol) != wanted:
            reason = "число групп не совпало с заданным"
        if reason is not None:
            result.rejected[reason] += 1
            continue
        if len(result.smiles) >= max_isomers:
            result.complete = False
            break
        result.smiles.append(smiles)
        result.molecules.append(fragment)
    return result
