"""Safety Guard must treat gateway/* like backend/brokers/*.

Each case writes a real tab-separated changes file and runs
``.github/scripts/safety-guard.sh`` against ``.github/safety-paths.txt``.
Missing bash is a failure, not a skip.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUARD = ".github/scripts/safety-guard.sh"
PATTERNS = ".github/safety-paths.txt"


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.fail("bash is required to run the Safety Guard script")
    return bash


def run_guard(tmp_path: Path, change_line: str, *, reviewed: bool) -> subprocess.CompletedProcess[str]:
    tsv = tmp_path / "changes.tsv"
    tsv.write_text(change_line if change_line.endswith("\n") else f"{change_line}\n", encoding="utf-8")
    return subprocess.run(
        [_bash(), GUARD, str(tsv), PATTERNS],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], "REVIEWED": "true" if reviewed else "false"},
        capture_output=True,
        text=True,
    )


def test_added_gateway_app_is_blocked_until_reviewed(tmp_path):
    line = "added\tgateway/vm/gateway_vm/app.py\t"
    assert run_guard(tmp_path, line, reviewed=False).returncode == 1
    assert run_guard(tmp_path, line, reviewed=True).returncode == 0


def test_modified_gateway_ops_is_blocked_without_review(tmp_path):
    line = "modified\tgateway/ops/gcp_state.py\t"
    assert run_guard(tmp_path, line, reviewed=False).returncode == 1


def test_renamed_gateway_relay_doc_is_blocked_without_review(tmp_path):
    line = "renamed\tgateway/RELAY-API.md\tgateway/OLD.md"
    assert run_guard(tmp_path, line, reviewed=False).returncode == 1


def test_added_backend_brokers_client_is_still_blocked_without_review(tmp_path):
    line = "added\tbackend/brokers/breeze_gateway/client.py\t"
    assert run_guard(tmp_path, line, reviewed=False).returncode == 1


def test_modified_readme_is_not_blocked_without_review(tmp_path):
    line = "modified\tREADME.md\t"
    assert run_guard(tmp_path, line, reviewed=False).returncode == 0
