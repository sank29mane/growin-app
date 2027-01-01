"""Qualifying run acceptance verifier and report renderer (64-05 Task 2).

Reads the anchored evidence store, the pinned coverage registration, the pasted witness log
(``64-QUALIFYING-RUN-LOG.md``), the D-34 CAS snapshot store, the read-only simulation ledger, and
the stored D-23 ``vm_replay`` verdicts. Produces ``AcceptanceVerdict``, ``64-SHADOW-REPORT.md``,
and ``64-ENTRY-GATE-65.md`` under the D-06 claim boundary.

Pure over local files and read-only SQLite/DuckDB: no network, no subprocess, no clock, no randomness,
no ``execution`` or ``gateway`` imports.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from costs import cas_class as _cas_class
from costs.cas_class import CasClassRow
from costs.intraday_fills import ASSUMPTION_LABELS
from pilot_data import cas_snapshots as _cas_snapshots
from pilot_data.core import PilotDataError
from pilot_data.store import PilotDataStore

from . import policy, qualify, reconcile, report as report_module, vm_replay
from .evidence import (
    WitnessMismatch,
    read_manifest,
    read_records,
    verify_witness,
)

PASS = "PASS"
NOT_PASS = "NOT PASS"
D06_LABEL = report_module.D06_LABEL
ACCEPTANCE_LABEL = "Phase 64 acceptance under the D-06 claim boundary"
FORBIDDEN_CLAIM_PHRASE = "full pipeline"

MIN_QUALIFYING_SESSIONS = 10
MIN_FILLED_ENTRIES = 3
MIN_COMPLETED_EXITS = 2
D15_WATCHDOG_ATTEMPTED_SESSIONS = 30
FILL_MODEL_ZERO_COVERAGE = "fill_model_zero_coverage"

_WITNESS_LINE = re.compile(r"\bwitness run=(\S+) seq=(\d+) head=([0-9a-f]{64})\b")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_SESSION_ID_RE = re.compile(r"\b(s-\d{8})\b")
_SNAP_FIELD_RE = re.compile(r"\b(?:snapshot_sha256|raw_sha256)\s*[:=]\s*`?([^\s`,;|]*)`?", re.IGNORECASE)
_IDX_FIELD_RE = re.compile(r"\bindex_sha256\s*[:=]\s*`?([^\s`,;|]*)`?", re.IGNORECASE)
_PV_FIELD_RE = re.compile(r"\bprocedure_version\s*[:=]\s*`?([^\s`,;|]*)`?", re.IGNORECASE)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_DIGITS_RE = re.compile(r"^\d+\Z")
_EXIT_OR_SWING_ISIN = re.compile(
    r"^(?:exit-(?:halve|stop|flatten)-\d{8}|swing-\d{8})-([A-Z]{2}[A-Z0-9]{9}[0-9])(?:-t[1-9][0-9]*)?\Z"
)
_SIM_TABLES = ("simulation_account", "simulated_fills", "simulated_cash", "simulated_cash_events")
_DECIDE_KINDS = frozenset({"signal", "non_evaluation_day", "intent"})
_SL9_EXCLUDED_CODES = frozenset({"mint_ambiguous", "prep_interrupted_before_mint"})


class AcceptanceRefused(Exception):
    """Acceptance cannot evaluate due to missing/unreadable inputs or witness refusal."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class WitnessSessionRow:
    session_id: str
    witness_seqs: tuple[int, ...]
    snapshot_sha256: str | None = None
    index_sha256: str | None = None
    procedure_version: int | None = None
    cas_marked_none: bool = False
    snapshot_none: bool = False
    index_none: bool = False
    procedure_version_none: bool = False
    pin_conflict: bool = False


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    session_date: str
    classification: str  # qualifying | cas_evidence_incomplete | paused | excluded | plumbing | offline | aborted | unclosed | no_witness | operator_day | non_qualifying
    signals_status: str
    attempts: int
    k1_outcomes: Mapping[str, int]
    k2_outcomes: Mapping[str, int]
    k3_outcomes: Mapping[str, int]
    k1_fill_k3_miss: int
    inconclusive_by_code: Mapping[str, int]
    recomputed_cost_max: Decimal
    preview_drift_intents: tuple[str, ...]
    signal_replay_status: str
    pauses: tuple[str, ...]
    aborts: tuple[str, ...]
    option_b_events: tuple[str, ...]
    zero_mutation_qualifying: bool | None
    cas_note: str


@dataclass(frozen=True)
class AcceptanceVerdict:
    run_id: str
    verdict: str  # PASS or NOT PASS
    label: str
    d06_label: str
    qualifying_sessions: tuple[str, ...]
    cas_incomplete_sessions: tuple[str, ...]
    paused_sessions: tuple[str, ...]
    plumbing_sessions: tuple[str, ...]
    offline_sessions: tuple[str, ...]
    excluded_sessions: tuple[str, ...]
    aborted_sessions: tuple[str, ...]
    other_non_qualifying: tuple[str, ...]
    attempted_sessions: int
    filled_entry_intents: tuple[str, ...]
    completed_exit_isins: tuple[str, ...]
    defects: tuple[str, ...]
    open_cost_schedule_defects: tuple[str, ...]
    replay: vm_replay.RunReplay
    session_rows: tuple[SessionSummary, ...]
    marks: tuple[report_module.MarkRow, ...]
    account: report_module.AccountFigures | None
    recomputed_cash: Decimal | None
    recomputed_reserved: Decimal | None
    recomputed_realised_pnl: Decimal | None
    expected_divergences: tuple[str, ...]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dec(value: Any, *, field: str, defects: list[str]) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        defects.append(f"non_decimal:{field}")
        return Decimal("0")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        defects.append(f"invalid_decimal:{field}")
        return Decimal("0")
    if not parsed.is_finite():
        defects.append(f"non_finite_decimal:{field}")
        return Decimal("0")
    return parsed


def _session_date_from_id(session_id: str) -> date | None:
    if len(session_id) == 10 and session_id.startswith("s-") and session_id[2:].isdigit():
        try:
            return datetime.strptime(session_id, "s-%Y%m%d").date()
        except ValueError:
            return None
    return None


def _parse_witness_rows(
    witness_text: str, run_id: str, entries: Sequence[Mapping[str, Any]]
) -> dict[str, WitnessSessionRow]:
    """Map pasted witness heads and optional per-session CAS hashes to ``session_id``."""

    seq_to_session: dict[int, str] = {}
    for entry in entries:
        seq = entry.get("seq")
        sid = entry.get("session_id")
        if isinstance(seq, int) and isinstance(sid, str):
            seq_to_session[seq] = sid

    seqs_by_session: dict[str, list[int]] = {}
    for r_id, seq_text, _head in _WITNESS_LINE.findall(witness_text):
        if r_id != run_id:
            continue
        seq = int(seq_text)
        sid = seq_to_session.get(seq)
        if sid:
            seqs_by_session.setdefault(sid, []).append(seq)

    cas_meta: dict[str, tuple[str | None, str | None, int | None, bool, bool, bool, bool, bool]] = {}
    lines = witness_text.splitlines()
    current_sid: str | None = None
    for line in lines:
        sid_m = _SESSION_ID_RE.search(line)
        date_m = _DATE_RE.search(line)
        if sid_m:
            current_sid = sid_m.group(1)
        elif date_m and (line.lstrip().startswith("#") or "|" in line or "witness " in line or "Session" in line):
            current_sid = "s-" + date_m.group(1).replace("-", "")
        w_m = _WITNESS_LINE.search(line)
        if w_m and w_m.group(1) == run_id:
            mapped = seq_to_session.get(int(w_m.group(2)))
            if mapped:
                current_sid = mapped
        if current_sid is None:
            continue
        snap_matches = list(_SNAP_FIELD_RE.finditer(line))
        idx_matches = list(_IDX_FIELD_RE.finditer(line))
        pv_matches = list(_PV_FIELD_RE.finditer(line))
        if snap_matches or idx_matches or pv_matches:
            snap_val, idx_val, pv_val, none_flag, snap_none, idx_none, pv_none, conflict = cas_meta.get(
                current_sid, (None, None, None, False, False, False, False, False)
            )
            for snap_m in snap_matches:
                raw_s = snap_m.group(1).lower()
                if raw_s == "none":
                    if snap_val is not None:
                        conflict = True
                    snap_none = True
                    none_flag = True
                elif _HEX64_RE.fullmatch(raw_s):
                    if snap_none or (snap_val is not None and snap_val != raw_s):
                        conflict = True
                    snap_val = raw_s
                else:
                    conflict = True
            for idx_m in idx_matches:
                raw_i = idx_m.group(1).lower()
                if raw_i == "none":
                    if idx_val is not None:
                        conflict = True
                    idx_none = True
                    none_flag = True
                elif _HEX64_RE.fullmatch(raw_i):
                    if idx_none or (idx_val is not None and idx_val != raw_i):
                        conflict = True
                    idx_val = raw_i
                else:
                    conflict = True
            for pv_m in pv_matches:
                raw_p = pv_m.group(1).lower()
                if raw_p == "none":
                    if pv_val is not None:
                        conflict = True
                    pv_none = True
                    none_flag = True
                elif _DIGITS_RE.fullmatch(raw_p):
                    parsed_p = int(raw_p)
                    if pv_none or (pv_val is not None and pv_val != parsed_p):
                        conflict = True
                    pv_val = parsed_p
                else:
                    conflict = True
            cas_meta[current_sid] = (snap_val, idx_val, pv_val, none_flag, snap_none, idx_none, pv_none, conflict)

    out: dict[str, WitnessSessionRow] = {}
    all_sids = set(seqs_by_session) | set(cas_meta)
    for sid in all_sids:
        snap_val, idx_val, pv_val, none_flag, snap_none, idx_none, pv_none, conflict = cas_meta.get(
            sid, (None, None, None, False, False, False, False, False)
        )
        out[sid] = WitnessSessionRow(
            session_id=sid,
            witness_seqs=tuple(sorted(seqs_by_session.get(sid, []))),
            snapshot_sha256=snap_val,
            index_sha256=idx_val,
            procedure_version=pv_val,
            cas_marked_none=none_flag,
            snapshot_none=snap_none,
            index_none=idx_none,
            procedure_version_none=pv_none,
            pin_conflict=conflict,
        )
    return out


# --- D-34 CAS snapshot verification ------------------------------------------------------------------


def _all_other_cas_shas(cas_root: Path, session_date: date) -> set[str]:
    """Snapshot sha256 values stored under OTHER session dates (never carry-forward)."""

    cas_base = Path(cas_root) / "cas"
    found: set[str] = set()
    if not cas_base.is_dir():
        return found
    target_name = session_date.isoformat()
    for child in cas_base.iterdir():
        if not child.is_dir() or child.name == target_name:
            continue
        raw_dir = child / "raw"
        if raw_dir.is_dir():
            for path in raw_dir.glob("*.csv.gz"):
                stem = path.name[: -len(".csv.gz")]
                if len(stem) == 64:
                    found.add(stem)
    return found


def _icici_master_shas_and_lookup(
    cas_root: Path, icici_snap_sha: str | None, icici_row_sha: str | None
) -> tuple[set[str], str | None]:
    """Read-only lookup of all ICICI master snapshot hashes and the pinned ``stock_code``."""

    shas: set[str] = set()
    stock_code: str | None = None
    try:
        store = PilotDataStore(Path(cas_root), workspace="india", read_only=True)
    except PilotDataError:
        return shas, None
    with store:
        try:
            for (snap_sha,) in store.query("SELECT DISTINCT snapshot_sha256 FROM security_master_snapshots"):
                shas.add(str(snap_sha))
            if icici_snap_sha and icici_row_sha:
                rows = store.query(
                    "SELECT stock_code FROM security_master_rows WHERE snapshot_sha256 = ? AND row_sha256 = ?",
                    [icici_snap_sha, icici_row_sha],
                )
                if len(rows) == 1:
                    stock_code = str(rows[0][0])
        except PilotDataError:
            return shas, None
    return shas, stock_code


def _has_consistent_none_tuple(witness_row: WitnessSessionRow | None) -> bool:
    return (
        witness_row is not None
        and not witness_row.pin_conflict
        and witness_row.snapshot_none
        and witness_row.index_none
        and witness_row.procedure_version_none
        and witness_row.snapshot_sha256 is None
        and witness_row.index_sha256 is None
        and witness_row.procedure_version is None
    )


def _verify_session_cas(
    *,
    session_id: str,
    session_date: date,
    fills: Sequence[Mapping[str, Any]],
    intents: Mapping[str, Mapping[str, Any]],
    witness_row: WitnessSessionRow | None,
    close_seqs: Sequence[int] | set[int],
    cas_root: Path | None,
    reg: qualify.VerifiedRegistration,
    defects: list[str],
) -> tuple[bool, str]:
    """Verify D-34 CAS snapshot, index, procedure identity, and ICICI pin replay for one session.

    Returns ``(is_cas_incomplete, note)``. Any integrity or date-key mismatch appends a defect.
    """

    has_scope_unknown = any(
        f.get("reason") == report_module.SESSION_SCOPE_UNKNOWN
        or f.get("cas_class") == report_module.SESSION_SCOPE_UNKNOWN
        for f in fills
    )
    resolved_fills = [
        f for f in fills
        if f.get("cas_class") in _cas_class.CAS_CLASSES or f.get("snapshot_sha256") is not None
    ]

    if not fills:
        return False, "no_attempts"

    if witness_row is not None and witness_row.pin_conflict:
        defects.append(f"cas_witness_pin_conflict:{session_id}")
    if close_seqs and (witness_row is None or not (set(witness_row.witness_seqs) & set(close_seqs))):
        defects.append(f"cas_witness_close_head_missing:{session_id}")

    if has_scope_unknown:
        # Allowed only when witness carries an explicit consistent `none` tuple and no stored CAS entry disagrees.
        if witness_row and not witness_row.cas_marked_none and witness_row.snapshot_sha256 is not None:
            defects.append(f"cas_witness_disagrees_with_scope_unknown:{session_id}")
        if not _has_consistent_none_tuple(witness_row):
            defects.append(f"cas_witness_incomplete_none_tuple:{session_id}")
        if cas_root is not None:
            other_shas = _all_other_cas_shas(cas_root, session_date)
            if witness_row and witness_row.snapshot_sha256 in other_shas:
                defects.append(f"cas_wrong_date_snapshot:{session_id}")
            if witness_row and witness_row.cas_marked_none:
                directory = _cas_snapshots.cas_dir(cas_root, session_date)
                if _cas_snapshots._raw_files(directory):
                    defects.append(f"cas_witness_none_with_snapshot:{session_id}")
            for fill in fills:
                snap_sha = fill.get("snapshot_sha256")
                if isinstance(snap_sha, str) and snap_sha in other_shas:
                    defects.append(f"cas_wrong_date_snapshot:{session_id}")
        return True, "cas_evidence_incomplete"

    if not resolved_fills:
        # Attempts closed INCONCLUSIVE before CAS resolution (e.g. route_unavailable / fetched_before_close).
        if not _has_consistent_none_tuple(witness_row):
            defects.append(f"cas_witness_incomplete_none_tuple:{session_id}")
        return False, "no_cas_resolution"

    if witness_row is None:
        defects.append(f"cas_witness_missing:{session_id}")
    else:
        if witness_row.cas_marked_none:
            defects.append(f"cas_witness_none_with_resolved:{session_id}")
        if witness_row.snapshot_sha256 is None:
            defects.append(f"cas_witness_snapshot_missing:{session_id}")
        if witness_row.index_sha256 is None:
            defects.append(f"cas_witness_index_missing:{session_id}")
        if witness_row.procedure_version is None:
            defects.append(f"cas_witness_procedure_missing:{session_id}")

    if cas_root is None:
        defects.append(f"cas_root_missing:{session_id}")
        return False, "cas_root_missing"

    directory = _cas_snapshots.cas_dir(cas_root, session_date)
    raws = _cas_snapshots._raw_files(directory)
    indexes = _cas_snapshots._index_files(directory, reg.cas_procedure_version)
    if len(raws) != 1 or len(indexes) != 1:
        defects.append(f"cas_snapshot_missing:{session_id}")
        return False, "cas_snapshot_missing"
    raw_path, index_path = raws[0], indexes[0]
    try:
        raw_bytes = raw_path.read_bytes()
        idx_bytes = index_path.read_bytes()
        parsed_idx = json.loads(idx_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        defects.append(f"cas_snapshot_unreadable:{session_id}")
        return False, "cas_snapshot_unreadable"
    if not isinstance(parsed_idx, Mapping):
        defects.append(f"cas_index_invalid:{session_id}")
        return False, "cas_index_invalid"

    actual_raw_sha = _sha256_bytes(raw_bytes)
    actual_idx_sha = _sha256_bytes(idx_bytes)
    if raw_path.name != f"{actual_raw_sha}.csv.gz":
        defects.append(f"cas_snapshot_hash_mismatch:{session_id}")
    if index_path.name != f"v{reg.cas_procedure_version}-{actual_idx_sha}.json":
        defects.append(f"cas_index_hash_mismatch:{session_id}")
    if parsed_idx.get("raw_sha256") != actual_raw_sha:
        defects.append(f"cas_index_raw_mismatch:{session_id}")
    if parsed_idx.get("session_date") != session_date.isoformat():
        defects.append(f"cas_snapshot_wrong_date:{session_id}")
    named_date = _cas_snapshots.file_date(str(parsed_idx.get("source_file_name") or ""))
    if named_date != session_date:
        defects.append(f"cas_snapshot_filename_date_mismatch:{session_id}")

    proc = parsed_idx.get("procedure")
    if not isinstance(proc, Mapping) or (
        proc.get("procedure_version") != reg.cas_procedure_version
        or proc.get("spec_sha256") != reg.spec_sha256
        or proc.get("impl_sha256") != reg.impl_sha256
    ):
        defects.append(f"cas_procedure_mismatch:{session_id}")

    other_shas = _all_other_cas_shas(cas_root, session_date)
    if witness_row is not None:
        if witness_row.snapshot_sha256 is not None and witness_row.snapshot_sha256 != actual_raw_sha:
            defects.append(f"cas_witness_snapshot_mismatch:{session_id}")
        if witness_row.index_sha256 is not None and witness_row.index_sha256 != actual_idx_sha:
            defects.append(f"cas_witness_index_mismatch:{session_id}")
        if witness_row.procedure_version is not None and witness_row.procedure_version != reg.cas_procedure_version:
            defects.append(f"cas_witness_procedure_mismatch:{session_id}")

    for fill in resolved_fills:
        snap_sha = fill.get("snapshot_sha256")
        idx_sha = fill.get("index_sha256")
        if snap_sha != actual_raw_sha:
            defects.append(f"cas_evidence_snapshot_mismatch:{session_id}")
            continue
        if idx_sha != actual_idx_sha:
            defects.append(f"cas_evidence_index_mismatch:{session_id}")
            continue
        if snap_sha in other_shas:
            defects.append(f"cas_wrong_date_snapshot:{session_id}")
            continue
        if (
            fill.get("procedure_version") != reg.cas_procedure_version
            or fill.get("spec_sha256") != reg.spec_sha256
            or fill.get("impl_sha256") != reg.impl_sha256
        ):
            defects.append(f"cas_evidence_procedure_mismatch:{session_id}")
            continue

        icici_snap_sha = fill.get("icici_snapshot_sha256")
        icici_row_sha = fill.get("icici_row_sha256")
        if not isinstance(icici_snap_sha, str) or not isinstance(icici_row_sha, str):
            defects.append(f"cas_icici_pin_missing:{session_id}")
            continue
        icici_shas, stock_code = _icici_master_shas_and_lookup(cas_root, icici_snap_sha, icici_row_sha)
        if snap_sha in icici_shas or (witness_row and witness_row.snapshot_sha256 in icici_shas):
            defects.append(f"cas_sha_matches_icici_master:{session_id}")
            continue
        if stock_code is None:
            defects.append(f"cas_icici_row_missing:{session_id}")
            continue
        try:
            verdict = _cas_snapshots.resolve_broker(
                cas_root,
                session_date,
                reg.cas_procedure_version,
                stock_code,
                _cas_snapshots.IciciPin.recorded(icici_snap_sha, icici_row_sha),
            )
        except (PilotDataError, _cas_snapshots.CasSnapshotError, ValueError, OSError):
            defects.append(f"cas_replay_unresolved:{session_id}")
            continue
        if not isinstance(verdict, CasClassRow):
            defects.append(f"cas_replay_unresolved:{session_id}:{verdict.sub_reason}")
            continue
        if verdict.cas_class != fill.get("cas_class") or verdict.snapshot_sha256 != snap_sha or verdict.index_sha256 != idx_sha:
            defects.append(f"cas_replay_mismatch:{session_id}")
            continue
        intent = intents.get(str(fill.get("intent_id")))
        if intent and intent.get("nse_symbol") and intent.get("nse_symbol") != verdict.nse_symbol:
            defects.append(f"cas_nse_symbol_mismatch:{session_id}")

    return False, f"v{reg.cas_procedure_version}:{actual_raw_sha[:12]}"


# --- Cross-store recovery, SL-9, and Decimal ledger recompute ---------------------------------------


def _intent_isin(intent: Mapping[str, Any], signals: Mapping[str, Mapping[str, Any]], defects: list[str]) -> str:
    if isinstance(intent.get("isin"), str) and intent["isin"]:
        return str(intent["isin"])
    sig_id = str(intent.get("signal_id") or "")
    if sig_id in signals and isinstance(signals[sig_id].get("isin"), str):
        return str(signals[sig_id]["isin"])
    m = _EXIT_OR_SWING_ISIN.fullmatch(sig_id)
    if m:
        return m.group(1)
    defects.append(f"intent_isin_unresolved:{intent.get('intent_id')}")
    return f"UNKNOWN:{intent.get('symbol') or intent.get('intent_id')}"


def _read_ledger_snapshot(
    ledger_path: Path, run_id: str, defects: list[str]
) -> dict[str, Any] | None:
    if not ledger_path.is_file():
        defects.append("simulation_ledger_missing")
        return None
    try:
        qualify.check_simulation_ledger_identity(ledger_path, run_id)
    except qualify.QualifyRefused as exc:
        defects.append(f"{exc.code}:{exc.field or 'ledger'}")
        return None

    uri = f"file:{ledger_path.resolve()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        defects.append("simulation_ledger_unreadable")
        return None
    conn.row_factory = sqlite3.Row
    try:
        cash_row = conn.execute(
            "SELECT seed, reserved, net_cash_out FROM simulated_cash WHERE singleton = 1"
        ).fetchone()
        if cash_row is None:
            defects.append("simulated_cash_missing")
            return None
        seed = _dec(cash_row["seed"], field="ledger.seed", defects=defects)
        ledger_reserved = _dec(cash_row["reserved"], field="ledger.reserved", defects=defects)
        ledger_net_out = _dec(cash_row["net_cash_out"], field="ledger.net_cash_out", defects=defects)

        ev_reserved = Decimal("0")
        ev_cash_out = Decimal("0")
        for row in conn.execute("SELECT reserved_delta, cash_out_delta FROM simulated_cash_events ORDER BY rowid").fetchall():
            ev_reserved += _dec(row["reserved_delta"], field="cash_event.reserved_delta", defects=defects)
            ev_cash_out += _dec(row["cash_out_delta"], field="cash_event.cash_out_delta", defects=defects)
        if ev_reserved != ledger_reserved or ev_cash_out != ledger_net_out:
            defects.append("simulated_cash_events_drift")

        bookings: dict[str, dict[str, Any]] = {}
        for row in conn.execute("SELECT * FROM simulated_fills ORDER BY rowid").fetchall():
            bookings[str(row["booking_id"])] = {
                "booking_id": str(row["booking_id"]),
                "proposal_id": str(row["proposal_id"]),
                "side": str(row["side"]).upper(),
                "ticker": str(row["ticker"]),
                "delta_quantity": _dec(row["delta_quantity"], field="fill.delta_quantity", defects=defects),
                "cumulative_quantity": _dec(row["cumulative_quantity"], field="fill.cumulative_quantity", defects=defects),
                "price": _dec(row["price"], field="fill.price", defects=defects),
                "charges": _dec(row["charges"], field="fill.charges", defects=defects),
                "net_cash_out": _dec(row["net_cash_out"], field="fill.net_cash_out", defects=defects),
                "realised_pnl": _dec(row["realised_pnl"], field="fill.realised_pnl", defects=defects),
                "schedule_sha256": str(row["schedule_sha256"]),
                "scenario_set_sha256": str(row["scenario_set_sha256"]),
                "attempt_id": str(row["attempt_id"]),
            }

        positions: dict[str, tuple[Decimal, Decimal]] = {}
        for row in conn.execute(
            "SELECT ticker, quantity, notional FROM paper_positions WHERE workspace = 'india'"
        ).fetchall():
            qty = _dec(row["quantity"], field="position.quantity", defects=defects)
            notional = _dec(row["notional"], field="position.notional", defects=defects)
            if qty > 0:
                positions[str(row["ticker"])] = (qty, notional)

        return {
            "seed": seed,
            "cash": seed - ledger_net_out,
            "reserved": ledger_reserved,
            "net_cash_out": ledger_net_out,
            "bookings": bookings,
            "positions": positions,
        }
    except sqlite3.Error:
        defects.append("simulation_ledger_query_failed")
        return None
    finally:
        conn.close()


def _parse_optional_dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool) or isinstance(value, float):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite():
        return None
    return parsed


def _match_booking_fill(
    *,
    bid: str,
    iid: str,
    b_intent: Mapping[str, Any],
    cum_qty: Decimal,
    price: Decimal,
    charges: Decimal,
    prior_fills: Sequence[Mapping[str, Any]],
    defects: list[str],
) -> Mapping[str, Any] | None:
    """Match a booking against its preceding, bookable k=3 ``fill_result`` (no outcome fallback)."""

    bi_seq = int(b_intent.get("seq") or 0)
    att_id = str(b_intent.get("attempt_id") or "")
    preceding = [fr for fr in prior_fills if int(fr.get("seq") or 0) < bi_seq]
    if not preceding:
        defects.append(f"booking_without_preceding_fill:{bid}")
        return None
    if not att_id:
        defects.append(f"booking_attempt_mismatch:{bid}")
        return None
    attempt_matches = [fr for fr in preceding if str(fr.get("attempt_id") or "") == att_id]
    if not attempt_matches:
        defects.append(f"booking_attempt_mismatch:{bid}")
        return None
    bookable_k3 = [fr for fr in attempt_matches if fr.get("k3_outcome") in ("FILLED", "PARTIAL")]
    if not bookable_k3:
        if any(fr.get("k3_outcome") is None for fr in attempt_matches):
            defects.append(f"booking_missing_k3_outcome:{bid}")
        else:
            defects.append(f"booking_non_bookable_k3:{bid}")
        return None
    bi_sched = b_intent.get("schedule_sha256")
    bi_scen = b_intent.get("scenario_set_sha256")
    for fr in reversed(bookable_k3):
        fr_qty = _parse_optional_dec(fr.get("filled_quantity"))
        fr_price = _parse_optional_dec(fr.get("price"))
        fr_charges = _parse_optional_dec(fr.get("charges"))
        fr_k3_qty = _parse_optional_dec(fr.get("k3_filled_quantity"))
        if (
            fr.get("intent_id") == iid
            and fr_qty is not None
            and fr_price is not None
            and fr_charges is not None
            and fr_k3_qty is not None
            and fr_k3_qty > 0
            and fr_qty == cum_qty
            and fr_k3_qty == cum_qty
            and fr_price == price
            and fr_charges == charges
            and isinstance(bi_sched, str)
            and bool(bi_sched)
            and fr.get("schedule_sha256") == bi_sched
            and isinstance(bi_scen, str)
            and bool(bi_scen)
            and fr.get("scenario_set_sha256") == bi_scen
        ):
            return fr
    defects.append(f"booking_fill_payload_mismatch:{bid}")
    return None


def _recompute_and_check_integrity(
    records: Sequence[Mapping[str, Any]],
    ledger: Mapping[str, Any] | None,
    defects: list[str],
) -> tuple[
    Decimal | None,
    Decimal | None,
    Decimal | None,
    list[tuple[str, str, str, Decimal, Decimal, str, tuple[str, ...]]],
]:
    """Fold evidence in ``seq`` order, check SL-9, terminal reservations, overfill/oversell, cross-store, and Decimal balances.

    Returns ``(recomputed_cash, recomputed_reserved, recomputed_realised_pnl, booking_lot_events)``.
    Each booking event carries ``(side, intent_id, isin, delta, remaining, verified_leg, sids)`` in chronological
    order so the caller can track per-ISIN FIFO lot provenance strictly across qualifying sessions after classification.
    """

    signals: dict[str, Mapping[str, Any]] = {
        str(r["signal_id"]): r
        for r in records
        if r.get("kind") == "signal" and r.get("signal_id")
    }
    intents: dict[str, Mapping[str, Any]] = {}
    reservation_count: dict[str, int] = {}
    vm_decision_count: dict[str, int] = {}
    vm_audit_seqs: dict[str, set[int]] = {}
    ambiguous_intents: set[str] = set()
    mint_started_count: dict[str, int] = {}

    order_state: dict[str, str] = {}  # NEW -> RESERVED -> FILLED | EXPIRED
    order_reserved_total: dict[str, Decimal] = {}
    order_reserved_used: dict[str, Decimal] = {}
    booked_cum: dict[str, Decimal] = {}

    pending_bookings: dict[str, list[Mapping[str, Any]]] = {}
    booking_intents_by_id: dict[str, Mapping[str, Any]] = {}
    booking_done_ids: set[str] = set()

    positions: dict[str, list[Decimal]] = {}  # ticker -> [qty, cost]
    booking_lot_events: list[tuple[str, str, str, Decimal, Decimal, str, tuple[str, ...]]] = []
    seen_fill_results_by_intent: dict[str, list[Mapping[str, Any]]] = {}

    net_cash_out = Decimal("0")
    reserved_cash = Decimal("0")
    realised_pnl_total = Decimal("0")

    for record in sorted(records, key=lambda r: int(r.get("seq") or 0)):
        kind = str(record.get("kind") or "")
        if kind == "recovery_mint":
            defects.append(f"sl9_recovery_mint:{record.get('intent_id') or record.get('seq')}")
            continue
        if kind == "intent":
            iid = str(record.get("intent_id") or "")
            intents[iid] = record
            order_state[iid] = "NEW"
        elif kind == "reservation":
            iid = str(record.get("intent_id") or "")
            reservation_count[iid] = reservation_count.get(iid, 0) + 1
            if reservation_count[iid] > 1:
                defects.append(f"sl9_duplicate_reservation:{iid}")
            intent = intents.get(iid)
            if intent is None:
                defects.append(f"reservation_without_intent:{iid}")
                continue
            if order_state.get(iid) in ("FILLED", "EXPIRED"):
                defects.append(f"terminal_reservation_mutated:{iid}")
                continue
            order_state[iid] = "RESERVED"
            if str(intent.get("side") or "").upper() == "BUY":
                qty = _dec(intent.get("quantity"), field="intent.quantity", defects=defects)
                lim = _dec(intent.get("limit_price"), field="intent.limit_price", defects=defects)
                amt = qty * lim
                order_reserved_total[iid] = amt
                order_reserved_used[iid] = Decimal("0")
                reserved_cash += amt
        elif kind == "mint_started":
            iid = str(record.get("intent_id") or "")
            mint_started_count[iid] = mint_started_count.get(iid, 0) + 1
            if mint_started_count[iid] > 1 or iid in ambiguous_intents:
                defects.append(f"sl9_recovery_mint:{iid}")
        elif kind == "vm_ambiguous":
            ambiguous_intents.add(str(record.get("intent_id") or ""))
        elif kind == "vm_decision":
            iid = str(record.get("intent_id") or "")
            vm_decision_count[iid] = vm_decision_count.get(iid, 0) + 1
            audit_seq = record.get("audit_seq")
            if isinstance(audit_seq, int):
                vm_audit_seqs.setdefault(iid, set()).add(audit_seq)
            if vm_decision_count[iid] > 1:
                defects.append(f"sl9_duplicate_vm_audit:{iid}")
        elif kind == "vm_late_entry":
            iid = str(record.get("intent_id") or "")
            audit_seq = record.get("audit_seq")
            if isinstance(audit_seq, int):
                vm_audit_seqs.setdefault(iid, set()).add(audit_seq)
            if len(vm_audit_seqs.get(iid, set())) > 1:
                defects.append(f"sl9_duplicate_vm_audit:{iid}")
        elif kind == "fill_result":
            iid = str(record.get("intent_id") or "")
            seen_fill_results_by_intent.setdefault(iid, []).append(record)
        elif kind == "booking_intent":
            bid = str(record.get("booking_id") or "")
            iid = str(record.get("intent_id") or "")
            if order_state.get(iid) in ("FILLED", "EXPIRED"):
                defects.append(f"terminal_reservation_booking:{iid}")
            pending_bookings.setdefault(bid, []).append(record)
            booking_intents_by_id[bid] = record
        elif kind == "booking_refused":
            bid = str(record.get("booking_id") or "")
            stack = pending_bookings.get(bid)
            if not stack:
                defects.append(f"booking_refusal_without_intent:{bid}")
            else:
                stack.pop()
        elif kind == "booking_done":
            bid = str(record.get("booking_id") or "")
            iid = str(record.get("intent_id") or "")
            stack = pending_bookings.get(bid)
            if not stack:
                defects.append(f"booking_done_without_intent:{bid}")
                continue
            b_intent = stack.pop()
            booking_done_ids.add(bid)
            if b_intent.get("intent_id") != iid:
                defects.append(f"booking_payload_mismatch:{bid}")
                continue
            intent = intents.get(iid)
            if intent is None:
                defects.append(f"booking_without_intent:{iid}")
                continue
            state = order_state.get(iid)
            if state != "RESERVED":
                defects.append(f"terminal_or_unreserved_booking:{iid}:{state}")
                continue
            admitted_qty = _dec(intent.get("quantity"), field="intent.quantity", defects=defects)
            cum_qty = _dec(b_intent.get("cumulative_quantity"), field="booking.cumulative_quantity", defects=defects)
            price = _dec(b_intent.get("price"), field="booking.price", defects=defects)
            charges = _dec(b_intent.get("charges"), field="booking.charges", defects=defects)
            prior = booked_cum.get(iid, Decimal("0"))
            delta = cum_qty - prior
            if delta <= 0 or cum_qty > admitted_qty:
                defects.append(f"overfill:{iid}")
                continue
            side = str(intent.get("side") or "").upper()
            ticker = f"NSE:CASH:{intent.get('symbol')}"
            isin = _intent_isin(intent, signals, defects)
            matched_fill = _match_booking_fill(
                bid=bid,
                iid=iid,
                b_intent=b_intent,
                cum_qty=cum_qty,
                price=price,
                charges=charges,
                prior_fills=seen_fill_results_by_intent.get(iid, ()),
                defects=defects,
            )
            held, held_cost = positions.get(ticker, [Decimal("0"), Decimal("0")])
            filled_now = cum_qty == admitted_qty
            if side == "BUY":
                gross = delta * price
                cost = gross + charges
                net_cash_out += cost
                positions[ticker] = [held + delta, held_cost + cost]
                lim = _dec(intent.get("limit_price"), field="intent.limit_price", defects=defects)
                used = order_reserved_used.get(iid, Decimal("0"))
                total_res = order_reserved_total.get(iid, Decimal("0"))
                if filled_now:
                    release_amt = total_res - used
                    order_reserved_used[iid] = total_res
                else:
                    release_amt = delta * lim
                    order_reserved_used[iid] = used + release_amt
                reserved_cash -= release_amt
                sids = (
                    (
                        str(intent.get("session_id") or ""),
                        str(matched_fill.get("session_id") or ""),
                        str(b_intent.get("session_id") or ""),
                        str(record.get("session_id") or ""),
                    )
                    if matched_fill is not None
                    else ()
                )
                verified_leg = "entry" if matched_fill is not None and str(intent.get("leg") or "") == "entry" else ""
                booking_lot_events.append(("BUY", iid, isin, delta, held + delta, verified_leg, sids))
            elif side == "SELL":
                if delta > held:
                    defects.append(f"oversell:{iid}")
                    continue
                remaining = held - delta
                remaining_cost = Decimal("0") if remaining == 0 else max(Decimal("0"), held_cost - held_cost * delta / held)
                cost_removed = held_cost - remaining_cost
                gross = delta * price
                net_proceeds = gross - charges
                realised_pnl_total += net_proceeds - cost_removed
                net_cash_out -= net_proceeds
                positions[ticker] = [remaining, remaining_cost]
                sids = (
                    (
                        str(intent.get("session_id") or ""),
                        str(matched_fill.get("session_id") or ""),
                        str(b_intent.get("session_id") or ""),
                        str(record.get("session_id") or ""),
                    )
                    if matched_fill is not None
                    else ()
                )
                verified_leg = "verified_exit" if matched_fill is not None else ""
                booking_lot_events.append(("SELL", iid, isin, delta, remaining, verified_leg, sids))
            else:
                defects.append(f"unknown_side:{iid}")
            booked_cum[iid] = cum_qty
            if filled_now:
                order_state[iid] = "FILLED"
        elif kind == "expiry":
            iid = str(record.get("intent_id") or "")
            state = order_state.get(iid)
            if state in ("FILLED", "EXPIRED"):
                defects.append(f"terminal_reservation_expiry:{iid}")
                continue
            intent = intents.get(iid)
            if intent and str(intent.get("side") or "").upper() == "BUY" and state == "RESERVED":
                total_res = order_reserved_total.get(iid, Decimal("0"))
                used = order_reserved_used.get(iid, Decimal("0"))
                reserved_cash -= (total_res - used)
                order_reserved_used[iid] = total_res
            order_state[iid] = "EXPIRED"

    for iid, count in vm_decision_count.items():
        if count > 1 or len(vm_audit_seqs.get(iid, set())) > 1:
            defects.append(f"sl9_duplicate_vm_audit:{iid}")

    recomputed_cash: Decimal | None = None
    if ledger is not None:
        seed = ledger["seed"]
        recomputed_cash = seed - net_cash_out
        if recomputed_cash != ledger["cash"]:
            defects.append("account_recompute_cash_mismatch")
        if reserved_cash != ledger["reserved"]:
            defects.append("account_recompute_reserved_mismatch")

        ledger_bookings: Mapping[str, Mapping[str, Any]] = ledger["bookings"]
        for bid, lb in ledger_bookings.items():
            bi = booking_intents_by_id.get(bid)
            if bi is None:
                defects.append(f"ledger_booking_without_intent:{bid}")
                continue
            if bid not in booking_done_ids:
                defects.append(f"ledger_booking_missing_done:{bid}")
            bi_qty = _dec(bi.get("cumulative_quantity"), field="booking_intent.qty", defects=defects)
            bi_price = _dec(bi.get("price"), field="booking_intent.price", defects=defects)
            bi_charges = _dec(bi.get("charges"), field="booking_intent.charges", defects=defects)
            intent_for_bi = intents.get(str(bi.get("intent_id") or ""))
            expected_side = str(intent_for_bi.get("side") or "").upper() if intent_for_bi else ""
            expected_ticker = f"NSE:CASH:{intent_for_bi.get('symbol')}" if intent_for_bi else ""
            if (
                lb["proposal_id"] != bi.get("intent_id")
                or (intent_for_bi is not None and lb["side"] != expected_side)
                or (intent_for_bi is not None and lb["ticker"] != expected_ticker)
                or lb["cumulative_quantity"] != bi_qty
                or lb["price"] != bi_price
                or lb["charges"] != bi_charges
                or lb["schedule_sha256"] != bi.get("schedule_sha256")
                or lb["scenario_set_sha256"] != bi.get("scenario_set_sha256")
                or lb["attempt_id"] != bi.get("attempt_id")
            ):
                defects.append(f"booking_payload_mismatch:{bid}")

        for bid in booking_done_ids:
            if bid not in ledger_bookings:
                defects.append(f"evidence_booking_missing_in_ledger:{bid}")

        expected_positions = {
            ticker: (qty, cost) for ticker, (qty, cost) in positions.items() if qty > 0
        }
        if expected_positions != ledger["positions"]:
            defects.append("account_recompute_positions_mismatch")

        ledger_realised = sum((b["realised_pnl"] for b in ledger_bookings.values()), Decimal("0"))
        if realised_pnl_total != ledger_realised:
            defects.append("account_recompute_realised_pnl_mismatch")

        snapshots = [r for r in records if r.get("kind") == "account_snapshot"]
        if snapshots:
            latest_cash = _dec(snapshots[-1].get("cash"), field="account_snapshot.cash", defects=defects)
            if latest_cash != recomputed_cash:
                defects.append("account_snapshot_cash_mismatch")

    return recomputed_cash, reserved_cash, realised_pnl_total, booking_lot_events


# --- main evaluator ----------------------------------------------------------------------------------


def evaluate_acceptance(
    *,
    root: Path,
    run_id: str,
    registration_path: Path,
    witness_log_path: Path,
    cas_root: Path | None = None,
    ledger_path: Path | None = None,
    repo_root: Path | None = None,
    running_identity_fn: Callable[[], tuple[str, str]] | None = None,
    ancestor_checker: Callable[[str, str], bool] | None = None,
    route_checker: Callable[[str], bool] | None = None,
    commit_file_fn: Callable[[str, str], bytes | None] | None = None,
) -> AcceptanceVerdict:
    """Evaluate all Phase 64 acceptance criteria read-only over the run evidence and supporting stores."""

    defects: list[str] = []
    manifest = read_manifest(root, run_id)
    records = read_records(root, run_id)

    try:
        witness_text = Path(witness_log_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise AcceptanceRefused("witness_log_unreadable") from exc

    # Verify witness pasted heads against the chain first. A mismatch refuses (and writes abort sidecar).
    try:
        verify_witness(root, run_id, witness_text, min_heads=1)
    except WitnessMismatch:
        raise

    reg: qualify.VerifiedRegistration | None = None
    try:
        reg = qualify.verify_registration(
            registration_path,
            repo_root=repo_root,
            running_identity_fn=running_identity_fn,
            ancestor_checker=ancestor_checker,
            route_checker=route_checker,
            commit_file_fn=commit_file_fn,
        )
    except qualify.QualifyRefused as exc:
        defects.append(f"registration_invalid:{exc.code}")

    if reg is not None:
        pinned_reg = manifest.hashes.get(qualify.REGISTRATION_PIN)
        if pinned_reg != reg.registration_sha256:
            defects.append("registration_hash_mismatch")
        q_start = next((r for r in records if r.get("kind") == "qualifying_start"), None)
        if q_start is None or q_start.get("coverage_registration_sha256") != reg.registration_sha256:
            defects.append("qualifying_start_mismatch")
        if manifest.cas_procedure_version != reg.cas_procedure_version:
            defects.append("cas_procedure_version_mismatch")
    else:
        raw_reg_sha = _sha256_bytes(Path(registration_path).read_bytes()) if Path(registration_path).is_file() else ""
        if manifest.hashes.get(qualify.REGISTRATION_PIN) != raw_reg_sha:
            defects.append("registration_hash_mismatch")

    if manifest.run_class != qualify.RUN_CLASS_QUALIFYING:
        defects.append("run_class_not_qualifying")
    if any(r.get("run_class") == "offline_exercise" for r in records):
        defects.append("offline_exercise_in_counted_run")
    if any(r.get("run_class") != qualify.RUN_CLASS_QUALIFYING for r in records):
        defects.append("non_qualifying_record_in_run")

    # SL-9 & cross-store & Decimal ledger recompute. A missing ledger is a defect, never a skip.
    if ledger_path is None:
        defects.append("simulation_ledger_missing")
        ledger = None
    else:
        ledger = _read_ledger_snapshot(ledger_path, run_id, defects)
    recomputed_cash, recomputed_reserved, recomputed_pnl, booking_lot_events = (
        _recompute_and_check_integrity(records, ledger, defects)
    )

    # Zero-mutation & charge defects & signal replay checks.
    mut_verdict = reconcile.mutation_from_records(records)
    if not mut_verdict.qualifying:
        defects.append(f"mutation_check_failed:{mut_verdict.gap or 'authorize_or_challenge'}")
    open_cost_defects = reconcile.open_cost_schedule_defects(records)
    if open_cost_defects:
        defects.append(f"open_cost_schedule_defects:{len(open_cost_defects)}")
    if any(r.get("kind") == "charge_check" and r.get("status") == "breach" for r in records):
        defects.append("charge_component_breach")
    if any(
        (r.get("kind") == "signal_replay" and r.get("status") == "mismatch")
        or (r.get("kind") == "replay_defect" and r.get("code") == report_module.SIGNAL_REPLAY_MISMATCH)
        for r in records
    ):
        defects.append("signal_replay_mismatch")
    if any(r.get("kind") == "replay_defect" for r in records):
        defects.append("open_replay_defect")

    # Session classification in seq order.
    witness_by_session = _parse_witness_rows(witness_text, run_id, records)
    ordered_records = sorted(records, key=lambda r: int(r.get("seq") or 0))
    first_abort_seq = next((int(r["seq"]) for r in ordered_records if r.get("kind") == "abort"), None)
    if first_abort_seq is not None:
        defects.append("run_aborted")

    # Group records by session_id in chronological order, tracking open_pauses across seq.
    open_pauses: dict[int, tuple[str, str]] = {}
    session_order: list[str] = []
    by_session: dict[str, list[Mapping[str, Any]]] = {}
    pause_active_during: dict[str, bool] = {}
    for rec in ordered_records:
        sid = str(rec.get("session_id") or "")
        kind = str(rec.get("kind") or "")
        seq = int(rec.get("seq") or 0)
        if sid and sid not in by_session:
            by_session[sid] = []
            session_order.append(sid)
            pause_active_during[sid] = bool(open_pauses)
        if sid:
            by_session[sid].append(rec)
            if open_pauses and kind in (_DECIDE_KINDS | {"session_close"}):
                pause_active_during[sid] = True
        if kind == "pause":
            open_pauses[seq] = (str(rec.get("event") or ""), str(rec.get("scope") or ""))
            if sid:
                pause_active_during[sid] = True
        elif kind == "resume":
            for cleared in rec.get("cleared_pause_seqs") or ():
                open_pauses.pop(int(cleared), None)

    qualifying_sessions: list[str] = []
    cas_incomplete_sessions: list[str] = []
    paused_sessions: list[str] = []
    plumbing_sessions: list[str] = []
    offline_sessions: list[str] = []
    excluded_sessions: list[str] = []
    aborted_sessions: list[str] = []
    other_non_qualifying: list[str] = []
    session_rows: list[SessionSummary] = []

    intents_all = {str(r["intent_id"]): r for r in ordered_records if r.get("kind") == "intent" and r.get("intent_id")}
    all_inconclusive_attempts = 0

    for sid in session_order:
        recs = by_session[sid]
        s_date = _session_date_from_id(sid)
        s_date_str = s_date.isoformat() if s_date else sid
        kinds = {str(r.get("kind") or "") for r in recs}
        run_classes = {str(r.get("run_class") or "") for r in recs}
        fills = [r for r in recs if r.get("kind") == "fill_result"]
        attempts = [r for r in recs if r.get("kind") == "attempt"]
        closes = [r for r in recs if r.get("kind") == "session_close"]

        k_counts: dict[int, dict[str, int]] = {1: {}, 2: {}, 3: {}}
        k1_fill_k3_miss = 0
        inc_by_code: dict[str, int] = {}
        for fill in fills:
            for k in (1, 2, 3):
                ko = str(fill.get(f"k{k}_outcome") or "")
                if ko:
                    k_counts[k][ko] = k_counts[k].get(ko, 0) + 1
            if fill.get("k1_outcome") in ("FILLED", "PARTIAL") and fill.get("k3_outcome") == "MISSED":
                k1_fill_k3_miss += 1
            if fill.get("outcome") == "INCONCLUSIVE":
                code = str(fill.get("reason") or "unspecified")
                inc_by_code[code] = inc_by_code.get(code, 0) + 1
                all_inconclusive_attempts += 1
        for att in attempts:
            if att.get("outcome") == "INCONCLUSIVE" and not fills:
                code = str(att.get("reason") or "unspecified")
                inc_by_code[code] = inc_by_code.get(code, 0) + 1
                all_inconclusive_attempts += 1

        cost_max = Decimal("0")
        for r in fills + [x for x in recs if x.get("kind") == "booking_intent"]:
            raw_c = r.get("charges")
            if raw_c is not None:
                c_val = _dec(raw_c, field="charges", defects=defects)
                if c_val > cost_max:
                    cost_max = c_val

        preview_drift = tuple(
            str(r.get("intent_id") or "")
            for r in recs
            if r.get("kind") == "charge_check" and r.get("cost_schedule_defect")
        )
        sig_replay = "not_checked"
        for r in recs:
            if r.get("kind") == "signal_replay":
                sig_replay = str(r.get("status") or "not_checked")
        pauses_list = tuple(str(r.get("event") or "") for r in recs if r.get("kind") == "pause")
        aborts_list = tuple(str(r.get("event") or "") for r in recs if r.get("kind") == "abort")
        opt_b = tuple(
            str(r.get("event") or "")
            for r in recs
            if (r.get("kind") in ("pause", "run_ended") and r.get("event") in (policy.DRAWDOWN_HALT, policy.DRAWDOWN_FLATTEN_15))
            or (r.get("kind") == "stop_open_report" and r.get("buys_blocked"))
        )
        mut_checks = [r for r in recs if r.get("kind") == "mutation_check"]
        mut_ok: bool | None = bool(mut_checks[-1].get("qualifying")) if mut_checks else None
        if mut_ok is False:
            defects.append(f"session_mutation_check_false:{sid}")

        if "signal" in kinds:
            sig_status = "signal"
        elif "non_evaluation_day" in kinds:
            sig_status = "non_evaluation_day"
        else:
            sig_status = "none"

        # Determine classification.
        w_row = witness_by_session.get(sid)
        close_ok = any(c.get("outcome") == "ok" for c in closes)
        close_seqs = {int(c["seq"]) for c in closes if isinstance(c.get("seq"), int)}
        has_witness = w_row is not None and bool(set(w_row.witness_seqs) & close_seqs)

        is_sl9_excluded = (
            "session_excluded" in kinds
            or "vm_ambiguous" in kinds
            or "vm_late_entry" in kinds
            or any(
                r.get("kind") == "attempt_inconclusive" and r.get("code") in _SL9_EXCLUDED_CODES
                for r in recs
            )
        )
        min_seq = min(int(r.get("seq") or 0) for r in recs)

        cas_incomplete = False
        cas_note = "none"
        if reg is not None and s_date is not None and (kinds & _DECIDE_KINDS):
            cas_incomplete, cas_note = _verify_session_cas(
                session_id=sid,
                session_date=s_date,
                fills=fills,
                intents=intents_all,
                witness_row=w_row,
                close_seqs=close_seqs,
                cas_root=cas_root,
                reg=reg,
                defects=defects,
            )

        if "offline_exercise" in run_classes:
            cls_name = "offline"
            offline_sessions.append(sid)
        elif "plumbing" in run_classes:
            cls_name = "plumbing"
            plumbing_sessions.append(sid)
        elif first_abort_seq is not None and (min_seq >= first_abort_seq or aborts_list or any(c.get("outcome") == "aborted" for c in closes)):
            cls_name = "aborted"
            aborted_sessions.append(sid)
        elif is_sl9_excluded:
            cls_name = "excluded"
            excluded_sessions.append(sid)
        elif pause_active_during.get(sid) or any(c.get("outcome") == "paused" for c in closes):
            cls_name = "paused"
            paused_sessions.append(sid)
        elif not (kinds & _DECIDE_KINDS):
            cls_name = "operator_day"
            other_non_qualifying.append(sid)
        elif not close_ok:
            cls_name = "unclosed"
            other_non_qualifying.append(sid)
        elif not has_witness:
            cls_name = "no_witness"
            other_non_qualifying.append(sid)
        elif cas_incomplete:
            cls_name = "cas_evidence_incomplete"
            cas_incomplete_sessions.append(sid)
        elif mut_ok is not True:
            cls_name = "non_qualifying"
            other_non_qualifying.append(sid)
        else:
            cls_name = "qualifying"
            qualifying_sessions.append(sid)

        session_rows.append(
            SessionSummary(
                session_id=sid,
                session_date=s_date_str,
                classification=cls_name,
                signals_status=sig_status,
                attempts=len(fills) or len(attempts),
                k1_outcomes=k_counts[1],
                k2_outcomes=k_counts[2],
                k3_outcomes=k_counts[3],
                k1_fill_k3_miss=k1_fill_k3_miss,
                inconclusive_by_code=inc_by_code,
                recomputed_cost_max=cost_max,
                preview_drift_intents=preview_drift,
                signal_replay_status=sig_replay,
                pauses=pauses_list,
                aborts=aborts_list,
                option_b_events=opt_b,
                zero_mutation_qualifying=mut_ok,
                cas_note=cas_note,
            )
        )

    qualifying_set = set(qualifying_sessions)
    open_lots: dict[str, list[list[Any]]] = {}
    filled_entries: set[str] = set()
    completed_exits: set[str] = set()
    for side, iid, isin, delta, remaining, verified_leg, sids in booking_lot_events:
        all_qualifying = bool(sids) and all(s in qualifying_set for s in sids)
        if side == "BUY":
            is_qual_entry = verified_leg == "entry" and all_qualifying
            if is_qual_entry:
                filled_entries.add(iid)
            open_lots.setdefault(isin, []).append([delta, is_qual_entry])
        elif side == "SELL":
            lots = open_lots.get(isin, [])
            to_consume = delta
            consumed_qualifying = Decimal("0")
            consumed_non_qualifying = Decimal("0")
            while to_consume > 0 and lots:
                lot = lots[0]
                take = min(lot[0], to_consume)
                if lot[1]:
                    consumed_qualifying += take
                else:
                    consumed_non_qualifying += take
                lot[0] -= take
                to_consume -= take
                if lot[0] == 0:
                    lots.pop(0)
            if remaining == 0 and not lots:
                open_lots.pop(isin, None)
            if (
                verified_leg == "verified_exit"
                and all_qualifying
                and remaining == 0
                and to_consume == 0
                and consumed_qualifying > 0
                and consumed_non_qualifying == 0
            ):
                completed_exits.add(isin)
    all_booked_k3 = len(filled_entries)

    attempted_sessions = len(qualifying_sessions) + len(cas_incomplete_sessions)
    if attempted_sessions >= D15_WATCHDOG_ATTEMPTED_SESSIONS and all_booked_k3 == 0 and all_inconclusive_attempts > 0:
        defects.append(FILL_MODEL_ZERO_COVERAGE)

    if len(qualifying_sessions) < MIN_QUALIFYING_SESSIONS:
        defects.append("qualifying_duration_not_met")
    if len(filled_entries) < MIN_FILLED_ENTRIES:
        defects.append("entry_coverage_not_met")
    if len(completed_exits) < MIN_COMPLETED_EXITS:
        defects.append("exit_coverage_not_met")

    replay = vm_replay.recorded_run_verdict(records)
    unique_defects = tuple(dict.fromkeys(defects))
    verdict = PASS if not unique_defects else NOT_PASS

    built_report = report_module.build_report(
        records,
        run_class=manifest.run_class,
        seq=len(records),
        head=records[-1]["entry_sha256"] if records else "0" * 64,
    )

    return AcceptanceVerdict(
        run_id=run_id,
        verdict=verdict,
        label=ACCEPTANCE_LABEL,
        d06_label=D06_LABEL,
        qualifying_sessions=tuple(qualifying_sessions),
        cas_incomplete_sessions=tuple(cas_incomplete_sessions),
        paused_sessions=tuple(paused_sessions),
        plumbing_sessions=tuple(plumbing_sessions),
        offline_sessions=tuple(offline_sessions),
        excluded_sessions=tuple(excluded_sessions),
        aborted_sessions=tuple(aborted_sessions),
        other_non_qualifying=tuple(other_non_qualifying),
        attempted_sessions=attempted_sessions,
        filled_entry_intents=tuple(sorted(filled_entries)),
        completed_exit_isins=tuple(sorted(completed_exits)),
        defects=unique_defects,
        open_cost_schedule_defects=open_cost_defects,
        replay=replay,
        session_rows=tuple(session_rows),
        marks=built_report.marks,
        account=built_report.account,
        recomputed_cash=recomputed_cash,
        recomputed_reserved=recomputed_reserved,
        recomputed_realised_pnl=recomputed_pnl,
        expected_divergences=report_module.EXPECTED_DIVERGENCES,
    )


def _assert_no_forbidden_claim(text: str) -> str:
    if FORBIDDEN_CLAIM_PHRASE in text.casefold():
        raise AcceptanceRefused("forbidden_claim_wording")
    return text


def render_shadow_report(result: AcceptanceVerdict) -> str:
    """Render ``64-SHADOW-REPORT.md`` keeping observed prices, recomputed charges, and advisory previews apart."""

    lines = [
        f"# Phase 64 Shadow Report ({result.run_id})",
        "",
        f"**Acceptance label:** {result.label}",
        f"**Claim boundary (D-06):** {result.d06_label}",
        f"**Verdict:** {result.verdict}",
        f"**D-23 replay verdict:** {result.replay.verdict}",
        f"**Assumptions:** {'; '.join(ASSUMPTION_LABELS)}",
        "",
        "## Summary",
        "",
        f"- Qualifying sessions: {len(result.qualifying_sessions)} (minimum {MIN_QUALIFYING_SESSIONS})",
        f"- Attempted sessions (D-15 watchdog, qualifying + cas_evidence_incomplete): {result.attempted_sessions}",
        f"- Filled k=3 entry intents: {len(result.filled_entry_intents)} (minimum {MIN_FILLED_ENTRIES})",
        f"- Completed exits of run-opened positions: {len(result.completed_exit_isins)} (minimum {MIN_COMPLETED_EXITS})",
        f"- `cas_evidence_incomplete`: {', '.join(result.cas_incomplete_sessions) if result.cas_incomplete_sessions else 'none'}",
        f"- Paused sessions (not counted): {', '.join(result.paused_sessions) if result.paused_sessions else 'none'}",
        f"- Plumbing sessions (not counted): {', '.join(result.plumbing_sessions) if result.plumbing_sessions else 'none'}",
        f"- Offline sessions (not counted): {', '.join(result.offline_sessions) if result.offline_sessions else 'none'}",
        f"- Excluded sessions (SL-9): {', '.join(result.excluded_sessions) if result.excluded_sessions else 'none'}",
        f"- Aborted/post-abort sessions (not counted): {', '.join(result.aborted_sessions) if result.aborted_sessions else 'none'}",
        f"- Defects: {', '.join(result.defects) if result.defects else 'none'}",
        f"- Open cost schedule defects: {', '.join(result.open_cost_schedule_defects) if result.open_cost_schedule_defects else 'none'}",
        "",
        "## Expected Divergences (D-35 / D-08)",
        "",
    ]
    for item in result.expected_divergences:
        lines.append(f"- {item}")

    lines += [
        "",
        "## Per-Session Evidence Table",
        "",
        "| Session | Class | Signals | Attempts | k=1 / k=2 / k=3 | k1-fill/k3-miss | INCONCLUSIVE | Recomputed Cost Max | Preview Drift (advisory) | Signal Replay | Pauses / Aborts / Option B | Zero-Mutation | CAS |",
        "|---|---|---|---|---|---:|---|---:|---|---|---|---|---|",
    ]
    for row in result.session_rows:
        k_summary = f"{dict(row.k1_outcomes)} / {dict(row.k2_outcomes)} / {dict(row.k3_outcomes)}"
        inc_summary = ", ".join(f"{k}={v}" for k, v in sorted(row.inconclusive_by_code.items())) or "none"
        drift = ", ".join(row.preview_drift_intents) or "none"
        events = ", ".join([*row.pauses, *row.aborts, *row.option_b_events]) or "none"
        mut_txt = "PASS" if row.zero_mutation_qualifying is True else ("FAIL" if row.zero_mutation_qualifying is False else "none")
        lines.append(
            f"| {row.session_id} | {row.classification} | {row.signals_status} | {row.attempts} | {k_summary} | "
            f"{row.k1_fill_k3_miss} | {inc_summary} | {format(row.recomputed_cost_max, 'f')} | {drift} | "
            f"{row.signal_replay_status} | {events} | {mut_txt} | {row.cas_note} |"
        )

    lines += [
        "",
        "## Observed Market Prices vs Recomputed Charges vs Advisory Previews",
        "",
        "- **Observed market prices (bhavcopy / Breeze close):**",
    ]
    if result.marks:
        for m in result.marks:
            lines.append(
                f"  - {m.as_of_date} {m.isin} ({m.symbol or '-'}): bhavcopy={m.bhavcopy_close} breeze={m.breeze_close}"
            )
    else:
        lines.append("  - none")
    lines.append("- **Recomputed charges:** priced per the pinned Phase 60 schedule (IPFT, DP, and actual broker charges are not verifiable from a shadow preview).")
    lines.append(
        f"- **Advisory previews (`preview_order`):** advisory drift rows={len(result.open_cost_schedule_defects)} open."
    )
    lines += [
        "",
        "## Account Recompute (Decimal)",
        "",
        f"- Recomputed cash: {result.recomputed_cash if result.recomputed_cash is not None else 'not_checked'}",
        f"- Recomputed reserved: {result.recomputed_reserved if result.recomputed_reserved is not None else 'not_checked'}",
        f"- Recomputed realised P&L: {result.recomputed_realised_pnl if result.recomputed_realised_pnl is not None else 'not_checked'}",
        "",
    ]
    return _assert_no_forbidden_claim("\n".join(lines))


def render_entry_gate_report(result: AcceptanceVerdict) -> str:
    """Render ``64-ENTRY-GATE-65.md`` under D-06 and D-24."""

    # D-24: the gap closes only when every run session has a D-23 PASS at one build hash.
    replay_passed = result.replay.verdict == vm_replay.PASS
    gate_line = (
        "shadow-state gap closed by the 64 D-23 replay passing"
        if replay_passed
        else "Phase 65: BLOCKED until the 64 D-23 replay passes"
    )
    status_word = "READY FOR OPERATOR SIGN-OFF (NO PHASE 65 AUTHORITY)" if replay_passed else "Phase 65 BLOCKED"

    lines = [
        f"# Phase 65 Entry Gate ({result.run_id})",
        "",
        f"**Evidence boundary (D-06):** {result.d06_label}",
        f"**Acceptance label:** {result.label}",
        f"**Phase 64 acceptance verdict:** {result.verdict}",
        f"**D-23 replay verdict:** {result.replay.verdict}",
        f"**Status:** {status_word}",
        f"**Shadow-state gate (D-24):** {gate_line}",
        "",
        "## D-10 Checklist",
        "",
        f"- Qualifying sessions >= {MIN_QUALIFYING_SESSIONS}: {len(result.qualifying_sessions)} ({'PASS' if len(result.qualifying_sessions) >= MIN_QUALIFYING_SESSIONS else 'FAIL'})",
        f"- Coverage >= {MIN_FILLED_ENTRIES} entries / {MIN_COMPLETED_EXITS} exits: {len(result.filled_entry_intents)} / {len(result.completed_exit_isins)}",
        f"- D-23 replay build hashes: {', '.join(result.replay.build_digests) if result.replay.build_digests else 'none'}",
        f"- D-23 replay reasons: {', '.join(result.replay.reasons) if result.replay.reasons else 'none'}",
        f"- Unresolved defects: {', '.join(result.defects) if result.defects else 'none'}",
        "",
        "This report grants no Phase 65 live-trading or order-execution authority.",
        "",
    ]
    return _assert_no_forbidden_claim("\n".join(lines))


__all__ = [
    "ACCEPTANCE_LABEL",
    "AcceptanceRefused",
    "AcceptanceVerdict",
    "D06_LABEL",
    "D15_WATCHDOG_ATTEMPTED_SESSIONS",
    "FILL_MODEL_ZERO_COVERAGE",
    "FORBIDDEN_CLAIM_PHRASE",
    "MIN_COMPLETED_EXITS",
    "MIN_FILLED_ENTRIES",
    "MIN_QUALIFYING_SESSIONS",
    "NOT_PASS",
    "PASS",
    "SessionSummary",
    "WitnessSessionRow",
    "evaluate_acceptance",
    "render_entry_gate_report",
    "render_shadow_report",
]
