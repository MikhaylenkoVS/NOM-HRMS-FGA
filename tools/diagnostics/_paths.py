"""Пути диагностических скриптов: без привязки к одному компьютеру.

* ``NOM_DIAG_DIR`` — каталог кэшей и отчётов (по умолчанию
  ``<временный каталог>/nom_diagnostics``);
* ``NOM_MANUAL_DOCX`` — таблицы ручной разметки;
* ``NOM_REAL_SPECTRUM`` — усреднённый спектр для сравнения с синтетикой.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def diag_path(name: str = "") -> str:
    """Путь внутри каталога диагностики; каталог создаётся."""
    default = Path(tempfile.gettempdir()) / "nom_diagnostics"
    root = Path(os.environ.get("NOM_DIAG_DIR") or default)
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def user_file(variable: str) -> Path:
    """Файл пользователя из переменной окружения.

    Если переменная не задана, возвращается несуществующий путь с её именем:
    из сообщения об ошибке видно, что нужно указать.
    """
    return Path(os.environ.get(variable) or f"задайте переменную {variable}")
