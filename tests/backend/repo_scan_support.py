"""Shared repository-walking helpers for backend static scanner tests.

Skips ``.venv`` and real local virtualenvs (directories containing a ``pyvenv.cfg``
file) by pruning them during ``os.walk``. Ordinary directories—even ones named
``venv_*`` without a ``pyvenv.cfg`` file—remain scanned.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterator
from pathlib import Path

DEFAULT_SKIP_DIRS = frozenset({".venv", "__pycache__", "node_modules", ".git"})


def is_virtualenv_dir(path: Path) -> bool:
    """True for a ``.venv`` directory or a directory containing a ``pyvenv.cfg`` file."""
    return path.name == ".venv" or (path / "pyvenv.cfg").is_file()


def is_inside_virtualenv(path: Path, root: Path, skip_dirs: Collection[str] = (".venv",)) -> bool:
    """True when any directory strictly between ``root`` and ``path`` is skipped or a real venv."""
    rel = path.relative_to(root)
    skip = frozenset(skip_dirs)
    current = root
    for part in rel.parts[:-1]:
        current = current / part
        if part in skip or is_virtualenv_dir(current):
            return True
    return False


def iter_repo_files(
    root: Path,
    *,
    suffix: str | None = ".py",
    name_prefix: str | None = None,
    skip_dirs: Collection[str] = DEFAULT_SKIP_DIRS,
) -> Iterator[Path]:
    """Yield files under ``root`` while pruning skipped dirs and real virtualenvs."""
    if not root.is_dir():
        return
    skip = frozenset(skip_dirs)
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in skip and not is_virtualenv_dir(base / name)
        )
        for filename in sorted(filenames):
            if suffix is not None and not filename.endswith(suffix):
                continue
            if name_prefix is not None and not filename.startswith(name_prefix):
                continue
            yield base / filename
