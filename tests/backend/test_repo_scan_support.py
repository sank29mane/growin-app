"""Tests proving scanner tests skip real local virtualenvs only (pyvenv.cfg or .venv)."""

from __future__ import annotations

import os
import types
from pathlib import Path

import pytest
import test_costs_ticks
import test_model_registry_static
import test_model_registry_static_rules
import test_pilot_data_cas_snapshots
import test_shadow_india_exercises
from repo_scan_support import is_inside_virtualenv, is_virtualenv_dir, iter_repo_files


def _write(path: Path, text: str = "x = 1\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _plant_bad_file(backend: Path, rel: str, *, with_pyvenv_cfg: bool = False) -> Path:
    target = _write(
        backend / rel,
        (
            "from costs.ticks import _resolve_tick_from_table\n"
            "import shadow_india_fake_signer_support\n"
            "from model_config import x\n"
            'def f(model_name: str = "gpt-4o"):\n'
            "    return resolve_symbol(model_name)\n"
        ),
    )
    if with_pyvenv_cfg:
        _write(backend / Path(rel).parts[0] / "pyvenv.cfg", "home = /opt/homebrew/bin\n")
    return target


def test_iter_repo_files_skips_real_venv_only_and_prunes_descent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = tmp_path / "backend"
    _write(backend / "foo.py")
    _write(backend / "venv_notes" / "bar.py")
    _write(backend / "venv_forecast" / "pyvenv.cfg", "home = /usr/bin\n")
    _write(backend / "venv_forecast" / "bad.py")
    _write(backend / "venv_forecast" / "lib" / "python3.11" / "pkg.py")
    _write(backend / ".venv" / "dotvenv.py")
    _write(backend / "sub" / "real.py")
    _write(backend / "sub" / "local_env" / "pyvenv.cfg", "home = /usr/bin\n")
    _write(backend / "sub" / "local_env" / "bad.py")
    _write(backend / "fake_cfg_dir" / "pyvenv.cfg" / "marker.py")
    _write(backend / "fake_cfg_dir" / "inside.py")

    visited_dirs: list[Path] = []
    real_walk = os.walk

    def spy_walk(top, *args, **kwargs):
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            visited_dirs.append(Path(dirpath))
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(os, "walk", spy_walk)
    found = [p.relative_to(backend).as_posix() for p in iter_repo_files(backend)]
    assert found == [
        "foo.py",
        "fake_cfg_dir/inside.py",
        "fake_cfg_dir/pyvenv.cfg/marker.py",
        "sub/real.py",
        "venv_notes/bar.py",
    ]
    assert backend / "venv_forecast" not in visited_dirs
    assert backend / ".venv" not in visited_dirs
    assert backend / "sub" / "local_env" not in visited_dirs


def test_iter_repo_files_scans_venv_forecast_without_pyvenv_cfg(tmp_path: Path) -> None:
    backend = tmp_path / "backend"
    _write(backend / "venv_forecast" / "bad.py")
    found = [p.relative_to(backend).as_posix() for p in iter_repo_files(backend)]
    assert found == ["venv_forecast/bad.py"]


def test_root_pyvenv_cfg_does_not_hide_files_directly_under_root(tmp_path: Path) -> None:
    _write(tmp_path / "pyvenv.cfg", "home = /usr/bin\n")
    _write(tmp_path / "foo.py")
    found = [p.relative_to(tmp_path).as_posix() for p in iter_repo_files(tmp_path)]
    assert found == ["foo.py"]
    assert not is_inside_virtualenv(tmp_path / "foo.py", tmp_path)


def test_is_virtualenv_dir_requires_dot_venv_or_regular_pyvenv_cfg_file(tmp_path: Path) -> None:
    dot_venv = tmp_path / ".venv"
    dot_venv.mkdir()
    assert is_virtualenv_dir(dot_venv)

    real_venv = tmp_path / "venv_forecast"
    _write(real_venv / "pyvenv.cfg", "home = /usr/bin\n")
    assert is_virtualenv_dir(real_venv)

    fake_venv = tmp_path / "venv_fake"
    fake_venv.mkdir()
    assert not is_virtualenv_dir(fake_venv)

    dir_cfg = tmp_path / "venv_dir_cfg"
    (dir_cfg / "pyvenv.cfg").mkdir(parents=True)
    assert not is_virtualenv_dir(dir_cfg)


def test_iter_repo_files_name_prefix_respects_pyvenv_cfg(tmp_path: Path) -> None:
    backend = tmp_path / "backend"
    _write(backend / "venv_forecast" / "pyvenv.cfg", "home = /usr/bin\n")
    _write(backend / "venv_forecast" / "shadow_india_fake_signer_support.py")
    _write(backend / "venv_plain" / "shadow_india_fake_signer_support.py")
    found = [
        p.relative_to(backend).as_posix()
        for p in iter_repo_files(
            backend,
            suffix=None,
            name_prefix="shadow_india_fake_signer_support",
            skip_dirs={".venv", "__pycache__"},
        )
    ]
    assert found == ["venv_plain/shadow_india_fake_signer_support.py"]


@pytest.mark.parametrize("with_pyvenv_cfg", [True, False])
def test_costs_ticks_scanner_respects_pyvenv_cfg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_pyvenv_cfg: bool
) -> None:
    backend = tmp_path / "backend"
    _write(backend / "strategy_india" / "ticks.py")
    _plant_bad_file(backend, "venv_forecast/bad.py", with_pyvenv_cfg=with_pyvenv_cfg)
    monkeypatch.setattr(test_costs_ticks, "BACKEND_ROOT", backend)
    if with_pyvenv_cfg:
        test_costs_ticks.test_only_ticks_py_imports_the_low_level_resolver_and_loader()
    else:
        with pytest.raises(AssertionError, match="venv_forecast/bad.py"):
            test_costs_ticks.test_only_ticks_py_imports_the_low_level_resolver_and_loader()


@pytest.mark.parametrize("with_pyvenv_cfg", [True, False])
def test_model_registry_static_scanners_respect_pyvenv_cfg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_pyvenv_cfg: bool
) -> None:
    backend = tmp_path / "backend"
    _write(backend / "foo.py")
    _plant_bad_file(backend, "venv_forecast/bad.py", with_pyvenv_cfg=with_pyvenv_cfg)
    monkeypatch.setattr(test_model_registry_static, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(test_model_registry_static, "BACKEND", backend)
    monkeypatch.setattr(test_model_registry_static_rules, "BACKEND", backend)
    expected = ["foo.py"] if with_pyvenv_cfg else ["foo.py", "venv_forecast/bad.py"]
    assert [p.relative_to(backend).as_posix() for p in test_model_registry_static._backend_python_files()] == expected
    assert [p.relative_to(backend).as_posix() for p in test_model_registry_static_rules.backend_files()] == expected


def test_model_registry_static_still_scans_ordinary_backend_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = tmp_path / "backend"
    _plant_bad_file(backend, "foo.py", with_pyvenv_cfg=False)
    monkeypatch.setattr(test_model_registry_static, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(test_model_registry_static, "BACKEND", backend)
    with pytest.raises(AssertionError, match="foo.py"):
        test_model_registry_static.test_no_model_default_parameters_or_fields_in_backend()


@pytest.mark.parametrize("with_pyvenv_cfg", [True, False])
def test_cas_snapshot_scanner_and_repo_local_respect_pyvenv_cfg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_pyvenv_cfg: bool
) -> None:
    backend = tmp_path / "backend"
    _write(backend / "brokers" / "breeze_gateway" / "intraday_probe.py", "def f():\n    return resolve_broker\n")
    planted = _plant_bad_file(backend, "venv_forecast/bad.py", with_pyvenv_cfg=with_pyvenv_cfg)
    monkeypatch.setattr(test_pilot_data_cas_snapshots, "REPO", tmp_path)
    monkeypatch.setattr(test_pilot_data_cas_snapshots, "REPO_BACKEND", backend.resolve())
    mod = types.SimpleNamespace(__file__=str(planted))
    assert test_pilot_data_cas_snapshots._repo_local(mod) is (not with_pyvenv_cfg)
    if with_pyvenv_cfg:
        test_pilot_data_cas_snapshots.test_cas_decision_paths_use_resolve_broker_only()
    else:
        with pytest.raises(AssertionError, match="venv_forecast/bad.py"):
            test_pilot_data_cas_snapshots.test_cas_decision_paths_use_resolve_broker_only()


@pytest.mark.parametrize("with_pyvenv_cfg", [True, False])
def test_shadow_india_exercise_scanners_respect_pyvenv_cfg(tmp_path: Path, with_pyvenv_cfg: bool) -> None:
    backend = tmp_path / "backend"
    _write(backend / "foo.py")
    _plant_bad_file(backend, "venv_forecast/bad.py", with_pyvenv_cfg=with_pyvenv_cfg)
    expected = [] if with_pyvenv_cfg else ["venv_forecast/bad.py"]
    assert test_shadow_india_exercises.support_references(backend) == expected
    assert test_shadow_india_exercises.import_hits(backend) == expected
