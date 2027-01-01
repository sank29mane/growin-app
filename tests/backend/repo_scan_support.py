"""Shared repository-walking helpers for backend static scanner tests.

Skips ``.venv`` and direct-child real local virtualenvs (non-symlink directories
without ``__init__.py`` containing a regular non-symlink ``pyvenv.cfg`` file and
a virtualenv Python interpreter) by pruning them during ``os.walk``. Ordinary
directories, packages, nested directories, symlinked markers, and directories
named ``venv_*`` without a real virtualenv layout remain scanned.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Collection, Iterator
from pathlib import Path

DEFAULT_SKIP_DIRS = frozenset({".venv", "__pycache__", "node_modules", ".git"})


def _is_regular_file_no_follow(path: Path) -> bool:
    """True only when ``path`` is a regular file and not a symlink."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_real_dir_no_follow(path: Path) -> bool:
    """True only when ``path`` is a real directory and not a symlink."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _has_venv_interpreter(path: Path) -> bool:
    """True when ``path`` contains a POSIX or Windows virtualenv Python binary."""
    return (
        (path / "bin" / "python").is_file()
        or (path / "bin" / "python3").is_file()
        or (path / "Scripts" / "python.exe").is_file()
    )


def is_virtualenv_dir(path: Path, *, root: Path | None = None) -> bool:
    """True for a ``.venv`` directory or a direct-child real virtualenv directory.

    A non-``.venv`` directory qualifies only when it is a real (non-symlink)
    directory directly under ``root`` (when ``root`` is given), is not a Python
    package (no ``__init__.py``), contains a non-symlink regular ``pyvenv.cfg``
    file, and contains a virtualenv interpreter (``bin/python``, ``bin/python3``,
    or ``Scripts/python.exe``).
    """
    if path.name == ".venv":
        return True
    if not _is_real_dir_no_follow(path):
        return False
    if root is not None:
        if path == root or path.resolve() == root.resolve():
            return False
        if path.parent != root and path.parent.resolve() != root.resolve():
            return False
    if os.path.lexists(path / "__init__.py"):
        return False
    if not _is_regular_file_no_follow(path / "pyvenv.cfg"):
        return False
    return _has_venv_interpreter(path)


def is_inside_virtualenv(path: Path, root: Path, skip_dirs: Collection[str] = (".venv",)) -> bool:
    """True when any directory strictly between ``root`` and ``path`` is skipped or a real venv."""
    rel = path.relative_to(root)
    skip = frozenset(skip_dirs)
    current = root
    for part in rel.parts[:-1]:
        current = current / part
        if part in skip or is_virtualenv_dir(current, root=root):
            return True
    return False


def _iter_repo_entries(
    root: Path,
    *,
    suffix: str | None = ".py",
    name_prefix: str | None = None,
    skip_dirs: Collection[str] = DEFAULT_SKIP_DIRS,
    include_dirs: bool = False,
) -> Iterator[Path]:
    """Yield files (and optionally non-pruned directories) under ``root``."""
    if not root.is_dir():
        return
    skip = frozenset(skip_dirs)
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        kept_dirs = sorted(
            name
            for name in dirnames
            if name not in skip and not is_virtualenv_dir(base / name, root=root)
        )
        dirnames[:] = kept_dirs
        if include_dirs:
            for dirname in kept_dirs:
                if suffix is not None and not dirname.endswith(suffix):
                    continue
                if name_prefix is not None and not dirname.startswith(name_prefix):
                    continue
                yield base / dirname
        for filename in sorted(filenames):
            if suffix is not None and not filename.endswith(suffix):
                continue
            if name_prefix is not None and not filename.startswith(name_prefix):
                continue
            yield base / filename


def iter_repo_entries(
    root: Path,
    *,
    suffix: str | None = None,
    name_prefix: str | None = None,
    skip_dirs: Collection[str] = DEFAULT_SKIP_DIRS,
) -> Iterator[Path]:
    """Yield files and non-pruned directories under ``root`` while pruning skipped dirs and real virtualenvs."""
    return _iter_repo_entries(
        root,
        suffix=suffix,
        name_prefix=name_prefix,
        skip_dirs=skip_dirs,
        include_dirs=True,
    )


def iter_repo_files(
    root: Path,
    *,
    suffix: str | None = ".py",
    name_prefix: str | None = None,
    skip_dirs: Collection[str] = DEFAULT_SKIP_DIRS,
) -> Iterator[Path]:
    """Yield files under ``root`` while pruning skipped dirs and real virtualenvs."""
    return _iter_repo_entries(
        root,
        suffix=suffix,
        name_prefix=name_prefix,
        skip_dirs=skip_dirs,
        include_dirs=False,
    )
