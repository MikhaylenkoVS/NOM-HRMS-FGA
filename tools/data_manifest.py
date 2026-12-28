"""Манифест данных: имена, размеры и SHA-256 файлов без самих спектров.

Спектры в репозиторий не выкладываются. Манифест позволяет проверить, что
результаты пересчитаны на тех же файлах.

    python tools/data_manifest.py create data/real_sets manifest.json
    python tools/data_manifest.py check  data/real_sets manifest.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def build(folder: Path) -> dict:
    """``{относительный путь: {size, sha256}}`` для всех файлов каталога."""
    return {
        path.relative_to(folder).as_posix(): {
            "size": path.stat().st_size,
            "sha256": sha256(path),
        }
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def differences(folder: Path, expected: dict) -> list[str]:
    actual = build(folder)
    out = [f"нет файла: {name}" for name in expected if name not in actual]
    out += [f"лишний файл: {name}" for name in actual if name not in expected]
    out += [
        f"изменён: {name}"
        for name in expected
        if name in actual and actual[name] != expected[name]
    ]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=("create", "check"))
    ap.add_argument("folder", type=Path)
    ap.add_argument("manifest", type=Path)
    args = ap.parse_args(argv)
    if not args.folder.is_dir():
        ap.error(f"нет каталога {args.folder}")
    if args.action == "create":
        files = build(args.folder)
        text = json.dumps(files, ensure_ascii=False, indent=2)
        args.manifest.write_text(text, encoding="utf-8")
        print(f"файлов: {len(files)}")
        return 0
    found = differences(args.folder, json.loads(args.manifest.read_text("utf-8")))
    print("\n".join(found) or "все файлы совпадают")
    return int(bool(found))


if __name__ == "__main__":
    sys.exit(main())
