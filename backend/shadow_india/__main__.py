"""Operator commands for the shadow runner: ``python -m shadow_india <command>``.

``status`` reads the evidence of one run and builds no runtime. ``summary`` and ``inconclusive-monitor`` do the same and
print the close report plus the D-30 window (64-04 Task 3). ``log-review`` appends one operator review.
``verify-witness`` checks a pasted witness log against the chain. ``orders-check`` reads VM state and audit only.
``vm-replay`` (64-05 Task 2b) is the D-23 replay: it builds no
runtime, no relay link and no HTTP client, loads the limits only from ``--private-dir`` and writes only ``vm_replay`` and
``replay_defect`` records (and ``64-VM-REPLAY.md`` under ``--out-dir``, when given). ``open-run``, ``decide``, ``close`` and ``hand-flatten``
build the production runtime (``runtime.production_runtime``: a read-only preflight, a relay activation with the VM key
check, then the writable opens); ``resume``, ``release-halt`` and ``release-corporate-action`` build the release runtime
(``runtime.release_runtime``: the same preflight with no relay and no calendar, then the portfolio only). Both are reached
through the ``runtime`` module attribute, so a test can replace either builder, and ``main``'s ``runtime_factory`` still
overrides both. A refusal is ``{"refused": <code>}`` with exit 1 and nothing opened for writing.

Every command that opens the evidence store opens it with the registered forbidden literals (``_forbidden_literals``): an
operator-typed ``--reason`` is the one free-text field that reaches a hash-chained record, and a literal that slips past
the pattern layer is kept forever. With no registered source the command refuses (``forbidden_literals_not_registered``)
and opens nothing. The runtime passes the same helper's result as ``forbidden=`` to its own ``EvidenceStore.open`` and
``create``.

No command authorizes, signs or sends an order. ``resume`` never clears a halt or a corporate-action pause: they are
released only by ``release-halt`` and ``release-corporate-action`` (64-09 Task A), which call nothing but
``ShadowPortfolio.release_halt`` and ``ShadowPortfolio.release_corporate_action``. Before the portfolio is built they
screen the reason and the actor (grammar, registered literals, the evidence pattern layer: ``release_halt`` resets the
latch, which stores the actor, before its evidence append) and refuse from read-only reads of the evidence and the latch
file, with no runtime factory call.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import subprocess
import sys
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Optional, Sequence, TextIO

from brokers.breeze_gateway.config import ConfigError
from brokers.breeze_gateway.errors import RelayError

from market_data.models import is_valid_isin
from pilot_data.core import canonical_sha256
from private_config.errors import PrivateConfigError
from private_config.loader import load_shadow_runtime_config, load_workspace_config
from risk_india.rules import RiskConfigError
from risk_india.state import StateUnreadable, limit_fields_from_config, read_state

from . import acceptance, policy, qualify, reconcile, report, vm_codes, vm_replay
from . import runtime as runtime_module
from .evidence import (
    GENESIS,
    EvidenceCorrupt,
    EvidenceError,
    EvidenceRefused,
    EvidenceStore,
    WitnessMismatch,
    read_records,
    validate_payload,
    verify_witness,
)
from .portfolio import PortfolioAborted, PortfolioError, ShadowPortfolio
from .runtime import (
    NO_FORBIDDEN_SOURCE,  # noqa: F401 (re-exported: the CLI's public names)
    ForbiddenLiteralsRefused,
    RuntimeRefused,
    _default_forbidden_literals,  # noqa: F401
    _forbidden_literals,
)
from .runner import (
    DecideRefused,
    OpenRunRefused,
    ReplayEnforcementSink,
    ShadowRunner,
    session_id_for,
)

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_ABORTED = 3
NOT_WIRED = "production_runtime_not_wired"
REPLAY_COMMAND = "vm-replay"
REPLAY_REPORT = "64-VM-REPLAY.md"
RELEASE_COMMANDS = ("release-halt", "release-corporate-action")
# An operator name written to the latch: lowercase ASCII, short. ``\Z`` so a trailing newline does not pass.
_ACTOR = re.compile(r"[a-z][a-z0-9_.-]{0,31}\Z")


class RuntimeNotWired(Exception):
    pass


class ReplayCommandRefused(Exception):
    """``vm-replay`` refused from its arguments or the private config, before any evidence is written."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ReleaseRefused(Exception):
    """A release command refused from its arguments or a read-only read, before any runtime is built."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class OrdersCheckRefused(Exception):
    """``orders-check`` refused from its arguments, before any relay call."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _day(text: str) -> date:
    return datetime.strptime(text, "%Y-%m-%d").date()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shadow_india", description="Shadow runner operator commands.")
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start-run", help="open a qualifying run after every QP hash and predicate verifies")
    start.add_argument("--class", dest="run_class", required=True, choices=("qualifying",))
    start.add_argument("--registration", required=True, help="signed 64-COVERAGE-REGISTRATION.md")
    start.add_argument("--root", required=True, help="evidence root (outside the repository)")
    start.add_argument("--run-id", required=True)
    start.add_argument("--session", required=True, type=_day, help="session date, YYYY-MM-DD")
    start.add_argument(
        "--private-dir", default=None,
        help="private/ directory holding the india/ config files. Every command refuses without it "
             "(forbidden_literals_not_registered)",
    )
    start.add_argument(
        "--cas-procedure-version", required=True, type=int,
        help="must equal the procedure version named in the registration",
    )
    start.add_argument("--repo-root", default=None, help="repository root used for commit-pinned QP checks")
    check_reg = sub.add_parser("qualify-check", help="read-only QP hash and predicate check of a registration")
    check_reg.add_argument("--registration", required=True, help="signed 64-COVERAGE-REGISTRATION.md")
    check_reg.add_argument("--repo-root", default=None, help="repository root used for commit-pinned QP checks")
    accept = sub.add_parser("acceptance", help="evaluate a qualifying run and optionally write the two reports")
    accept.add_argument("--run", dest="run_id", required=True)
    accept.add_argument("--root", required=True, help="evidence root (outside the repository)")
    accept.add_argument("--registration", required=True)
    accept.add_argument("--log", required=True, help="witness log the operator pasted heads into")
    accept.add_argument("--ledger", required=True, help="read-only simulation ledger path")
    accept.add_argument("--cas-root", default=None, help="CAS snapshot store root")
    accept.add_argument("--repo-root", default=None)
    accept.add_argument(
        "--out-dir", default=None,
        help="write 64-SHADOW-REPORT.md and 64-ENTRY-GATE-65.md here; without it the command prints only",
    )
    for name in ("open-run", "decide", "close", "resume", "hand-flatten", "status", *RELEASE_COMMANDS):
        command = sub.add_parser(name)
        command.add_argument("--root", required=True, help="evidence root (outside the repository)")
        command.add_argument("--run-id", required=True)
        command.add_argument("--session", required=True, type=_day, help="session date, YYYY-MM-DD")
        if name in RELEASE_COMMANDS:
            command.add_argument(
                "--private-dir", required=True,
                help="private/ directory holding the india/ config files (forbidden literals, runtime, strategy, limits)",
            )
            command.add_argument("--reason", required=True, help="why the pause is released (screened, then recorded)")
        else:
            command.add_argument(
                "--private-dir", default=None,
                help="private/ directory holding the india/ config files. Every command refuses without it "
                     "(forbidden_literals_not_registered)",
            )
        if name == "open-run":
            command.add_argument(
                "--cas-procedure-version", required=True, type=int,
                help="approved CAS snapshot procedure version to pin in the run manifest",
            )
        if name == "release-halt":
            command.add_argument("--actor", required=True, help="who releases it: [a-z][a-z0-9_.-]{0,31}")
            command.add_argument(
                "--rebase-halt-anchor", action="store_true",
                help="accept the loss and restart only the -8% test (the peak never rebases); without it a release "
                     "at or below the halt line is refused halt_release_refused",
            )
        if name == "release-corporate-action":
            command.add_argument("--isin", required=True, help="the held name whose unresolved_corporate_action pause to release")
        if name in ("resume", "hand-flatten"):
            command.add_argument("--reason", required=True)
        if name == "hand-flatten":
            command.add_argument(
                "--include-corporate-action", action="store_true",
                help="also sell names with an open unresolved_corporate_action pause (default: leave them paused)",
            )
        if name == "resume":
            command.add_argument(
                "--pause-seq", type=int, action="append", dest="pause_seq", metavar="N",
                help="clear only this open pause (repeatable); without it every pause `resume` may clear is cleared",
            )
        if name == "decide":
            command.add_argument(
                "--log", default=None,
                help="witness log; a registered qualifying run refuses decide without a verified earlier row",
            )
    replay = sub.add_parser(REPLAY_COMMAND, help="D-23: replay the recorded sessions through the recorded VM build")
    replay.add_argument("--root", required=True, help="evidence root (outside the repository)")
    replay.add_argument("--run-id", required=True)
    which = replay.add_mutually_exclusive_group(required=True)
    which.add_argument("--session", type=_day, help="replay this closed session, YYYY-MM-DD")
    which.add_argument("--all", action="store_true", dest="all_sessions", help="replay every decide day of the run")
    replay.add_argument(
        "--vm-source", required=True,
        help="a checkout of the recorded VM build: its gateway/vm directory (a detached worktree at the deployed commit)",
    )
    replay.add_argument(
        "--private-dir", default=None,
        help="private/ directory holding the india/ config files; the limits are read only from here",
    )
    replay.add_argument(
        "--out-dir", default=None, help="only with --all: write 64-VM-REPLAY.md here (nothing is written without it)"
    )
    for name in ("summary", "inconclusive-monitor", "log-review", "verify-witness"):
        command = sub.add_parser(name)
        command.add_argument("--root", required=True, help="evidence root (outside the repository)")
        command.add_argument("--run-id", required=True)
        command.add_argument("--session", required=True, type=_day, help="session date, YYYY-MM-DD")
        command.add_argument(
            "--private-dir", default=None,
            help="private/ directory holding the india/ config files. Every command refuses without it "
                 "(forbidden_literals_not_registered)",
        )
        if name == "inconclusive-monitor":
            command.add_argument(
                "--fail-on-stop", action="store_true",
                help="exit 1 when a code is over the bar or an open review blocks decide",
            )
        if name == "log-review":
            command.add_argument("--code", required=True, help="the inconclusive code this line clears")
            command.add_argument("--line", required=True, help="operator review line (screened, then recorded)")
        if name == "verify-witness":
            command.add_argument("--log", required=True, help="witness log file the operator pasted heads into")
    check = sub.add_parser("orders-check", help="read VM state and audit; no mint, authorize, halt or reset")
    check.add_argument(
        "--private-dir", default=None,
        help="private/ directory holding the india/ config files (forbidden literals, runtime, the VM key id)",
    )
    check.add_argument("--after-seq", type=int, default=0, help="audit page after this seq; 0 reads every page")
    return parser


# An open pause ``policy.resume`` refuses to clear, and the typed refusal it would raise. Without ``--pause-seq`` the
# CLI clears what it can and names these, so one halt cannot keep a relay pause open forever. The release is
# ``release-halt`` for the first and ``release-corporate-action --isin`` for the second, never ``resume``.
_NOT_RESUMABLE = {
    policy.DRAWDOWN_HALT: "drawdown_resume_requires_latch",
    policy.UNRESOLVED_CORPORATE_ACTION: "corporate_action_resume_requires_portfolio",
}


def _resume(
    store: EvidenceStore, reason: str, pause_seqs: Optional[Sequence[int]], ambiguous_isins: Optional[Collection[str]] = None
) -> dict[str, Any]:
    """``ambiguous_isins`` is the portfolio's still-ambiguous set; ``None`` (no runtime) keeps an ambiguous pause open."""

    if pause_seqs:
        record = policy.resume(  # a named pause is cleared or refused, never skipped
            store, reason, pause_seqs=pause_seqs, ambiguous_isins=ambiguous_isins
        )
        return {"resumed": record["cleared_pause_seqs"], "seq": record["seq"], "skipped": []}
    state = policy.run_state(store)

    def why(pause: policy.OpenPause) -> Optional[str]:
        return _NOT_RESUMABLE.get(pause.event) or policy.ambiguous_exit_refusal(pause, ambiguous_isins)

    clearable = [p.seq for p in state.open_pauses if why(p) is None]
    skipped = [{"seq": p.seq, "event": p.event, "why": why(p)} for p in state.open_pauses if why(p) is not None]
    if not clearable:
        if skipped and not state.aborted and isinstance(reason, str) and reason.strip():
            raise policy.PolicyError(str(skipped[0]["why"]))
        record = policy.resume(store, reason)  # the typed refusal: abort, blank reason, run end, nothing open
        return {"resumed": record["cleared_pause_seqs"], "seq": record["seq"], "skipped": []}
    record = policy.resume(store, reason, pause_seqs=clearable, ambiguous_isins=ambiguous_isins)
    return {"resumed": record["cleared_pause_seqs"], "seq": record["seq"], "skipped": skipped}


def _ambiguous_isins(runtime: Any, store: EvidenceStore) -> Optional[frozenset[str]]:
    """The portfolio's still-ambiguous exit names, asked only when an ``ambiguous_exit_fill`` pause is open.

    A runtime that cannot say (``None``) keeps that pause open."""

    if not any(p.event == policy.AMBIGUOUS_EXIT_FILL for p in policy.run_state(store).open_pauses):
        return frozenset()
    return runtime.ambiguous_exit_isins()


def _resume_command(
    args: argparse.Namespace,
    runtime_factory: Optional[Callable[[argparse.Namespace], Any]],
    forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]],
) -> dict[str, Any]:
    """``resume``: the release runtime's phase 1 preflight finishes first, then the evidence store that runtime opened is
    the one the resume uses. A refused preflight leaves every evidence byte alone: no torn-tail archive, no clear."""

    _forbidden_literals(args, forbidden_source)
    runtime = (runtime_factory or _default_runtime)(args)
    try:
        store = getattr(runtime, "evidence", None)
        if not isinstance(store, EvidenceStore):  # a stand-in with no evidence store cannot be resumed through
            raise ReleaseRefused("release_requires_evidence")
        return _resume(store, args.reason, args.pause_seq, _ambiguous_isins(runtime, store))
    finally:
        _shutdown(runtime)


def _default_latch_path(args: argparse.Namespace) -> Any:
    """The run's latch file, from the runtime's read-only preflight (no relay, no calendar, nothing written)."""

    return runtime_module.release_latch_path(args)


def _screen_release_text(text: str, literals: Sequence[str]) -> None:
    """The evidence pattern layer and the registered literals over one free-text value, with no side effect.

    ``release_halt`` resets the latch before it appends its evidence record, and the latch stores the actor: a value
    only the append would refuse would already be on disk. So both values are screened here, ``resume``-shaped."""

    validate_payload("resume", {"reason": text, "cleared_pause_seqs": []}, forbidden=literals)


def _release_checks(args: argparse.Namespace, literals: Sequence[str]) -> str:
    """Steps 2 and 3 of a release: grammar, then the pre-screen. Returns the stripped reason. Reads and writes nothing."""

    reason = args.reason.strip() if isinstance(args.reason, str) else ""
    if not reason:
        raise ReleaseRefused("reason_required")
    if args.command == "release-corporate-action" and not is_valid_isin(args.isin):
        raise ReleaseRefused("isin_invalid")
    if args.command == "release-halt" and not _ACTOR.match(args.actor):
        raise ReleaseRefused("actor_invalid")
    _screen_release_text(reason, literals)
    if args.command == "release-halt":
        _screen_release_text(args.actor, literals)
    return reason


def _release_read_only_state(
    args: argparse.Namespace, latch_path_source: Optional[Callable[[argparse.Namespace], Any]]
) -> bool:
    """Step 4: refuse from read-only reads, before any runtime factory runs. Returns whether the latch holds a halt.

    No sidecar, no start state and no lock file is written: ``read_records`` and ``read_state`` only read. An
    unreadable latch is passed on, so the portfolio records ``state_corrupt`` for it."""

    latch_path = (latch_path_source or _default_latch_path)(args)
    run = policy.state_from_records(read_records(args.root, args.run_id))
    if run.aborted:
        raise policy.PolicyError("resume_refused_abort")
    releasing_halt = args.command == "release-halt"
    if releasing_halt and run.ended:
        raise policy.PolicyError("resume_refused_run_ended")
    open_pause = any(p.event == policy.DRAWDOWN_HALT for p in run.open_pauses)
    isin_scope = None if releasing_halt else f"{policy.SCOPE_ISIN}:{args.isin}"
    open_action = any(
        p.event == policy.UNRESOLVED_CORPORATE_ACTION and p.scope == isin_scope for p in run.open_pauses
    )
    try:
        latch = read_state(latch_path)
    except StateUnreadable:
        if not releasing_halt and not open_action:
            raise policy.PolicyError("nothing_to_resume") from None
        return False
    if latch is None:
        raise ReleaseRefused("latch_missing")
    # ``latch_names()`` is the latch's public read. The bare attribute is banned in this file (the source scan forbids it
    # so ``OrdersClient`` cannot be reached through it), so the flag is read by name.
    latched = "halt" in latch.latch_names()
    if releasing_halt:
        if latch.ended:
            raise policy.PolicyError("resume_refused_run_ended")
        if not latched and not open_pause:
            raise policy.PolicyError("nothing_to_resume")
    elif not open_action:
        raise policy.PolicyError("nothing_to_resume")
    return latched


def _rebased_by_last_reset(latch_path: Any) -> bool:
    """Whether the reset just written rebased the halt anchor: the latch's own last reset record, read after the reset."""

    try:
        state = read_state(latch_path)
    except StateUnreadable:
        return False
    return bool(state is not None and state.resets and state.resets[-1].rebase_halt_anchor)


def _release(
    args: argparse.Namespace,
    runtime_factory: Optional[Callable[[argparse.Namespace], Any]],
    latch_path_source: Optional[Callable[[argparse.Namespace], Any]],
    forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]],
) -> dict[str, Any]:
    literals = _forbidden_literals(args, forbidden_source)  # 1
    reason = _release_checks(args, literals)  # 2, 3
    _release_read_only_state(args, latch_path_source)  # 4
    runtime = (runtime_factory or _default_runtime)(args)  # 5
    try:
        portfolio = getattr(runtime, "portfolio", None)
        if portfolio is None:
            portfolio = getattr(getattr(runtime, "runner", runtime), "portfolio", None)
        if not isinstance(portfolio, ShadowPortfolio):  # 6: a duck-typed stand-in could clear anything
            raise ReleaseRefused("release_requires_portfolio")
        if args.command == "release-halt":  # 7
            record = portfolio.release_halt(args.actor, reason, rebase_halt_anchor=args.rebase_halt_anchor)
            kind, rebased = "halt", _rebased_by_last_reset((latch_path_source or _default_latch_path)(args))
        else:
            record = portfolio.release_corporate_action(args.isin, reason)
            kind, rebased = "corporate_action", False
    finally:
        _shutdown(runtime)
    return {
        "released": kind, "cleared_pause_seqs": list(record.get("cleared_pause_seqs", [])), "seq": record.get("seq"),
        "rebased": rebased,
    }


class EvidenceReplaySink(ReplayEnforcementSink):
    """The replay's sink over the evidence store and the policy table: hashes, counts and closed codes only."""

    def record_session(self, result: vm_replay.SessionReplay) -> int:
        body: dict[str, Any] = {
            "session_id": result.session_id, "verdict": result.verdict, "build_commit": result.build_commit,
            "build_digest": result.build_digest, "limits_sha256": result.limits_sha256,
            "mint_limits_sha256": result.mint_limits_sha256, "intents_compared": result.intents_compared,
            "no_intents": result.no_intents,
        }
        if result.divergences:
            body["divergence_reasons"] = [d.reason for d in result.divergences]
            body["divergent_intent_id"] = result.divergences[0].intent_id
        if result.defects:
            body["defects"] = list(result.defects)
        return int(self._store.append("vm_replay", body)["seq"])  # the finding every defect and pause of it links to


def _replay_limits(private_dir: Any) -> vm_replay.ReplayLimits:
    """The nine P-06 keys and the IndiaLimits file hash, from ``private_dir`` alone (no default, no environment)."""

    if private_dir is None:
        raise ReplayCommandRefused("private_dir_required")
    try:
        config = load_workspace_config(private_dir, "india", require_india_execution=True)
        fields = limit_fields_from_config(config)
    except PrivateConfigError as error:
        raise ReplayCommandRefused(f"execution_config_refused:{error.code}") from None
    except RiskConfigError:
        raise ReplayCommandRefused("limits_config_refused") from None
    return vm_replay.ReplayLimits(fields=fields, file_sha256=canonical_sha256(config.limits.model_dump(mode="json")))


def _replay_command(
    args: argparse.Namespace, forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]], out: TextIO
) -> int:
    literals = _forbidden_literals(args, forbidden_source)  # no registered source: refused before anything is read
    records = read_records(args.root, args.run_id)  # read-only: the store is opened only once a replay will write
    if policy.state_from_records(records).aborted:  # appends would raise EvidenceAborted: print the stored verdict, write nothing
        _report(args, vm_replay.recorded_run_verdict(records), out, {"aborted": "run_aborted"})
        return EXIT_ABORTED
    decide_days = vm_replay.replay_sessions(records)
    if args.all_sessions and not decide_days:  # nothing to replay and nothing to write: the verdict is replay_day_missing
        return _finish_all(args, vm_replay.recorded_run_verdict(records), out)
    session_id = decide_days[-1] if args.all_sessions else session_id_for(args.session)
    if session_id not in decide_days:  # refused before the store is opened: the open-run day and operator days are not replayed
        _print(out, {"refused": vm_replay.NOT_DECIDE_DAY})
        return EXIT_REFUSED
    store = EvidenceStore.open(args.root, run_id=args.run_id, session_id=session_id, forbidden=literals)
    sink = EvidenceReplaySink(store)
    # Stored FAILs are finished from the evidence alone, before the private config can refuse (Terra #646 r4).
    vm_replay.complete_stored(store.records(), decide_days if args.all_sessions else (session_id,), sink)
    limits = _replay_limits(args.private_dir)
    manifest_hashes = dict(store.manifest.hashes)
    vm_source = Path(args.vm_source)
    if not args.all_sessions:
        try:
            result = vm_replay.replay_session(
                store.records(), run_id=args.run_id, session_id=session_id, limits=limits,
                manifest_hashes=manifest_hashes, vm_source=vm_source, sink=sink,
            )
        except vm_replay.ReplayRefused as exc:
            _print(out, {"refused": exc.code})
            return EXIT_REFUSED
        _print(out, {
            "session": result.session_id, "verdict": result.verdict, "build_commit": result.build_commit,
            "build_digest": result.build_digest, "limits_sha256": result.limits_sha256,
            "mint_limits_sha256": result.mint_limits_sha256, "intents_compared": result.intents_compared,
            "divergences": [{"intent_id": d.intent_id, "reason": d.reason} for d in result.divergences],
            "defects": list(result.defects), "already_recorded": result.already_recorded,
        })
        return EXIT_OK if result.verdict == vm_replay.PASS else EXIT_REFUSED
    run = vm_replay.replay_run(
        store.records(), run_id=args.run_id, limits=limits, manifest_hashes=manifest_hashes, vm_source=vm_source,
        sink=sink,
    )
    return _finish_all(args, vm_replay.recorded_run_verdict(store.records(), run.refused), out)


def _report(args: argparse.Namespace, recorded: vm_replay.RunReplay, out: TextIO, extra: Optional[dict[str, Any]] = None) -> None:
    """Print the recorded D-23 verdict and, only with ``--out-dir``, write the report file."""

    if args.out_dir is not None:
        target = Path(args.out_dir)
        target.mkdir(parents=True, exist_ok=True)
        (target / REPLAY_REPORT).write_text(vm_replay.render_report(recorded), encoding="utf-8")
    _print(out, {
        **(extra or {}),
        "run": recorded.run_id, "verdict": recorded.verdict, "reasons": list(recorded.reasons),
        "sessions": len(recorded.sessions), "build_digests": list(recorded.build_digests),
        "refused": dict(sorted(recorded.refused.items())), "not_replayed": list(recorded.not_replayed),
    })


def _finish_all(args: argparse.Namespace, recorded: vm_replay.RunReplay, out: TextIO) -> int:
    _report(args, recorded, out)
    return EXIT_OK if recorded.verdict == vm_replay.PASS else EXIT_REFUSED


def _shutdown(runtime: Any) -> None:
    """Release what a runtime holds (the ledger writer, the stores, the link). Not ``close``: a runner's own ``close`` is
    the session close."""

    shutdown = getattr(runtime, "shutdown", None)
    if callable(shutdown):
        shutdown()


def _print(out: TextIO, payload: dict[str, Any]) -> None:
    out.write(json.dumps(payload, sort_keys=True, default=str) + "\n")


def _json_ready(value: Any) -> Any:
    """Decimals become plain strings. Tuples become lists so the JSON shape is stable."""

    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Mapping):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    return value


def _open_store(
    args: argparse.Namespace, forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]]
) -> EvidenceStore:
    return EvidenceStore.open(
        args.root, run_id=args.run_id, session_id=session_id_for(args.session),
        forbidden=_forbidden_literals(args, forbidden_source),
    )


def _monitor(records: Sequence[Mapping[str, Any]]) -> Any:
    """The D-30 window. The library also prints each stop line; the command's stdout is the JSON."""

    with contextlib.redirect_stdout(io.StringIO()):
        return reconcile.summary(records)


def _summary_payload(
    args: argparse.Namespace, forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]]
) -> dict[str, Any]:
    store = _open_store(args, forbidden_source)
    records = store.records()
    seq, head = store.head()
    built = report.build_report(records, run_class=store.manifest.run_class, seq=seq, head=head)
    monitor = _monitor(records)
    body = _json_ready(asdict(built))
    return {
        "summary": body["summary"],
        "header": body["header"],
        "symbol_days": body["symbol_days"],
        "attempts": body["attempts"],
        "marks": body["marks"],
        "account": body["account"],
        "window_sessions": list(monitor.window_sessions),
        "listed_decide_only": list(monitor.listed_decide_only),
        "stop_lines": list(monitor.stop_lines),
        "codes": _json_ready([asdict(row) for row in monitor.codes]),
    }


def _monitor_payload(
    args: argparse.Namespace, forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]]
) -> dict[str, Any]:
    store = _open_store(args, forbidden_source)
    records = store.records()
    state = policy.run_state(store)
    monitor = _monitor(records)
    return {
        "window_sessions": list(monitor.window_sessions),
        "listed_decide_only": list(monitor.listed_decide_only),
        "stop_lines": list(monitor.stop_lines),
        "open_review_codes": reconcile.open_review_codes(records),
        "blocked_for_decide": reconcile.refusal_for_decide(records) is not None or state.aborted,
        "codes": _json_ready([asdict(row) for row in monitor.codes]),
    }


def _log_review_command(
    args: argparse.Namespace, forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]]
) -> dict[str, Any]:
    store = _open_store(args, forbidden_source)
    return dict(reconcile.log_review(store, args.code, args.line))


def _relay_reader(args: argparse.Namespace) -> tuple[Any, Any]:
    """The production read path: registered runtime config, then one relay activation. The caller closes the link."""

    try:
        runtime_cfg = load_shadow_runtime_config(args.private_dir)
    except PrivateConfigError as error:
        raise RuntimeRefused(f"runtime_config_refused:{error.code}") from None
    link, loader, owned = runtime_module._link_and_loader(None, None)
    try:
        if loader is not None:
            try:
                loader()
            except ConfigError as error:
                raise RuntimeRefused(f"relay_config_refused:{error.code}") from None
        client = runtime_module.activate_relay(link, runtime_cfg.vm_key_id)
    except BaseException:
        if owned:
            link.close()
        raise
    return client, link if owned else None


def _vm_state(client: Any) -> Any:
    reader = getattr(client, "orders_state", None)
    if not callable(reader):
        reader = client.state
    return reader()


def _vm_audit(client: Any, after_seq: int) -> Sequence[Any]:
    if after_seq:
        return client.audit(after_seq)
    return client.audit_all()


def _decision_row(entry: Any) -> dict[str, Any]:
    """Names, numbers, ids and codes. The raw audit body stays on the VM side of this command."""

    if isinstance(entry, Mapping):
        seq, decision, intent_id, codes = entry.get("seq"), entry.get("decision"), entry.get("intent_id"), entry.get("codes")
    else:
        seq, decision, intent_id, codes = entry.seq, entry.decision, entry.intent_id, entry.codes
    if not isinstance(intent_id, str) or not intent_id:
        intent_id = None
    clean = [code for code in (codes or ()) if isinstance(code, str)]
    return {
        "seq": int(seq),
        "decision": decision if isinstance(decision, str) else "",
        "intent_id": intent_id,
        "codes": clean,
    }


def _orders_view(client: Any, after_seq: int) -> dict[str, Any]:
    state = _vm_state(client)
    entries = tuple(_vm_audit(client, after_seq))
    rows = [_decision_row(entry) for entry in entries]
    if isinstance(state, Mapping):
        raw_latches = state.get("latches")
        halted = state.get("halted")
        mismatch = state.get("account_mismatch")
        kill = state.get("kill")
    else:
        raw_latches = getattr(state, "latches", None)
        halted = getattr(state, "halted", None)
        mismatch = getattr(state, "account_mismatch", None)
        kill = getattr(state, "kill", None)
    latches = [name for name in (raw_latches or ()) if isinstance(name, str)]
    if not isinstance(halted, bool):
        halted = "halt" in latches or "mac_halt" in latches
    if not isinstance(mismatch, bool):
        mismatch = "account_mismatch" in latches
    if not isinstance(kill, str) or not kill:
        kill = "unknown"
    return {
        "kill": kill,
        "halted": halted,
        "account_mismatch": mismatch,
        "latches": latches,
        "audit_count": len(rows),
        "latest_seq": max((row["seq"] for row in rows), default=0),
        "decisions": rows,
    }


def _orders_check(
    args: argparse.Namespace,
    factory: Optional[Callable[[argparse.Namespace], Any]],
    forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]],
) -> dict[str, Any]:
    _forbidden_literals(args, forbidden_source)
    if isinstance(args.after_seq, bool) or not isinstance(args.after_seq, int) or args.after_seq < 0:
        raise OrdersCheckRefused("after_seq_invalid")
    link = None
    try:
        if factory is not None:
            client = factory(args)
        else:
            client, link = _relay_reader(args)
        return _orders_view(client, args.after_seq)
    finally:
        if link is not None:
            link.close()


def _verify_witness_command(
    args: argparse.Namespace, forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]]
) -> dict[str, Any]:
    _open_store(args, forbidden_source)  # registered literals, then the chain, before the pasted log is trusted
    path = Path(args.log)
    try:
        log_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise EvidenceRefused("witness_log_unreadable") from None
    heads = verify_witness(args.root, args.run_id, log_text)
    return {"verified": len(heads), "heads": [[seq, head] for seq, head in heads]}


def _repo_root(args: argparse.Namespace) -> Path:
    raw = getattr(args, "repo_root", None)
    return Path(raw).resolve() if raw else Path.cwd().resolve()


def _git_checkers(repo_root: Path) -> dict[str, Any]:
    """Commit-pinned QP checks. ``qualify.py`` stays pure; this edge may call git."""

    def ancestor(ancestor_sha: str, descendant_sha: str) -> bool:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
            check=False, capture_output=True,
        )
        return completed.returncode == 0

    def commit_file(commit: str, rel_path: str) -> bytes | None:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{commit}:{rel_path}"],
            check=False, capture_output=True,
        )
        return completed.stdout if completed.returncode == 0 else None

    def route_present(commit: str) -> bool:
        blob = commit_file(commit, "gateway/vm/gateway_vm/app.py")
        return blob is not None and b"/v1/bars/intraday" in blob

    return {"repo_root": repo_root, "ancestor_checker": ancestor, "commit_file_fn": commit_file, "route_checker": route_present}


def _qualify_check_command(args: argparse.Namespace) -> dict[str, Any]:
    verified = qualify.verify_registration(Path(args.registration), **_git_checkers(_repo_root(args)))
    return {
        "status": "PASS",
        "registration_sha256": verified.registration_sha256,
        "cas_procedure_version": verified.cas_procedure_version,
        "schedule_version": verified.schedule_version,
        "u24_status": verified.u24_status,
    }


def _acceptance_command(args: argparse.Namespace, out: TextIO) -> int:
    result = acceptance.evaluate_acceptance(
        root=Path(args.root),
        run_id=args.run_id,
        registration_path=Path(args.registration),
        witness_log_path=Path(args.log),
        cas_root=Path(args.cas_root) if args.cas_root else None,
        ledger_path=Path(args.ledger),
        **_git_checkers(_repo_root(args)),
    )
    shadow = acceptance.render_shadow_report(result)
    gate = acceptance.render_entry_gate_report(result)
    if args.out_dir is not None:
        target = Path(args.out_dir)
        target.mkdir(parents=True, exist_ok=True)
        (target / "64-SHADOW-REPORT.md").write_text(shadow, encoding="utf-8")
        (target / "64-ENTRY-GATE-65.md").write_text(gate, encoding="utf-8")
    _print(out, {
        "run": result.run_id, "verdict": result.verdict, "label": result.label,
        "d06_label": result.d06_label, "qualifying_sessions": list(result.qualifying_sessions),
        "defects": list(result.defects), "replay": result.replay.verdict,
    })
    return EXIT_OK if result.verdict == acceptance.PASS else EXIT_REFUSED


def _start_run_command(
    args: argparse.Namespace,
    runtime_factory: Optional[Callable[[argparse.Namespace], Any]],
    forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]],
) -> dict[str, Any]:
    if args.run_class != "qualifying":
        raise qualify.QualifyRefused("bad_run_class", field="run_class")
    verified = qualify.verify_registration(Path(args.registration), **_git_checkers(_repo_root(args)))
    if args.cas_procedure_version != verified.cas_procedure_version:
        raise qualify.QualifyRefused("cas_procedure_version_mismatch", field="cas_procedure_version")
    literals = _forbidden_literals(args, forbidden_source)
    if runtime_factory is not None:
        runtime = runtime_factory(args)
        try:
            starter = getattr(runtime, "start_run", None)
            if callable(starter):
                return dict(starter())
            raise qualify.QualifyRefused("start_run_runtime_missing", field="runtime")
        finally:
            _shutdown(runtime)
    open_args = argparse.Namespace(
        command="open-run",
        root=args.root,
        run_id=args.run_id,
        session=args.session,
        private_dir=args.private_dir,
        cas_procedure_version=args.cas_procedure_version,
        forbidden_source=forbidden_source,
    )
    runtime = runtime_module.production_runtime(open_args)
    try:
        pre = runtime._pre
        if runtime._build is None:
            raise RuntimeRefused("vm_build_unavailable")
        from risk_india.state import limits_from_config
        mint_limits_sha256 = limits_from_config(pre.exec_config).sha256
        store = runtime_module.PilotDataStore(pre.session_store_root, workspace="india")
        try:
            pins = runtime_module.LiveTablePins()
            inputs = runtime_module._inputs(pre, store, pins)
            hashes = {
                **inputs.current_hashes(),
                "cas_procedure_spec": verified.spec_sha256,
                "cas_procedure_impl": verified.impl_sha256,
            }
            if hashes.get("params_sha256") != verified.params_sha256 or hashes.get("dataset_sha256") != verified.dataset_sha256:
                raise qualify.QualifyRefused("QP_1_NOT_MET", field="params_sha256")
            if (pre.root / pre.run_id).exists():
                raise qualify.QualifyRefused("run_exists", field="run_id")
            qualify.check_no_unresolved_aborts(pre.root, verified.resolved_aborts)
            from .admission import open_simulation_ledger, simulation_ledger_path
            ledger = open_simulation_ledger(pre.sim_root, pre.run_id, pre.seed)
            try:
                audit = runtime._orders.audit_all()
                base_seq, base_sha = (audit[-1].seq, audit[-1].entry_sha256) if audit else (0, GENESIS)
                identity = runtime._build
                evidence, _reg = qualify.start_run(
                    pre.root,
                    run_id=pre.run_id,
                    session_date=pre.run_start_session,
                    registration_path=Path(args.registration),
                    hashes=hashes,
                    audit_base_seq=base_seq,
                    audit_base_sha256=base_sha,
                    window_start=pre.window_start,
                    build_commit=identity.commit,
                    orders_sha256=identity.orders_sha256,
                    build_digest=identity.digest,
                    mint_limits_sha256=mint_limits_sha256,
                    requested_cas_procedure_version=args.cas_procedure_version,
                    ledger_path=simulation_ledger_path(pre.sim_root, pre.run_id),
                    forbidden=literals,
                    **_git_checkers(_repo_root(args)),
                )
            finally:
                ledger.close()
            return {
                "opened": pre.run_id, "run_class": "qualifying",
                "registration_sha256": verified.registration_sha256,
                "records": evidence.head()[0],
            }
        finally:
            store.close()
    finally:
        _shutdown(runtime)


def _default_runtime(args: argparse.Namespace) -> Any:
    """The production builders, reached through the ``runtime`` module attribute so a test can replace either."""

    if args.command in ("resume", *RELEASE_COMMANDS):
        return runtime_module.release_runtime(args)
    return runtime_module.production_runtime(args)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    runtime_factory: Optional[Callable[[argparse.Namespace], Any]] = None,
    forbidden_source: Optional[Callable[[argparse.Namespace], Sequence[str]]] = None,
    latch_path_source: Optional[Callable[[argparse.Namespace], Any]] = None,
    orders_client_factory: Optional[Callable[[argparse.Namespace], Any]] = None,
    out: Optional[TextIO] = None,
) -> int:
    out = out or sys.stdout
    try:
        parser = _parser()
        args = parser.parse_args(argv)
        if args.command == REPLAY_COMMAND and args.out_dir is not None and not args.all_sessions:
            parser.error("--out-dir is only valid with --all")  # not silently ignored: usage error, exit 2
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else EXIT_OK
    args.forbidden_source = forbidden_source  # the runtime's own preflight reads the literals through the same seam
    runtime: Any = None
    try:
        if args.command == "resume":
            _print(out, _resume_command(args, runtime_factory, forbidden_source))
            return EXIT_OK
        if args.command == REPLAY_COMMAND:
            return _replay_command(args, forbidden_source, out)
        if args.command == "summary":
            _print(out, _summary_payload(args, forbidden_source))
            return EXIT_OK
        if args.command == "inconclusive-monitor":
            payload = _monitor_payload(args, forbidden_source)
            _print(out, payload)
            if args.fail_on_stop and (payload["blocked_for_decide"] or payload["stop_lines"]):
                return EXIT_REFUSED
            return EXIT_OK
        if args.command == "log-review":
            _print(out, _log_review_command(args, forbidden_source))
            return EXIT_OK
        if args.command == "orders-check":
            _print(out, _orders_check(args, orders_client_factory, forbidden_source))
            return EXIT_OK
        if args.command == "verify-witness":
            _print(out, _verify_witness_command(args, forbidden_source))
            return EXIT_OK
        if args.command == "qualify-check":
            _print(out, _qualify_check_command(args))
            return EXIT_OK
        if args.command == "acceptance":
            return _acceptance_command(args, out)
        if args.command == "start-run":
            _print(out, _start_run_command(args, runtime_factory, forbidden_source))
            return EXIT_OK
        if args.command == "status":
            store = EvidenceStore.open(
                args.root, run_id=args.run_id, session_id=session_id_for(args.session),
                forbidden=_forbidden_literals(args, forbidden_source),
            )
            state = policy.run_state(store)
            seq, head = store.head()
            _print(out, {
                "aborted": list(state.abort_events), "ended": list(state.ended_events),
                "open_pauses": [{"seq": p.seq, "event": p.event, "scope": p.scope} for p in state.open_pauses],
                "records": seq, "head": head,
            })
            return EXIT_OK
        if args.command in RELEASE_COMMANDS:
            _print(out, _release(args, runtime_factory, latch_path_source, forbidden_source))
            return EXIT_OK
        runtime = (runtime_factory or _default_runtime)(args)
        runner: ShadowRunner = runtime.runner if hasattr(runtime, "runner") else runtime
        if args.command == "decide" and getattr(args, "log", None):
            runner._witness_log_path = Path(args.log)
        if args.command == "decide":
            report = runner.decide(args.session)
            decided = {"status": report.status, "stopped": report.stopped, "intents": report.intents,
                       "skipped": report.skipped, "marked": report.marked}
            gaps = getattr(runtime, "reference_gaps", None)
            if gaps:  # a name the reference prices could not give a close for: said, never guessed
                decided["reference_gaps"] = gaps
            _print(out, decided)
            return EXIT_ABORTED if report.status == "aborted" else EXIT_OK
        if args.command == "close":
            closed = runner.close(args.session)
            _print(out, {
                "outcome": closed.outcome, "released": closed.released, "witness": closed.witness,
                "summary": closed.summary,
            })
            return EXIT_ABORTED if closed.outcome == "aborted" else EXIT_OK
        if args.command == "hand-flatten":
            report = runner.hand_flatten(
                args.session, args.reason, include_corporate_action=args.include_corporate_action
            )
            _print(out, {"status": report.status, "stopped": report.stopped, "intents": report.intents,
                         "skipped": report.skipped})
            return EXIT_ABORTED if report.status == "aborted" else EXIT_OK
        if args.command == "open-run":
            _print(out, {"opened": runtime.open_run()})
            return EXIT_OK
    except RuntimeNotWired as exc:
        _print(out, {"refused": str(exc)})
        return EXIT_REFUSED
    except (ForbiddenLiteralsRefused, RuntimeRefused) as exc:
        _print(out, {"refused": exc.code})
        return EXIT_REFUSED
    except PortfolioAborted as exc:  # the portfolio recorded an abort event: terminal, exit 3
        _print(out, {"aborted": exc.code})
        return EXIT_ABORTED
    except PortfolioError as exc:
        _print(out, {"refused": exc.code})
        return EXIT_REFUSED
    except (
        DecideRefused, OpenRunRefused, ReleaseRefused, ReplayCommandRefused, OrdersCheckRefused,
        reconcile.ReviewRefused, policy.PolicyError, qualify.QualifyRefused, acceptance.AcceptanceRefused,
        WitnessMismatch,
    ) as exc:
        _print(out, {"refused": exc.code})
        return EXIT_ABORTED if exc.code == "run_aborted" else EXIT_REFUSED
    except policy.RunAborted:
        _print(out, {"refused": "run_aborted"})
        return EXIT_ABORTED
    except RelayError as error:  # a relay failure nothing recorded (the runner pauses on its own reads): typed, never a traceback
        verdict = vm_codes.classify_error(error)
        _print(out, {"refused": "relay_error", "event": verdict.event, "code": verdict.code, "status": verdict.status})
        return EXIT_ABORTED if verdict.kind == vm_codes.ABORT else EXIT_REFUSED
    except EvidenceCorrupt as exc:
        _print(out, {"aborted": exc.code})
        return EXIT_ABORTED
    except EvidenceError as exc:
        _print(out, {"refused": exc.code})
        return EXIT_REFUSED
    finally:
        _shutdown(runtime)
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
