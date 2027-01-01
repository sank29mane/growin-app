"""Pre-qualification verification and ``start-run`` gate for Phase 64 qualifying runs (64-05 Task 2).

Reads ``64-COVERAGE-REGISTRATION.md`` (fenced YAML blocks for QP-1..QP-7 and QP-2b), verifies the registration
sha256 and every QP evidence file's sha256, and evaluates every QP semantic predicate over the parsed evidence.
A correctly hashed file whose content fails its predicate refuses with ``QP_<n>_NOT_MET`` (or a specific typed code
such as ``procedure_spec_mismatch`` / ``procedure_impl_mismatch``) and the offending field name.

Pure over local files and read-only SQLite: no network, no subprocess, no clock, no randomness, no ``execution`` or
``gateway`` imports.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import yaml

from costs import cas_class as _cas_class
from costs.core import ScheduleError, load_strict_json
from costs.intraday_fills import R15_UPPER_BOUND, parse_intraday_scenarios
from pilot_data import cas_snapshots as _cas_snapshots

from . import policy
from .evidence import (
    DIR_MODE,
    GENESIS,
    EvidenceError,
    EvidenceRefused,
    EvidenceStore,
    _RUN_ID,
    _fsync_dir,
    _refuse_unsafe_root,
    read_records,
)

RUN_CLASS_QUALIFYING = "qualifying"
CAS_SPEC_PIN = "cas_procedure_spec"
CAS_IMPL_PIN = "cas_procedure_impl"
REGISTRATION_PIN = "coverage_registration_sha256"
SCHEDULE_PIN = "schedule_sha256"

_HEX64 = re.compile(r"^[0-9a-f]{64}\Z")
_HEX40 = re.compile(r"^[0-9a-f]{40}\Z")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")
_YAML_FENCE = re.compile(r"```(?:ya?ml)\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---(?:\s*\n|\Z)", re.DOTALL)
_SESSION_HEAD = re.compile(r"^###\s+Session\s+(\d+)\s*:\s*(.+?)\s*$", re.MULTILINE)
_RESULT_LINE = re.compile(r"^\s*(?:[-*]\s*)?RESULT\b[:\s]+(.+?)\s*$", re.MULTILINE | re.IGNORECASE)
_RATIO_LINE = re.compile(r"\bratio\s+([0-9]+(?:\.[0-9]+)?|none)\b", re.IGNORECASE)
_ROWS_LINE = re.compile(r"\brows\s+(\d+|unknown)\b", re.IGNORECASE)
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+(.*))?$")
_INDENTED_ATX_RE = re.compile(r"^(?: {4,}| {0,3}\t[ \t]*)#{1,6}(?:[ \t]+(.*))?$")
_SETEXT_TEXT_RE = re.compile(r"^ {0,3}\S.*$")
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
_PRE_CLOSE_HEADING_RE = re.compile(r"\bpre[- ]close\b", re.IGNORECASE)
_POST_CLOSE_HEADING_RE = re.compile(r"\bpost[- ]close\b", re.IGNORECASE)

# 64-02 verification break-proofs: 1-27 plus Task 2b plants 28-35 with 29a and 29b (36 distinct ids).
EXPECTED_64_02_BREAK_PROOFS: tuple[str, ...] = (
    *(str(i) for i in range(1, 28)),
    "28",
    "29a",
    "29b",
    *(str(i) for i in range(30, 36)),
)
_SIM_TABLES = ("simulation_account", "simulated_fills", "simulated_cash", "simulated_cash_events")


class QualifyRefused(Exception):
    """Pre-qualification or start-run refused. ``code`` is stable; ``field`` names the failing check field."""

    def __init__(self, code: str, *, field: str | None = None) -> None:
        super().__init__(code if field is None else f"{code}:{field}")
        self.code = code
        self.field = field


@dataclass(frozen=True)
class VerifiedRegistration:
    """Verified registration summary pinned into ``manifest.json`` and ``qualifying_start``."""

    registration_sha256: str
    params_sha256: str
    dataset_sha256: str
    universe_sha256: str | None
    schedule_version: str
    schedule_sha256: str
    cas_procedure_version: int
    spec_sha256: str
    impl_sha256: str
    u24_status: str
    u24_evidence_ref: str
    sizing_note: str
    coverage_rule: str
    code_commit: str | None
    deploy_commit: str | None
    operator_signature_line: str
    operator_signature_date: str
    resolved_aborts: Mapping[str, str] = field(default_factory=dict)
    qp_hashes: Mapping[str, str] = field(default_factory=dict)
    blocks: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64.fullmatch(value))


def _is_hex40(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX40.fullmatch(value))


def _is_iso_date(value: Any) -> bool:
    if isinstance(value, date) and not isinstance(value, datetime):
        return True
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value.strip()):
        return False
    try:
        date.fromisoformat(value.strip())
    except ValueError:
        return False
    return True


def _date_str(value: Any) -> str:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    return str(value).strip()


def _nonempty_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped or ("<" in stripped and ">" in stripped):
        return None
    return stripped


def _resolve_file(path_value: Any, base_dirs: Sequence[Path], *, code: str, field_name: str) -> Path:
    if not isinstance(path_value, str) or not path_value.strip():
        raise QualifyRefused(code, field=field_name)
    candidate = Path(path_value.strip())
    if candidate.is_absolute():
        if candidate.is_file():
            return candidate
        raise QualifyRefused(code, field=field_name)
    for base in base_dirs:
        joined = (base / candidate).resolve()
        if joined.is_file():
            return joined
    raise QualifyRefused(code, field=field_name)


def _read_hashed_file(
    ref: Mapping[str, Any],
    base_dirs: Sequence[Path],
    *,
    qp_code: str,
    prefix: str,
) -> tuple[Path, bytes, str]:
    path_val = ref.get("path")
    sha_val = ref.get("sha256")
    if not isinstance(path_val, str) or not path_val.strip():
        raise QualifyRefused(qp_code, field=f"{prefix}.path")
    if not _is_hex64(sha_val):
        raise QualifyRefused(qp_code, field=f"{prefix}.sha256")
    resolved = _resolve_file(path_val, base_dirs, code=qp_code, field_name=f"{prefix}.path")
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        raise QualifyRefused(qp_code, field=f"{prefix}.path") from exc
    actual = _sha256_bytes(raw)
    if actual != sha_val:
        raise QualifyRefused("QP_HASH_MISMATCH", field=f"{prefix}.sha256")
    return resolved, raw, actual


def _collect_evidence_refs(obj: Any, prefix: str) -> list[tuple[str, Mapping[str, Any]]]:
    """Walk a QP block for ``{path, sha256}`` mappings so every pinned evidence file hash is verified."""

    found: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(obj, Mapping):
        if "path" in obj or "sha256" in obj:
            found.append((prefix, obj))
        for key, value in obj.items():
            if key in ("path", "sha256"):
                continue
            found.extend(_collect_evidence_refs(value, f"{prefix}.{key}"))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(_collect_evidence_refs(item, f"{prefix}[{idx}]"))
    return found


def _parse_registration_markdown(text: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Parse fenced YAML blocks from ``64-COVERAGE-REGISTRATION.md``."""

    matches = _YAML_FENCE.findall(text)
    if not matches:
        raise QualifyRefused("registration_invalid", field="yaml_blocks")
    meta: dict[str, Any] = {}
    qps: dict[str, dict[str, Any]] = {}
    qp_keys = ("QP-1", "QP-2", "QP-2b", "QP-3", "QP-4", "QP-5", "QP-6", "QP-7")
    for raw_block in matches:
        try:
            parsed = yaml.safe_load(raw_block)
        except yaml.YAMLError as exc:
            raise QualifyRefused("registration_invalid", field="yaml_syntax") from exc
        if not isinstance(parsed, Mapping):
            raise QualifyRefused("registration_invalid", field="yaml_mapping")
        qp_id = parsed.get("qp") or parsed.get("id")
        if isinstance(qp_id, str) and qp_id in qp_keys:
            if qp_id in qps:
                raise QualifyRefused("registration_invalid", field=qp_id)
            qps[qp_id] = dict(parsed)
            continue
        nested_qp = False
        for key in qp_keys:
            if key in parsed:
                nested_qp = True
                block = parsed[key]
                if not isinstance(block, Mapping):
                    raise QualifyRefused("registration_invalid", field=key)
                if key in qps:
                    raise QualifyRefused("registration_invalid", field=key)
                qps[key] = dict(block)
        for key, value in parsed.items():
            if key not in qp_keys:
                if key in meta and meta[key] != value:
                    raise QualifyRefused("registration_invalid", field=str(key))
                meta[str(key)] = value
        if not nested_qp and qp_id is not None and qp_id not in qp_keys:
            raise QualifyRefused("registration_invalid", field="qp")
    return meta, qps


def _parse_frontmatter(text: str) -> dict[str, Any]:
    match = _FRONTMATTER.match(text)
    if not match:
        return {}
    try:
        parsed = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


# --- pure .git loose-object reader (no subprocess) ---------------------------------------------------


def _git_dir(repo_root: Path) -> Path | None:
    marker = repo_root / ".git"
    try:
        if marker.is_dir():
            return marker
        if marker.is_file():
            text = marker.read_text(encoding="ascii").strip()
            if text.startswith("gitdir:"):
                return (repo_root / text[len("gitdir:") :].strip()).resolve()
    except (OSError, UnicodeDecodeError):
        return None
    return None


def _git_object_dirs(gitdir: Path) -> list[Path]:
    dirs = [gitdir / "objects"]
    commondir = gitdir / "commondir"
    if commondir.is_file():
        try:
            common = (gitdir / commondir.read_text(encoding="ascii").strip()).resolve()
            dirs.append(common / "objects")
        except (OSError, UnicodeDecodeError):
            pass
    return [d for d in dirs if d.is_dir()]


def _read_loose_git_object(object_dirs: Sequence[Path], sha: str) -> tuple[str, bytes] | None:
    for obj_dir in object_dirs:
        path = obj_dir / sha[:2] / sha[2:]
        if not path.is_file():
            continue
        try:
            raw = zlib.decompress(path.read_bytes())
        except (OSError, zlib.error):
            continue
        nul = raw.find(b"\x00")
        if nul < 0:
            continue
        header = raw[:nul].decode("ascii", errors="replace")
        kind = header.split(" ", 1)[0]
        return kind, raw[nul + 1 :]
    return None


def _loose_is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool | None:
    """Return True/False if resolvable from loose objects, or None when packed objects are missing."""

    if ancestor == descendant:
        return True
    gitdir = _git_dir(repo_root)
    if gitdir is None:
        return None
    object_dirs = _git_object_dirs(gitdir)
    seen: set[str] = set()
    stack = [descendant]
    while stack:
        current = stack.pop()
        if current == ancestor:
            return True
        if current in seen:
            continue
        seen.add(current)
        obj = _read_loose_git_object(object_dirs, current)
        if obj is None or obj[0] != "commit":
            return None
        for line in obj[1].decode("utf-8", errors="replace").splitlines():
            if not line:
                break
            if line.startswith("parent "):
                parent = line.split(" ", 1)[1].strip()
                if _is_hex40(parent):
                    stack.append(parent)
    return False


def _loose_tree_blob(object_dirs: Sequence[Path], tree_sha: str, parts: Sequence[str]) -> bytes | None:
    current_tree = tree_sha
    for idx, name in enumerate(parts):
        obj = _read_loose_git_object(object_dirs, current_tree)
        if obj is None or obj[0] != "tree":
            return None
        data = obj[1]
        pos = 0
        matched_sha: str | None = None
        while pos < len(data):
            sp = data.find(b" ", pos)
            nul = data.find(b"\x00", sp + 1)
            if sp < 0 or nul < 0 or nul + 21 > len(data):
                break
            entry_name = data[sp + 1 : nul].decode("utf-8", errors="replace")
            entry_sha = data[nul + 1 : nul + 21].hex()
            pos = nul + 21
            if entry_name == name:
                matched_sha = entry_sha
                break
        if matched_sha is None:
            return None
        if idx == len(parts) - 1:
            blob = _read_loose_git_object(object_dirs, matched_sha)
            return blob[1] if blob and blob[0] == "blob" else None
        current_tree = matched_sha
    return None


def _loose_commit_file(repo_root: Path, commit: str, rel_path: str) -> bytes | None:
    gitdir = _git_dir(repo_root)
    if gitdir is None:
        return None
    object_dirs = _git_object_dirs(gitdir)
    obj = _read_loose_git_object(object_dirs, commit)
    if obj is None or obj[0] != "commit":
        return None
    tree_sha: str | None = None
    for line in obj[1].decode("utf-8", errors="replace").splitlines():
        if not line:
            break
        if line.startswith("tree "):
            tree_sha = line.split(" ", 1)[1].strip()
            break
    if not tree_sha or not _is_hex40(tree_sha):
        return None
    return _loose_tree_blob(object_dirs, tree_sha, [p for p in rel_path.split("/") if p])


# --- per-QP semantic predicates ---------------------------------------------------------------------


def _check_qp1(block: Mapping[str, Any], raw_verdict: bytes, *, meta: Mapping[str, Any], base_dirs: Sequence[Path]) -> tuple[str, str]:
    try:
        doc = json.loads(raw_verdict.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise QualifyRefused("QP_1_NOT_MET", field="holdout_verdict") from exc
    if not isinstance(doc, Mapping):
        raise QualifyRefused("QP_1_NOT_MET", field="holdout_verdict")
    if doc.get("kind") is not None and doc.get("kind") != "holdout":
        raise QualifyRefused("QP_1_NOT_MET", field="kind")
    verdict_obj = doc.get("holdout_verdict") if isinstance(doc.get("holdout_verdict"), Mapping) else doc
    if verdict_obj.get("verdict") != "PASS":
        raise QualifyRefused("QP_1_NOT_MET", field="verdict")
    if verdict_obj.get("passed") is not True:
        raise QualifyRefused("QP_1_NOT_MET", field="passed")

    input_hashes = doc.get("input_hashes") if isinstance(doc.get("input_hashes"), Mapping) else {}
    verdict_dataset = input_hashes.get("dataset_sha256") or doc.get("dataset_sha256")
    verdict_params = input_hashes.get("params_sha256") or doc.get("params_sha256")
    verdict_criteria = verdict_obj.get("criteria_sha256") or doc.get("criteria_sha256")
    dividend = doc.get("dividend") if isinstance(doc.get("dividend"), Mapping) else {}
    verdict_dividend = dividend.get("events_sha256") or doc.get("dividend_events_sha256")

    # Reject synthetic / testkit datasets explicitly and enforce 59-09 real dataset manifest match.
    if doc.get("is_testkit") is True or verdict_obj.get("is_testkit") is True:
        raise QualifyRefused("QP_1_NOT_MET", field="dataset_sha256")
    if "testkit" in str(doc.get("dataset_kind", "")).casefold():
        raise QualifyRefused("QP_1_NOT_MET", field="dataset_sha256")

    expected_dataset = block.get("real_dataset_sha256") or meta.get("dataset_sha256")
    if not _is_hex64(verdict_dataset) or not _is_hex64(expected_dataset) or verdict_dataset != expected_dataset:
        raise QualifyRefused("QP_1_NOT_MET", field="dataset_sha256")
    if meta.get("dataset_sha256") and verdict_dataset != meta.get("dataset_sha256"):
        raise QualifyRefused("QP_1_NOT_MET", field="dataset_sha256")

    if "dataset_manifest" in block:
        manifest_ref = block["dataset_manifest"]
        if not isinstance(manifest_ref, Mapping):
            raise QualifyRefused("QP_1_NOT_MET", field="dataset_manifest")
        _, manifest_bytes, _ = _read_hashed_file(manifest_ref, base_dirs, qp_code="QP_1_NOT_MET", prefix="QP-1.dataset_manifest")
        try:
            ds_manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise QualifyRefused("QP_1_NOT_MET", field="dataset_manifest") from exc
        if not isinstance(ds_manifest, Mapping) or ds_manifest.get("is_testkit") is True:
            raise QualifyRefused("QP_1_NOT_MET", field="dataset_sha256")
        if "testkit" in str(ds_manifest.get("source", "")).casefold() or "testkit" in str(ds_manifest.get("kind", "")).casefold():
            raise QualifyRefused("QP_1_NOT_MET", field="dataset_sha256")
        if ds_manifest.get("dataset_sha256") != verdict_dataset:
            raise QualifyRefused("QP_1_NOT_MET", field="dataset_sha256")

    expected_params = block.get("params_sha256") or meta.get("params_sha256")
    if not _is_hex64(verdict_params) or not _is_hex64(expected_params) or verdict_params != expected_params:
        raise QualifyRefused("QP_1_NOT_MET", field="params_sha256")
    if meta.get("params_sha256") and verdict_params != meta.get("params_sha256"):
        raise QualifyRefused("QP_1_NOT_MET", field="params_sha256")

    confirmed_d19 = block.get("d19_criteria_sha256") or block.get("criteria_sha256")
    if not _is_hex64(verdict_criteria) or not _is_hex64(confirmed_d19) or verdict_criteria != confirmed_d19:
        raise QualifyRefused("QP_1_NOT_MET", field="criteria_sha256")

    confirmed_d20 = block.get("d20_dividend_events_sha256") or block.get("dividend_events_sha256")
    if not _is_hex64(verdict_dividend) or not _is_hex64(confirmed_d20) or verdict_dividend != confirmed_d20:
        raise QualifyRefused("QP_1_NOT_MET", field="dividend_events_sha256")

    return str(verdict_params), str(verdict_dataset)


def _check_qp2b(
    block: Mapping[str, Any],
    base_dirs: Sequence[Path],
    *,
    running_identity_fn: Callable[[], tuple[str, str]],
    code_commit: str | None = None,
    repo_root: Path | None = None,
    commit_file_fn: Callable[[str, str], bytes | None] | None = None,
) -> tuple[int, str, str, str, str, _cas_class.ProcedureLog]:
    version = block.get("procedure_version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise QualifyRefused("QP_2B_NOT_MET", field="procedure_version")

    proc_ref = block.get("procedure_log") or block
    _, proc_bytes, _ = _read_hashed_file(proc_ref, base_dirs, qp_code="QP_2B_NOT_MET", prefix="QP-2b.procedure_log")
    try:
        raw_log = load_strict_json(proc_bytes.decode("utf-8"), ScheduleError, "nse_cas_procedure.json")
        log = _cas_class.parse_procedure_log(raw_log)
    except (UnicodeDecodeError, ScheduleError) as exc:
        raise QualifyRefused("QP_2B_NOT_MET", field="procedure_log") from exc

    entry = _cas_class.approved_entry(log, version)
    if entry is None:
        raise QualifyRefused("QP_2B_NOT_MET", field="procedure_version")
    if not _nonempty_text(entry.approval_line) or not _is_iso_date(entry.approval_date):
        raise QualifyRefused("QP_2B_NOT_MET", field="operator_approval")

    if _is_hex40(code_commit) and (commit_file_fn is not None or repo_root is not None):
        commit_proc_bytes = (
            commit_file_fn(str(code_commit), "backend/costs/schedules/nse_cas_procedure.json")
            if commit_file_fn is not None
            else _loose_commit_file(repo_root, str(code_commit), "backend/costs/schedules/nse_cas_procedure.json")  # type: ignore[arg-type]
        )
        if commit_proc_bytes is None:
            raise QualifyRefused("QP_2B_NOT_MET", field="procedure_log_at_commit")
        try:
            commit_raw_log = load_strict_json(commit_proc_bytes.decode("utf-8"), ScheduleError, "nse_cas_procedure.json")
            commit_log = _cas_class.parse_procedure_log(commit_raw_log)
        except (UnicodeDecodeError, ScheduleError) as exc:
            raise QualifyRefused("QP_2B_NOT_MET", field="procedure_log_at_commit") from exc
        commit_entry = _cas_class.approved_entry(commit_log, version)
        if commit_entry is None:
            raise QualifyRefused("QP_2B_NOT_MET", field="procedure_log_at_commit")
        if commit_entry.spec_sha256 != entry.spec_sha256:
            raise QualifyRefused("procedure_spec_mismatch", field="spec_sha256")
        if commit_entry.impl_sha256 != entry.impl_sha256:
            raise QualifyRefused("procedure_impl_mismatch", field="impl_sha256")
        if commit_entry.u24_status != _cas_class.U24_VERIFIED or not _is_hex64(commit_entry.u24_evidence_ref):
            raise QualifyRefused("QP_2B_NOT_MET", field="u24_status")

    reg_spec = block.get("spec_sha256")
    reg_impl = block.get("impl_sha256")
    if not _is_hex64(reg_spec):
        raise QualifyRefused("procedure_spec_mismatch", field="spec_sha256")
    if not _is_hex64(reg_impl):
        raise QualifyRefused("procedure_impl_mismatch", field="impl_sha256")

    running_spec, running_impl = running_identity_fn()
    if reg_spec != entry.spec_sha256 or reg_spec != running_spec or entry.spec_sha256 != running_spec:
        raise QualifyRefused("procedure_spec_mismatch", field="spec_sha256")
    if reg_impl != entry.impl_sha256 or reg_impl != running_impl or entry.impl_sha256 != running_impl:
        raise QualifyRefused("procedure_impl_mismatch", field="impl_sha256")

    if entry.u24_status != _cas_class.U24_VERIFIED:
        raise QualifyRefused("QP_2B_NOT_MET", field="u24_status")
    if not _is_hex64(entry.u24_evidence_ref):
        raise QualifyRefused("QP_2B_NOT_MET", field="u24_evidence_ref")
    if block.get("u24_status") is not None and block.get("u24_status") != _cas_class.U24_VERIFIED:
        raise QualifyRefused("QP_2B_NOT_MET", field="u24_status")
    if block.get("u24_evidence_ref") is not None and block.get("u24_evidence_ref") != entry.u24_evidence_ref:
        raise QualifyRefused("QP_2B_NOT_MET", field="u24_evidence_ref")

    return version, entry.spec_sha256, entry.impl_sha256, entry.u24_status, str(entry.u24_evidence_ref), log


def _strip_atx_closing_hashes(raw: str) -> str:
    return re.sub(r"(?:^|[ \t]+)#+$", "", raw.strip()).strip()


def _extract_headings(probe_text: str) -> list[tuple[str, int, int]]:
    lines = probe_text.splitlines()
    headings: list[tuple[str, int, int]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        atx = _ATX_HEADING_RE.match(line)
        if atx is not None:
            title = _strip_atx_closing_hashes(atx.group(1) or "")
            headings.append((title, i, i + 1))
            i += 1
            continue
        indented_atx = _INDENTED_ATX_RE.match(line)
        if indented_atx is not None:
            title = _strip_atx_closing_hashes(indented_atx.group(1) or "")
            if _PRE_CLOSE_HEADING_RE.search(title) or _POST_CLOSE_HEADING_RE.search(title):
                headings.append((title, i, i + 1))
            i += 1
            continue
        if (
            i + 1 < len(lines)
            and _SETEXT_TEXT_RE.match(line) is not None
            and _SETEXT_UNDERLINE_RE.match(lines[i + 1]) is not None
        ):
            headings.append((line.strip(), i, i + 2))
            i += 2
            continue
        i += 1
    return headings


def _probe_sections(probe_text: str) -> tuple[str, str]:
    lines = probe_text.splitlines()
    headings = _extract_headings(probe_text)
    pre_indices: list[int] = []
    post_indices: list[int] = []
    for idx, (heading, _start, _end) in enumerate(headings):
        is_pre = bool(_PRE_CLOSE_HEADING_RE.search(heading))
        is_post = bool(_POST_CLOSE_HEADING_RE.search(heading))
        if is_pre and is_post:
            raise QualifyRefused("QP_2_NOT_MET", field="ambiguous_heading")
        if is_pre:
            pre_indices.append(idx)
        elif is_post:
            post_indices.append(idx)
    if len(pre_indices) != 1:
        raise QualifyRefused("QP_2_NOT_MET", field="pre_close")
    if len(post_indices) != 1:
        raise QualifyRefused("QP_2_NOT_MET", field="post_close")

    def _slice(idx: int) -> str:
        start = headings[idx][2]
        end = headings[idx + 1][1] if idx + 1 < len(headings) else len(lines)
        return "\n".join(lines[start:end])

    pre_sec = _slice(pre_indices[0])
    post_sec = _slice(post_indices[0])
    if not pre_sec.strip():
        raise QualifyRefused("QP_2_NOT_MET", field="pre_close")
    if not post_sec.strip():
        raise QualifyRefused("QP_2_NOT_MET", field="post_close")
    return pre_sec, post_sec


def _validate_probe_results(text: str, *, field_missing: str) -> None:
    results = _RESULT_LINE.findall(text)
    if not results:
        raise QualifyRefused("QP_2_NOT_MET", field=field_missing)
    for res in results:
        if "FAIL" in res.upper() or "PASS" not in res.upper():
            raise QualifyRefused("QP_2_NOT_MET", field="result")


def _validate_probe_calls(lines: Sequence[str], *, field_missing: str) -> None:
    call_lines = [line for line in lines if line.lstrip().startswith(("answer ", "symbol "))]
    if not call_lines:
        raise QualifyRefused("QP_2_NOT_MET", field=field_missing)
    for line in call_lines:
        if "sha256 verified" not in line:
            raise QualifyRefused("QP_2_NOT_MET", field="sha256_verified")
        if line.lstrip().startswith("answer "):
            # S-8 is the holiday check (empty=true allowed, 0 rows expected). All other trading-date bar steps need rows > 0.
            parts = line.split()
            step = parts[1] if len(parts) > 1 else ""
            kind = parts[2] if len(parts) > 2 else ""
            if kind in ("intraday", "daily") and step != "S-8":
                row_m = _ROWS_LINE.search(line)
                if row_m is None or row_m.group(1) == "unknown" or int(row_m.group(1)) <= 0:
                    raise QualifyRefused("QP_2_NOT_MET", field="row_count")


def _check_qp2(
    block: Mapping[str, Any],
    base_dirs: Sequence[Path],
    *,
    procedure_log: _cas_class.ProcedureLog,
    repo_root: Path | None,
    route_checker: Callable[[str], bool] | None,
    commit_file_fn: Callable[[str, str], bytes | None] | None,
) -> tuple[str, str, str | None]:
    design_ref = block.get("design")
    probe_ref = block.get("probe")
    schedule_ref = block.get("schedule")
    if not isinstance(design_ref, Mapping):
        raise QualifyRefused("QP_2_NOT_MET", field="design")
    if not isinstance(probe_ref, Mapping):
        raise QualifyRefused("QP_2_NOT_MET", field="probe")
    if not isinstance(schedule_ref, Mapping):
        raise QualifyRefused("QP_2_NOT_MET", field="schedule")

    _, design_bytes, _ = _read_hashed_file(design_ref, base_dirs, qp_code="QP_2_NOT_MET", prefix="QP-2.design")
    design_text = design_bytes.decode("utf-8", errors="replace")
    answered_match = re.search(r"(?is)\bANSWERED\b.*?\b(\d{4}-\d{2}-\d{2})\b", design_text)
    if answered_match is None or not _is_iso_date(answered_match.group(1)):
        raise QualifyRefused("QP_2_NOT_MET", field="design_answered_approval")

    _, sched_bytes, _ = _read_hashed_file(schedule_ref, base_dirs, qp_code="QP_2_NOT_MET", prefix="QP-2.schedule")
    try:
        schedule = parse_intraday_scenarios(sched_bytes.decode("utf-8"), "intraday_scenarios.json")
    except (UnicodeDecodeError, ScheduleError) as exc:
        raise QualifyRefused("QP_2_NOT_MET", field="schedule") from exc
    if schedule.lower_bound_status != "final":
        raise QualifyRefused("QP_2_NOT_MET", field="lower_bound_status")
    if schedule.cas_band.lower is None or schedule.non_cas_band.lower is None:
        raise QualifyRefused("QP_2_NOT_MET", field="lower_bound_status")
    if schedule_ref.get("version") is not None and schedule_ref.get("version") != schedule.version:
        raise QualifyRefused("QP_2_NOT_MET", field="schedule_version")

    _, probe_bytes, _ = _read_hashed_file(probe_ref, base_dirs, qp_code="QP_2_NOT_MET", prefix="QP-2.probe")
    probe_text = probe_bytes.decode("utf-8", errors="replace")
    pre_sec, post_sec = _probe_sections(probe_text)
    if not pre_sec.strip():
        raise QualifyRefused("QP_2_NOT_MET", field="pre_close")
    if not post_sec.strip():
        raise QualifyRefused("QP_2_NOT_MET", field="post_close")

    for section_name, section_text in (("pre_close", pre_sec), ("post_close", post_sec)):
        _validate_probe_results(section_text, field_missing=section_name)
        _validate_probe_calls(section_text.splitlines(), field_missing=section_name)

    _validate_probe_results(probe_text, field_missing="result")
    _validate_probe_calls(probe_text.splitlines(), field_missing="probe_calls")

    ratio_lines = [line for line in probe_text.splitlines() if _RATIO_LINE.search(line)]
    if not ratio_lines:
        raise QualifyRefused("QP_2_NOT_MET", field="volume_ratio")
    for line in ratio_lines:
        ratio_m = _RATIO_LINE.search(line)
        assert ratio_m is not None
        raw_ratio = ratio_m.group(1)
        if raw_ratio.lower() == "none":
            raise QualifyRefused("QP_2_NOT_MET", field="volume_ratio")
        try:
            ratio = Decimal(raw_ratio)
        except InvalidOperation as exc:
            raise QualifyRefused("QP_2_NOT_MET", field="volume_ratio") from exc
        if ratio <= 0 or ratio > R15_UPPER_BOUND:
            raise QualifyRefused("QP_2_NOT_MET", field="volume_ratio")
        cas_m = re.search(r"\bclass\s+(cas|non_cas)\b", line)
        if cas_m:
            cas_cls = cas_m.group(1)
            band = schedule.band_for(cas_cls)
            if band.lower is not None and ratio < band.lower:
                raise QualifyRefused("QP_2_NOT_MET", field="volume_ratio")
            pv_m = re.search(r"\bprocedure_version\s+(\d+)\b", line)
            if pv_m is None:
                raise QualifyRefused("QP_2_NOT_MET", field="u24_status")
            pv_entry = _cas_class.approved_entry(procedure_log, int(pv_m.group(1)))
            if pv_entry is None or pv_entry.u24_status != _cas_class.U24_VERIFIED:
                raise QualifyRefused("QP_2_NOT_MET", field="u24_status")
            u24_m = re.search(r"\bu24_status\s+(\S+)", line)
            if u24_m is not None and u24_m.group(1) != _cas_class.U24_VERIFIED:
                raise QualifyRefused("QP_2_NOT_MET", field="u24_status")

    deploy_commit = block.get("deploy_commit")
    if not _is_hex40(deploy_commit):
        raise QualifyRefused("QP_2_NOT_MET", field="deploy_commit")
    if route_checker is not None:
        if not route_checker(str(deploy_commit)):
            raise QualifyRefused("QP_2_NOT_MET", field="deploy_commit")
    else:
        app_bytes = None
        if commit_file_fn is not None:
            app_bytes = commit_file_fn(str(deploy_commit), "gateway/vm/gateway_vm/app.py")
        elif repo_root is not None:
            app_bytes = _loose_commit_file(repo_root, str(deploy_commit), "gateway/vm/gateway_vm/app.py")
        if app_bytes is None or b"/v1/bars/intraday" not in app_bytes:
            raise QualifyRefused("QP_2_NOT_MET", field="deploy_commit")

    return schedule.version, schedule.schedule_hash, str(deploy_commit)


def _check_qp3(
    block: Mapping[str, Any],
    base_dirs: Sequence[Path],
    *,
    code_commit: str | None,
    repo_root: Path | None,
    ancestor_checker: Callable[[str, str], bool] | None,
) -> None:
    ver_ref = block.get("verification") or block
    _, ver_bytes, _ = _read_hashed_file(ver_ref, base_dirs, qp_code="QP_3_NOT_MET", prefix="QP-3.verification")
    ver_text = ver_bytes.decode("utf-8", errors="replace")
    fm = _parse_frontmatter(ver_text)
    if fm.get("status") != "passed":
        raise QualifyRefused("QP_3_NOT_MET", field="status")

    found_bps: dict[str, str] = {}
    for line in ver_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) < 2:
            continue
        bp_cell = cells[0].strip("` ")
        if bp_cell in EXPECTED_64_02_BREAK_PROOFS:
            found_bps[bp_cell] = cells[-1].casefold()
    for expected in EXPECTED_64_02_BREAK_PROOFS:
        result = found_bps.get(expected)
        if result is None or "red" not in result or "restored" not in result or "fail" in result:
            raise QualifyRefused("QP_3_NOT_MET", field=f"break_proof_{expected}")

    merge_commit = block.get("merge_commit_64_02") or block.get("merge_commit")
    if not _is_hex40(merge_commit):
        raise QualifyRefused("QP_3_NOT_MET", field="merge_commit_64_02")
    if not _is_hex40(code_commit):
        raise QualifyRefused("QP_3_NOT_MET", field="code_commit")
    if ancestor_checker is not None:
        if not ancestor_checker(str(merge_commit), str(code_commit)):
            raise QualifyRefused("QP_3_NOT_MET", field="merge_commit_64_02")
    elif repo_root is not None:
        res = _loose_is_ancestor(repo_root, str(merge_commit), str(code_commit))
        if res is not True:
            raise QualifyRefused("QP_3_NOT_MET", field="merge_commit_64_02")
    else:
        raise QualifyRefused("QP_3_NOT_MET", field="merge_commit_64_02")


def _check_doc_passed(ref: Mapping[str, Any], base_dirs: Sequence[Path], *, qp_code: str, field_name: str, allowed: Sequence[str]) -> None:
    _, raw, _ = _read_hashed_file(ref, base_dirs, qp_code=qp_code, prefix=field_name)
    text = raw.decode("utf-8", errors="replace")
    fm = _parse_frontmatter(text)
    status = fm.get("status")
    if isinstance(status, str) and status.strip().lower() in allowed:
        return
    status_line = re.search(r"(?im)^status:\s*(\S+)", text)
    if status_line and status_line.group(1).strip().lower() in allowed:
        return
    raise QualifyRefused(qp_code, field=f"{field_name}.status")


def _check_qp4(block: Mapping[str, Any], base_dirs: Sequence[Path]) -> None:
    for key in ("doc_63_05", "doc_63_06", "doc_61_stage3"):
        ref = block.get(key)
        if not isinstance(ref, Mapping):
            raise QualifyRefused("QP_4_NOT_MET", field=key)
        _check_doc_passed(ref, base_dirs, qp_code="QP_4_NOT_MET", field_name=key, allowed=("passed", "complete"))

    orders_ref = block.get("orders_check")
    if not isinstance(orders_ref, Mapping):
        raise QualifyRefused("QP_4_NOT_MET", field="orders_check")
    _, raw, _ = _read_hashed_file(orders_ref, base_dirs, qp_code="QP_4_NOT_MET", prefix="QP-4.orders_check")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise QualifyRefused("QP_4_NOT_MET", field="orders_check") from exc
    if not isinstance(payload, Mapping) or payload.get("kill") != "blocked":
        raise QualifyRefused("QP_4_NOT_MET", field="kill")
    if payload.get("halted") is True or payload.get("account_mismatch") is True:
        raise QualifyRefused("QP_4_NOT_MET", field="orders_check")


def _check_qp5(block: Mapping[str, Any], base_dirs: Sequence[Path], *, code_commit: str | None) -> None:
    for key in ("ver_64_07", "ver_64_03", "ver_64_04"):
        ref = block.get(key)
        if not isinstance(ref, Mapping):
            raise QualifyRefused("QP_5_NOT_MET", field=key)
        _check_doc_passed(ref, base_dirs, qp_code="QP_5_NOT_MET", field_name=key, allowed=("passed",))

    ex_ref = block.get("d09_exercise")
    if not isinstance(ex_ref, Mapping):
        raise QualifyRefused("QP_5_NOT_MET", field="d09_exercise")
    _, ex_bytes, _ = _read_hashed_file(ex_ref, base_dirs, qp_code="QP_5_NOT_MET", prefix="QP-5.d09_exercise")
    try:
        ex_doc = json.loads(ex_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise QualifyRefused("QP_5_NOT_MET", field="d09_exercise") from exc
    if not isinstance(ex_doc, Mapping):
        raise QualifyRefused("QP_5_NOT_MET", field="d09_exercise")
    failed = ex_doc.get("failed")
    passed = ex_doc.get("passed")
    if isinstance(failed, bool) or not isinstance(failed, int) or failed != 0:
        raise QualifyRefused("QP_5_NOT_MET", field="d09_exercise.failed")
    if isinstance(passed, bool) or not isinstance(passed, int) or passed < 1:
        raise QualifyRefused("QP_5_NOT_MET", field="d09_exercise.passed")
    if code_commit is not None and ex_doc.get("head") != code_commit:
        raise QualifyRefused("QP_5_NOT_MET", field="d09_exercise.head")

    log_ref = block.get("plumbing_log")
    if not isinstance(log_ref, Mapping):
        raise QualifyRefused("QP_5_NOT_MET", field="plumbing_log")
    _, log_bytes, _ = _read_hashed_file(log_ref, base_dirs, qp_code="QP_5_NOT_MET", prefix="QP-5.plumbing_log")
    log_text = log_bytes.decode("utf-8", errors="replace")
    headers = list(_SESSION_HEAD.finditer(log_text))
    valid_sessions = 0
    for idx, match in enumerate(headers):
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(log_text)
        section = log_text[match.end() : end]
        day_token = match.group(2).strip().strip("`")
        if not _is_iso_date(day_token):
            raise QualifyRefused("QP_5_NOT_MET", field="plumbing_log.session_date")
        if re.search(r"\bFAIL\b", section) or not re.search(r"\bPASS\b", section):
            raise QualifyRefused("QP_5_NOT_MET", field="plumbing_log.status")
        order_m = re.search(r"order book count:\s*`?(\d+)`?", section, re.IGNORECASE)
        trade_m = re.search(r"trade book count:\s*`?(\d+)`?", section, re.IGNORECASE)
        if order_m is None or int(order_m.group(1)) != 0 or trade_m is None or int(trade_m.group(1)) != 0:
            raise QualifyRefused("QP_5_NOT_MET", field="plumbing_log.book_counts")
        att_m = re.search(r"Attestation:\s*(.+)", section, re.IGNORECASE)
        if att_m is None or not _nonempty_text(att_m.group(1).strip().strip('"').strip("'")):
            raise QualifyRefused("QP_5_NOT_MET", field="plumbing_log.attestation")
        valid_sessions += 1
    if valid_sessions < 3:
        raise QualifyRefused("QP_5_NOT_MET", field="plumbing_log.sessions")


def _check_qp6(block: Mapping[str, Any], meta: Mapping[str, Any]) -> tuple[str, str, str, str]:
    sig = block.get("operator_signature") if isinstance(block.get("operator_signature"), Mapping) else block
    sig_line = _nonempty_text(sig.get("line") if isinstance(sig, Mapping) else None)
    sig_date = sig.get("date") if isinstance(sig, Mapping) else None
    if sig_line is None:
        raise QualifyRefused("QP_6_NOT_MET", field="operator_signature.line")
    if not _is_iso_date(sig_date):
        raise QualifyRefused("QP_6_NOT_MET", field="operator_signature.date")

    sizing_note = _nonempty_text(block.get("sizing_note") or meta.get("sizing_note"))
    if sizing_note is None:
        raise QualifyRefused("sizing_note_missing", field="sizing_note")
    folded = sizing_note.casefold()
    if "62" not in folded or "limit" not in folded or ("never larger" not in folded and "capped" not in folded):
        raise QualifyRefused("sizing_note_missing", field="sizing_note")

    coverage_rule = _nonempty_text(block.get("coverage_rule") or meta.get("coverage_rule"))
    if coverage_rule is None:
        raise QualifyRefused("QP_6_NOT_MET", field="coverage_rule")

    return sig_line, _date_str(sig_date), sizing_note, coverage_rule


def _check_qp7(
    block: Mapping[str, Any],
    base_dirs: Sequence[Path],
    *,
    code_commit: str | None,
    repo_root: Path | None,
    commit_file_fn: Callable[[str, str], bytes | None] | None,
) -> None:
    sp_ref = block.get("safety_paths")
    if not isinstance(sp_ref, Mapping):
        raise QualifyRefused("QP_7_NOT_MET", field="safety_paths")
    _, sp_bytes, _ = _read_hashed_file(sp_ref, base_dirs, qp_code="QP_7_NOT_MET", prefix="QP-7.safety_paths")
    sp_lines = [
        line.strip() for line in sp_bytes.decode("utf-8", errors="replace").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if "backend/shadow_india/*" not in sp_lines:
        raise QualifyRefused("QP_7_NOT_MET", field="safety_paths")

    if not _is_hex40(code_commit):
        raise QualifyRefused("QP_7_NOT_MET", field="code_commit")
    commit_sp = None
    if commit_file_fn is not None:
        commit_sp = commit_file_fn(str(code_commit), ".github/safety-paths.txt")
    elif repo_root is not None:
        commit_sp = _loose_commit_file(repo_root, str(code_commit), ".github/safety-paths.txt")
    if commit_sp is None:
        raise QualifyRefused("QP_7_NOT_MET", field="safety_paths_at_commit")
    commit_lines = [
        line.strip() for line in commit_sp.decode("utf-8", errors="replace").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if "backend/shadow_india/*" not in commit_lines:
        raise QualifyRefused("QP_7_NOT_MET", field="safety_paths_at_commit")

    pr_61_14 = block.get("pr_61_14") if isinstance(block.get("pr_61_14"), Mapping) else block
    if isinstance(pr_61_14, Mapping) and "path" in pr_61_14 and "sha256" in pr_61_14:
        _, pr_bytes, _ = _read_hashed_file(pr_61_14, base_dirs, qp_code="QP_7_NOT_MET", prefix="QP-7.pr_61_14")
        pr_text = pr_bytes.decode("utf-8", errors="replace")
        fm = _parse_frontmatter(pr_text)
        status = str(fm.get("status") or pr_61_14.get("status") or "").strip().lower()
    else:
        status = str((pr_61_14 or {}).get("status") or "").strip().lower()
    # D-26: 61-14 must be merged; no OI-18 or open-acceptance waiver path exists.
    if status != "merged":
        raise QualifyRefused("QP_7_NOT_MET", field="pr_61_14_status")


def verify_registration(
    registration_path: Path,
    *,
    expected_sha256: str | None = None,
    repo_root: Path | None = None,
    running_identity_fn: Callable[[], tuple[str, str]] | None = None,
    ancestor_checker: Callable[[str, str], bool] | None = None,
    route_checker: Callable[[str], bool] | None = None,
    commit_file_fn: Callable[[str, str], bytes | None] | None = None,
) -> VerifiedRegistration:
    """Read-only verification of ``64-COVERAGE-REGISTRATION.md`` and every QP evidence file."""

    path = Path(registration_path)
    try:
        reg_bytes = path.read_bytes()
    except OSError as exc:
        raise QualifyRefused("registration_unreadable", field="registration_path") from exc
    reg_sha = _sha256_bytes(reg_bytes)
    if expected_sha256 is not None and reg_sha != expected_sha256:
        raise QualifyRefused("registration_hash_mismatch", field="registration_sha256")
    try:
        reg_text = reg_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise QualifyRefused("registration_invalid", field="encoding") from exc

    meta, blocks = _parse_registration_markdown(reg_text)
    base_dirs = tuple(dict.fromkeys(p for p in (path.resolve().parent, repo_root.resolve() if repo_root else None) if p is not None))

    required_qps = ("QP-1", "QP-2", "QP-2b", "QP-3", "QP-4", "QP-5", "QP-6", "QP-7")
    for qp in required_qps:
        if qp not in blocks:
            raise QualifyRefused(f"{qp.replace('-', '_').upper()}_NOT_MET", field=qp)

    qp_hashes: dict[str, str] = {}
    for qp in required_qps:
        for ref_name, ref_map in _collect_evidence_refs(blocks[qp], qp):
            if "path" in ref_map and "sha256" in ref_map:
                _, _, actual = _read_hashed_file(ref_map, base_dirs, qp_code=f"{qp.replace('-', '_').upper()}_NOT_MET", prefix=ref_name)
                qp_hashes[ref_name] = actual

    code_commit = meta.get("code_commit")
    if not _is_hex40(code_commit):
        raise QualifyRefused("registration_invalid", field="code_commit")

    # QP-1
    qp1 = blocks["QP-1"]
    verdict_ref = qp1.get("holdout_verdict") or qp1
    if not isinstance(verdict_ref, Mapping) or "path" not in verdict_ref:
        raise QualifyRefused("QP_1_NOT_MET", field="holdout_verdict")
    _, qp1_raw, _ = _read_hashed_file(verdict_ref, base_dirs, qp_code="QP_1_NOT_MET", prefix="QP-1")
    params_sha, dataset_sha = _check_qp1(qp1, qp1_raw, meta=meta, base_dirs=base_dirs)

    # QP-2b (D-34)
    proc_version, spec_sha, impl_sha, u24_status, u24_ref, proc_log = _check_qp2b(
        blocks["QP-2b"],
        base_dirs,
        running_identity_fn=running_identity_fn or _cas_snapshots.running_identity,
        code_commit=code_commit,
        repo_root=repo_root,
        commit_file_fn=commit_file_fn,
    )

    # QP-2 (D-12, R-15)
    schedule_version, schedule_sha, deploy_commit = _check_qp2(
        blocks["QP-2"],
        base_dirs,
        procedure_log=proc_log,
        repo_root=repo_root,
        route_checker=route_checker,
        commit_file_fn=commit_file_fn,
    )

    # QP-3 (64-02 verification + 36 break-proofs + ancestry)
    _check_qp3(
        blocks["QP-3"],
        base_dirs,
        code_commit=code_commit,
        repo_root=repo_root,
        ancestor_checker=ancestor_checker,
    )

    # QP-4 (63-05/63-06/61 + orders-check kill blocked)
    _check_qp4(blocks["QP-4"], base_dirs)

    # QP-5 (64-07/64-03/64-04 + D-09 + 3 plumbing sessions)
    _check_qp5(blocks["QP-5"], base_dirs, code_commit=code_commit)

    # QP-6 (operator signature + D-35 sizing note + coverage rule)
    sig_line, sig_date, sizing_note, coverage_rule = _check_qp6(blocks["QP-6"], meta)

    # QP-7 (safety-paths + 61-14 merged)
    _check_qp7(
        blocks["QP-7"],
        base_dirs,
        code_commit=code_commit,
        repo_root=repo_root,
        commit_file_fn=commit_file_fn,
    )

    universe_sha = meta.get("universe_sha256")
    if universe_sha is not None and not _is_hex64(universe_sha):
        raise QualifyRefused("registration_invalid", field="universe_sha256")

    raw_resolved = meta.get("resolved_aborts") or {}
    if not isinstance(raw_resolved, Mapping):
        raise QualifyRefused("registration_invalid", field="resolved_aborts")
    resolved_aborts: dict[str, str] = {}
    for k, v in raw_resolved.items():
        if isinstance(k, str) and isinstance(v, str) and v.strip():
            resolved_aborts[k] = v.strip()

    return VerifiedRegistration(
        registration_sha256=reg_sha,
        params_sha256=params_sha,
        dataset_sha256=dataset_sha,
        universe_sha256=universe_sha,
        schedule_version=schedule_version,
        schedule_sha256=schedule_sha,
        cas_procedure_version=proc_version,
        spec_sha256=spec_sha,
        impl_sha256=impl_sha,
        u24_status=u24_status,
        u24_evidence_ref=u24_ref,
        sizing_note=sizing_note,
        coverage_rule=coverage_rule,
        code_commit=code_commit,
        deploy_commit=deploy_commit,
        operator_signature_line=sig_line,
        operator_signature_date=sig_date,
        resolved_aborts=resolved_aborts,
        qp_hashes=qp_hashes,
        blocks=blocks,
    )


# --- simulation identity & unresolved abort checks ---------------------------------------------------


def check_simulation_ledger_identity(ledger_path: Path, run_id: str) -> Decimal:
    """Read-only SQLite check of simulation marker, ``sim-<run_id>`` account, empty ``paper_budgets``."""

    if not ledger_path.is_file():
        raise QualifyRefused("simulation_ledger_missing", field="ledger_path")
    uri = f"file:{ledger_path.resolve()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise QualifyRefused("simulation_identity_invalid", field="ledger_path") from exc
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall()
        }
        if not set(_SIM_TABLES) <= tables:
            raise QualifyRefused("simulation_identity_invalid", field="simulation_marker")
        marker = conn.execute(
            "SELECT run_id, workspace, venue, account_id, currency FROM simulation_account WHERE singleton = 1"
        ).fetchone()
        if marker is None:
            raise QualifyRefused("simulation_identity_invalid", field="simulation_marker")
        expected_account = f"sim-{run_id}"
        account_id = str(marker["account_id"])
        if (
            str(marker["run_id"]) != run_id
            or str(marker["workspace"]) != "india"
            or str(marker["venue"]) != "breeze_relay"
            or str(marker["currency"]) != "INR"
            or not account_id.startswith("sim-")
            or account_id != expected_account
        ):
            raise QualifyRefused("simulation_identity_invalid", field="account_id")
        if "paper_budgets" in tables and conn.execute("SELECT 1 FROM paper_budgets LIMIT 1").fetchone() is not None:
            raise QualifyRefused("simulation_identity_invalid", field="paper_budgets")
        if "reconciliation_evidence" in tables and conn.execute("SELECT 1 FROM reconciliation_evidence LIMIT 1").fetchone() is not None:
            raise QualifyRefused("simulation_identity_invalid", field="reconciliation_evidence")
        cash = conn.execute(
            "SELECT workspace, account, currency, seed FROM simulated_cash WHERE singleton = 1"
        ).fetchone()
        if cash is None or str(cash["workspace"]) != "india" or str(cash["account"]) != expected_account or str(cash["currency"]) != "INR":
            raise QualifyRefused("simulation_identity_invalid", field="simulated_cash")
        try:
            seed = Decimal(str(cash["seed"]))
        except InvalidOperation as exc:
            raise QualifyRefused("simulation_identity_invalid", field="simulated_cash") from exc
        if not seed.is_finite() or seed <= 0:
            raise QualifyRefused("simulation_identity_invalid", field="simulated_cash")
        return seed
    except sqlite3.Error as exc:
        raise QualifyRefused("simulation_identity_invalid", field="ledger_path") from exc
    finally:
        conn.close()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _cleanup_stale_staging_dirs(root_path: Path, run_id: str) -> None:
    prefix = f".staging-{run_id}-"
    if not root_path.is_dir():
        return
    for child in sorted(root_path.iterdir()):
        if not child.is_dir() or not child.name.startswith(prefix):
            continue
        rest = child.name[len(prefix) :]
        parts = rest.split("-", 1)
        if not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if _pid_alive(pid):
            continue
        shutil.rmtree(child, ignore_errors=True)


def _create_staging_parent(root_path: Path, run_id: str) -> Path:
    pid = os.getpid()
    seq = 0
    while True:
        candidate = root_path / f".staging-{run_id}-{pid}-{seq}"
        try:
            os.mkdir(candidate, DIR_MODE)
            os.chmod(candidate, DIR_MODE)
            return candidate
        except FileExistsError:
            seq += 1


def check_no_unresolved_aborts(root: Path, resolved_aborts: Mapping[str, str] | None = None) -> None:
    """OI-8 / D-19: refuse a new qualifying run when an earlier run under ``root`` holds an unresolved abort."""

    resolved = dict(resolved_aborts or {})
    if not root.is_dir():
        return
    for child in sorted(root.iterdir()):
        if child.name.startswith(".") or not child.is_dir() or not (child / "manifest.json").exists():
            continue
        aborted = (child / "abort.json").exists() or any(
            p.name.startswith("evidence.anchor.aborted.") for p in child.iterdir()
        )
        if not aborted:
            try:
                records = read_records(root, child.name)
                has_owed_mutation_abort = any(
                    r.get("kind") == "mutation_check" and bool(r.get("abort_text"))
                    for r in records
                )
                aborted = policy.state_from_records(records).aborted or has_owed_mutation_abort
            except EvidenceError:
                aborted = True
        if aborted and not resolved.get(child.name):
            raise QualifyRefused("earlier_unresolved_abort", field=child.name)


def start_run(
    root: Path,
    *,
    run_id: str,
    session_date: date,
    registration_path: Path,
    hashes: Mapping[str, str],
    audit_base_seq: int = 0,
    audit_base_sha256: str = GENESIS,
    window_start: date,
    build_commit: str,
    orders_sha256: Mapping[str, str],
    build_digest: str,
    mint_limits_sha256: str,
    run_class: str = RUN_CLASS_QUALIFYING,
    expected_registration_sha256: str | None = None,
    requested_cas_procedure_version: int | None = None,
    ledger_path: Path | None = None,
    repo_root: Path | None = None,
    running_identity_fn: Callable[[], tuple[str, str]] | None = None,
    ancestor_checker: Callable[[str, str], bool] | None = None,
    route_checker: Callable[[str], bool] | None = None,
    commit_file_fn: Callable[[str, str], bytes | None] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    forbidden: Sequence[str] = (),
) -> tuple[EvidenceStore, VerifiedRegistration]:
    """Verify QPs, check run/abort/sim preconditions, and atomically open a pinned qualifying run."""

    if run_class != RUN_CLASS_QUALIFYING:
        raise QualifyRefused("bad_run_class", field="run_class")
    if not _RUN_ID.match(run_id):
        raise EvidenceRefused("bad_run_id")
    reg = verify_registration(
        registration_path,
        expected_sha256=expected_registration_sha256,
        repo_root=repo_root,
        running_identity_fn=running_identity_fn,
        ancestor_checker=ancestor_checker,
        route_checker=route_checker,
        commit_file_fn=commit_file_fn,
    )
    if requested_cas_procedure_version is not None and requested_cas_procedure_version != reg.cas_procedure_version:
        raise QualifyRefused("cas_procedure_version_mismatch", field="cas_procedure_version")
    if hashes.get("params_sha256") != reg.params_sha256:
        raise QualifyRefused("QP_1_NOT_MET", field="params_sha256")
    if hashes.get("dataset_sha256") != reg.dataset_sha256:
        raise QualifyRefused("QP_1_NOT_MET", field="dataset_sha256")
    root_path = _refuse_unsafe_root(Path(root))
    target = root_path / run_id
    if target.exists():
        raise QualifyRefused("run_exists", field="run_id")
    check_no_unresolved_aborts(root_path, reg.resolved_aborts)
    if ledger_path is None or not Path(ledger_path).is_file():
        raise QualifyRefused("simulation_ledger_missing", field="ledger_path")
    check_simulation_ledger_identity(Path(ledger_path), run_id)

    merged_hashes = {
        **dict(hashes),
        CAS_SPEC_PIN: reg.spec_sha256,
        CAS_IMPL_PIN: reg.impl_sha256,
        REGISTRATION_PIN: reg.registration_sha256,
        SCHEDULE_PIN: reg.schedule_sha256,
    }
    session_id = f"s-{session_date:%Y%m%d}"
    root_path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    _cleanup_stale_staging_dirs(root_path, run_id)
    staging_parent = _create_staging_parent(root_path, run_id)
    try:
        staged = EvidenceStore.create(
            staging_parent,
            run_id=run_id,
            run_class=RUN_CLASS_QUALIFYING,
            session_id=session_id,
            hashes=merged_hashes,
            holdout_dated_inputs=True,
            cas_procedure_version=reg.cas_procedure_version,
            clock=clock,
            forbidden=forbidden,
        )
        staged.append(
            "run_start",
            {
                "run_start_session": session_date.isoformat(),
                "audit_base_seq": audit_base_seq,
                "audit_base_sha256": audit_base_sha256,
                "window_start": window_start.isoformat(),
            },
        )
        staged.append(
            "vm_build",
            {
                "commit": build_commit,
                "orders_sha256": dict(sorted(orders_sha256.items())),
                "digest": build_digest,
                "mint_limits_sha256": mint_limits_sha256,
            },
        )
        staged.append(
            "qualifying_start",
            {
                "coverage_registration_sha256": reg.registration_sha256,
                "cas_procedure_version": reg.cas_procedure_version,
                "spec_sha256": reg.spec_sha256,
                "impl_sha256": reg.impl_sha256,
                "params_sha256": reg.params_sha256,
                "dataset_sha256": reg.dataset_sha256,
                "schedule_sha256": reg.schedule_sha256,
                "schedule_version": reg.schedule_version,
                "sizing_note": reg.sizing_note[:500],
            },
        )
        _fsync_dir(staged.run_dir)
        try:
            os.rename(staged.run_dir, target)
        except OSError as exc:
            if exc.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR) or target.exists():
                raise QualifyRefused("run_exists", field="run_id") from exc
            raise
        _fsync_dir(root_path)
    finally:
        shutil.rmtree(staging_parent, ignore_errors=True)
    store = EvidenceStore.open(
        root_path,
        run_id=run_id,
        session_id=session_id,
        clock=clock,
        forbidden=forbidden,
    )
    return store, reg


__all__ = [
    "CAS_IMPL_PIN",
    "CAS_SPEC_PIN",
    "EXPECTED_64_02_BREAK_PROOFS",
    "QualifyRefused",
    "REGISTRATION_PIN",
    "RUN_CLASS_QUALIFYING",
    "SCHEDULE_PIN",
    "VerifiedRegistration",
    "check_no_unresolved_aborts",
    "check_simulation_ledger_identity",
    "start_run",
    "verify_registration",
]
