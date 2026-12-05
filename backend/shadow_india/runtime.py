"""The production shadow runtime (64-09 Task B): the edge that builds a ``ShadowRunner`` from files and a relay link.

Everything the runner and the CLI took as a seam is wired here and nowhere else. This module is an edge module: it may
import the execution spine, and it is the only place that opens the relay link, the session store and the ledger for a
real run. It sends no order. The one order call the runner makes is the mint ``POST /v1/orders/intents``, answered by
the VM's kill flag, and nothing here authorizes, halts, signs or loads a key.

Three phases, in this order, and no later phase starts before the earlier one passed:

1. **Local preflight, read-only.** Every file a run reads is read, bound to the others and checked: the forbidden
   literals, ``private/india/shadow_runtime.json``, the strategy and execution configs, the pinned calendar, the frozen
   dataset, the seeded session store (read-only) and its seed report, the instruments, the live table pins, the
   evidence of an existing run, and the simulation ledger on a read-only probe. No relay call, no writable open, no
   directory is made. A refusal here leaves every byte on disk as it was, a torn evidence tail included.
2. **Relay activation** (open-run, decide, close, hand-flatten only). ``link.client()``, then ``link.orders()``, then
   one ``orders.current_key()`` read compared byte for byte with the key id the runtime config names, then one
   ``orders.current_build()`` read (the deployed VM build, 64-05 Task 2b). It writes no Mac file. The VM's own mint
   check stays the second line.
3. **Writable opens.** Every ``EvidenceStore.open`` and ``create`` here passes ``forbidden=`` from the same helper the
   CLI uses.

A refusal is a ``RuntimeRefused`` with a closed code: never a path, a value, an account id or a key id.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from brokers.breeze_gateway.client import RelayClient
from brokers.breeze_gateway.config import ConfigError, load_gateway_config
from brokers.breeze_gateway.errors import (
    OrdersBuildUnstamped,
    OrdersKeyRouteUnavailable,
    RelayError,
    TunnelError,
    UpstreamError,
)
from costs.contract_note import PREVIEW_ORDER_LINE_MAP
from costs.fills import BandUnavailable, PriceBand
from costs.intraday_fills import BhavcopyDay, IntradayEvidence, MinuteBar, load_intraday_scenarios
from costs.schedule import load_schedule_set
from costs.ticks import InstrumentClass, TickSizeUnavailable, resolve_nse_cash_tick
from brokers.breeze_gateway.india_quote import QuoteUnavailable, RelayQuoteSource, parse_quote
from brokers.breeze_gateway.orders import OrdersClient, OrdersProtocolError, RelayLink, VmBuild
from execution.india_guard import IndiaAdmissionGuard, IndiaInstrumentMap, IndiaQuoteEvidence
from execution.ledger import SimulationProbeRefused, probe_simulation_ledger
from execution.models import Workspace
from pilot_data.bhavcopy import NON_REGULAR_SERIES, primary_bars_on
from pilot_data.core import PilotDataError
from pilot_data.corporate_actions import events_for_symbol
from pilot_data.dataset import verify_dataset
from pilot_data.models import CrossCheckTolerances
from pilot_data.nse_calendar import PinnedCalendar, load_pinned_calendar
from pilot_data.price_bands import band_for_upcoming_session
from pilot_data.session_store import SeedReport, load_seed_report
from pilot_data.store import PilotDataStore
from pilot_data.targets import TargetMember
from pilot_data.universe import UniversePolicy
from private_config.errors import PrivateConfigError
from private_config.loader import load_shadow_forbidden_literals, load_shadow_runtime_config, load_workspace_config
from private_config.schemas import ShadowRuntime
from risk_india import rules
from risk_india.rules import RiskConfigError
from risk_india.state import StateUnreadable, limits_from_config, read_state, state_path_for

from . import policy
from .admission import (
    MIN_QUOTE_SAMPLES,
    QuoteSample,
    open_simulation_ledger,
    simulation_init,
    simulation_ledger_path,
)
from .evidence import EvidenceStore, read_manifest, read_records
from .fills_port import CloseAttempt, IntradayFillPort
from .portfolio import Instrument, PortfolioError, ShadowPortfolio
from .runner import (
    DecideRefused,
    LiveTablePins,
    NoPostSubmissionEvidence,
    OpenRunRefused,
    RunnerPorts,
    ShadowRunner,
    VmBuildRefused,
    VmIdentity,
    assemble,
    checked_build,
    open_run,
    require_manifest_cas_procedure,
    require_open_run_cas_procedure,
    session_id_for,
)
from .signals import (
    SignalInputs,
    SignalsError,
    StrategyConfig,
    load_strategy_config,
    previous_session,
    verify_session_signals,
)

NO_FORBIDDEN_SOURCE = "forbidden_literals_not_registered"
PREFLIGHT_ATTR = "shadow_preflight"
RELAY_COMMANDS = ("open-run", "decide", "close", "hand-flatten")
STRUCTURAL_KINDS = ("split", "bonus")


class RuntimeRefused(Exception):
    """A preflight, activation or open refused. ``code`` is a closed word and never carries a value or a path."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ForbiddenLiteralsRefused(Exception):
    """No usable registered forbidden literals: the evidence store is not opened."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --- the forbidden literals: one helper for the CLI and the runtime -------------------------------------------------


def _default_forbidden_literals(args: argparse.Namespace) -> Sequence[str]:
    """The registered literals from ``<private-dir>/india/shadow_forbidden.json`` through the fail-closed loader."""

    private_dir = getattr(args, "private_dir", None)
    if private_dir is None:
        raise ForbiddenLiteralsRefused(NO_FORBIDDEN_SOURCE)
    try:
        return load_shadow_forbidden_literals(private_dir)
    except PrivateConfigError as error:
        raise ForbiddenLiteralsRefused(f"forbidden_literals_refused:{error.code}") from None


def _forbidden_literals(
    args: argparse.Namespace, source: Optional[Callable[[argparse.Namespace], Sequence[str]]] = None
) -> tuple[str, ...]:
    """The literals every ``EvidenceStore.open`` and ``create`` passes as ``forbidden=``. Never empty.

    ``source`` is the explicit seam for a test or the operator's own wrapper. It does not bypass the empty check."""

    literals = tuple((source or _default_forbidden_literals)(args))
    if not literals or not all(isinstance(item, str) and item for item in literals):
        raise ForbiddenLiteralsRefused("forbidden_literals_empty")
    return literals


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# --- the preflight result -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Preflight:
    """What phase 1 learned. It holds values from private files, so its repr names none of them."""

    command: str
    root: Path
    run_id: str
    session: date
    literals: tuple[str, ...]
    runtime: ShadowRuntime
    strategy: StrategyConfig
    exec_config: Any
    calendar: Optional[PinnedCalendar]
    dataset_sha256: str
    report: SeedReport
    instruments: tuple[Instrument, ...]
    members: Mapping[str, TargetMember]
    window_start: date
    run_start_session: date
    sim_root: Path
    ledger_path: Path
    latch_path: Path
    seed: Decimal
    session_store_root: Path
    cas_procedure_version: Optional[int] = None
    gateway_loader: Optional[Callable[[], Any]] = field(default=None, repr=False)

    def __repr__(self) -> str:
        return "Preflight(<private values omitted>)"


def _refuse(code: str) -> RuntimeRefused:
    return RuntimeRefused(code)


def _preflight_seed(store: PilotDataStore, root: Path, manifest: Any, window_start: date) -> SeedReport:
    """Bind the seed report to the dataset and the session store. Reads only."""

    if not store.table_exists("session_store_seeds"):
        raise _refuse("not_a_session_store")
    try:
        report = load_seed_report(root)
    except PilotDataError as error:
        raise _refuse(f"seed_refused:{error.code}") from None
    rows = store.query("SELECT seed_report_sha256, dataset_sha256, window_start FROM session_store_seeds")
    recorded = [row for row in rows if str(row[0]) == report.report_sha256]
    if not recorded:
        raise _refuse("seed_report_unrecorded")
    if report.dataset_sha256 != manifest.dataset_sha256 or any(
        str(row[1]) != manifest.dataset_sha256 for row in rows
    ):
        raise _refuse("seed_dataset_mismatch")
    if report.targets_sha256 != manifest.targets_sha256 or report.targets.target_sha256 != manifest.targets_sha256:
        raise _refuse("seed_targets_mismatch")
    # Equality, not a range: the seeded session store was cut at exactly this window start (the strategy's own window
    # and the as-of cutoff on the member lists), so a config one day inside the seeded window reads a different store.
    if report.window_start != window_start or any(row[2] != window_start for row in recorded):
        raise _refuse("window_start_not_seeded")
    return report


def _instruments(report: SeedReport) -> tuple[tuple[Instrument, ...], dict[str, TargetMember]]:
    built: list[Instrument] = []
    members: dict[str, TargetMember] = {}
    for member in report.targets.members:
        try:
            built.append(Instrument(member.anchor_isin, member.nse_symbol, member.stock_code))
        except PortfolioError:
            raise _refuse("instrument_invalid") from None
        members[member.anchor_isin] = member
    for index in ("isin", "symbol", "stock_code"):
        values = [getattr(item, index) for item in built]
        if len(set(values)) != len(values):
            raise _refuse("instrument_mapping_conflict")
    return tuple(built), members


def _run_start(root: Path, run_id: str, window_start: date) -> tuple[date, dict[str, Any]]:
    """The recorded ``run_start`` of an existing run, bound to the config. A restart cannot move it."""

    run_dir = Path(root) / run_id
    if not run_dir.is_dir():
        raise _refuse("run_not_opened")
    start = next((r for r in read_records(root, run_id) if r.get("kind") == "run_start"), None)
    if start is None:
        raise _refuse("run_not_opened")
    try:
        started = date.fromisoformat(str(start["run_start_session"]))
        recorded_window = date.fromisoformat(str(start["window_start"]))
    except (KeyError, ValueError):
        raise _refuse("run_start_mismatch") from None
    if recorded_window != window_start or start.get("session_id") != session_id_for(started):
        raise _refuse("run_start_mismatch")
    return started, start


def preflight(
    args: argparse.Namespace,
    *,
    relay: bool,
    calendar: bool,
    gateway_loader: Optional[Callable[[], Any]] = None,
) -> Preflight:
    """Phase 1: read-only. Nothing is written, made or opened for writing, and no relay call is made."""

    literals = _forbidden_literals(args, getattr(args, "forbidden_source", None))  # 1
    private_dir = getattr(args, "private_dir", None)
    try:
        runtime = load_shadow_runtime_config(private_dir)  # 2
    except PrivateConfigError as error:
        raise _refuse(f"runtime_config_refused:{error.code}") from None
    try:
        strategy = load_strategy_config(private_dir)  # 3
    except SignalsError as error:
        raise _refuse(str(error)) from None
    try:
        exec_config = load_workspace_config(private_dir, "india", require_india_execution=True)  # 4
    except PrivateConfigError as error:
        raise _refuse(f"execution_config_refused:{error.code}") from None
    pinned: Optional[PinnedCalendar] = None
    if calendar:  # 5
        try:
            pinned = load_pinned_calendar(Path(runtime.calendar_path), expected_sha256=runtime.calendar_sha256)
        except PilotDataError as error:
            raise _refuse(error.code) from None
        if pinned is None:
            raise _refuse("calendar_unpinned")
    try:
        manifest = verify_dataset(Path(runtime.dataset_dir), workspace="india")  # 6
    except PilotDataError as error:
        raise _refuse(f"dataset_refused:{error.code}") from None
    session_root = Path(runtime.session_store_root)  # 7, 8
    try:
        store = PilotDataStore(session_root, workspace="india", read_only=True)
    except PilotDataError as error:
        raise _refuse("session_store_missing" if error.code == "store_missing" else "session_store_refused") from None
    except Exception:  # a file that is not a database: the engine's own error, never a path
        raise _refuse("session_store_refused") from None
    try:
        report = _preflight_seed(store, session_root, manifest, runtime.window_start)
    except (RuntimeRefused, PilotDataError):
        raise
    except Exception:
        raise _refuse("session_store_refused") from None
    finally:
        store.close()
    instruments, members = _instruments(report)  # 9
    try:
        pins = LiveTablePins()
        pins.tick_sha256(), pins.cost_sha256(), pins.scenario_sha256()
    except Exception:
        raise _refuse("pins_unavailable") from None
    if relay and gateway_loader is not None:  # 10
        try:
            gateway_loader()
        except ConfigError as error:
            raise _refuse(f"relay_config_refused:{error.code}") from None
    root = Path(args.root)
    sim_root = Path(runtime.simulation_root)
    ledger_path = simulation_ledger_path(sim_root, args.run_id)
    seed = Decimal(strategy.limits.capital_cap)
    cas_procedure_version: Optional[int] = None
    if args.command == "open-run":  # 11
        if (root / args.run_id).exists():
            raise _refuse("run_exists")
        cas_procedure_version = getattr(args, "cas_procedure_version", None)
        try:
            require_open_run_cas_procedure(cas_procedure_version)
        except OpenRunRefused as error:
            raise _refuse(error.code) from None
        run_start_session = args.session
    else:
        run_start_session, _ = _run_start(root, args.run_id, runtime.window_start)
        if args.command in ("decide", "close") and not policy.state_from_records(read_records(root, args.run_id)).aborted:
            try:
                require_manifest_cas_procedure(read_manifest(root, args.run_id))
            except DecideRefused as error:
                raise _refuse(error.code) from None
    if args.command == "open-run":  # 12
        if ledger_path.exists():
            raise _refuse("simulation_ledger_exists")
    else:
        if not ledger_path.exists():
            raise _refuse("simulation_ledger_missing")
        try:
            probe_simulation_ledger(
                ledger_path, workspace=Workspace.INDIA, simulation=simulation_init(args.run_id, seed)
            )
        except SimulationProbeRefused as error:
            raise _refuse(f"simulation_ledger_refused:{error.reason}") from None
    return Preflight(
        command=args.command, root=root, run_id=args.run_id, session=args.session, literals=literals,
        runtime=runtime, strategy=strategy, exec_config=exec_config, calendar=pinned,
        dataset_sha256=manifest.dataset_sha256, report=report, instruments=instruments, members=members,
        window_start=runtime.window_start, run_start_session=run_start_session, sim_root=sim_root,
        ledger_path=ledger_path, latch_path=state_path_for(ledger_path), seed=seed,
        session_store_root=session_root, cas_procedure_version=cas_procedure_version, gateway_loader=gateway_loader,
    )


def cached_preflight(
    args: argparse.Namespace,
    *,
    relay: bool,
    calendar: bool,
    gateway_loader: Optional[Callable[[], Any]] = None,
) -> Preflight:
    """Phase 1 once per invocation: the latch path source and the release runtime share one read of the files."""

    held = getattr(args, PREFLIGHT_ATTR, None)
    if held is not None and held[0] == (relay, calendar):
        return held[1]
    result = preflight(args, relay=relay, calendar=calendar, gateway_loader=gateway_loader)
    setattr(args, PREFLIGHT_ATTR, ((relay, calendar), result))
    return result


def release_latch_path(args: argparse.Namespace) -> Path:
    """The latch file of the run, from the read-only preflight (no relay, no calendar). Task A's step 4 reads it."""

    return cached_preflight(args, relay=False, calendar=False).latch_path


# --- phase 2: relay activation --------------------------------------------------------------------------------------


def activate_relay(link: RelayLink, expected_key_id: str) -> OrdersClient:
    """``link.client()``, ``link.orders()``, one ``current_key()``: the pinned key or a refusal. Writes no Mac file."""

    try:
        link.client()
    except TunnelError:
        raise _refuse("relay_unavailable") from None
    orders = link.orders()
    try:
        key_id = orders.current_key()
    except OrdersKeyRouteUnavailable:
        raise _refuse("vm_key_route_unavailable") from None
    except OrdersProtocolError:
        raise _refuse("vm_key_unreadable") from None
    if key_id != expected_key_id:
        raise _refuse("vm_key_mismatch")
    return orders


def read_vm_build(orders: OrdersClient) -> VmBuild:
    """The deployed VM build, read once, read-only and before any writable open.

    A route that is missing, a refusal, an unstamped build or a reply that does not check out is one closed refusal:
    ``vm_build_unavailable`` (or ``vm_build_unstamped``). The client already recomputed the digest; the runner's one
    recipe checks it again here.
    """

    try:
        build = orders.current_build()
    except OrdersBuildUnstamped:
        raise _refuse("vm_build_unstamped") from None
    except (RelayError, OrdersProtocolError):  # route unavailable, invalid body, relay or transport failure
        raise _refuse("vm_build_unavailable") from None
    try:
        checked_build(build)
    except VmBuildRefused:
        raise _refuse("vm_build_digest_mismatch") from None
    return build


# --- ports ----------------------------------------------------------------------------------------------------------


class _LinkHealth:
    """The relay health read, through the link's client on every call."""

    def __init__(self, link: RelayLink) -> None:
        self._link = link

    def health(self) -> Any:
        return self._link.client().health()


class RelayQuoteSamples:
    """Three relay readings of one name, each pinned to the exact bytes it parsed.

    One ``quote`` GET per sample; ``sha256(payload.body)`` must equal ``payload.sha256`` or the sample is refused
    (``UpstreamError``). ``fetched_at`` is taken once, on return, and is the evidence's ``observed_at``. The evidence is
    built from that same read as ``RelayQuoteSource.evidence`` builds it, but this class never calls ``.quote()`` or
    ``.evidence()`` (each would fetch a second body the sample's hash does not cover).
    """

    def __init__(self, link: RelayLink, *, clock: Callable[[], datetime] = _utc_now) -> None:
        self._link = link
        self._clock = clock
        self._source = RelayQuoteSource(link, clock=clock)

    def samples(self, instrument: Instrument) -> list[QuoteSample]:
        code = instrument.stock_code
        out: list[QuoteSample] = []
        references: dict[date, tuple[Decimal, date]] = {}
        for _ in range(MIN_QUOTE_SAMPLES):
            payload = self._link.client().quote(code)
            if hashlib.sha256(payload.body).hexdigest() != payload.sha256:
                raise UpstreamError(reason="quote_hash_mismatch")
            try:
                read = parse_quote(payload.body, code)
            except QuoteUnavailable as error:
                raise UpstreamError(reason=error.reason) from None
            fetched_at = self._clock()
            if read.bid is None or read.ask is None:
                raise UpstreamError(reason="quote_no_bid_ask")
            entry = self._source.master_entry(code)
            if entry is None:
                raise UpstreamError(reason="isin_unbound")
            if entry.isin != instrument.isin:
                raise UpstreamError(reason="isin_mismatch")
            if read.session_date not in references:
                try:
                    references[read.session_date] = self._source.tick_reference(code, read.session_date)
                except QuoteUnavailable as error:
                    raise UpstreamError(reason=error.reason) from None
            reference, reference_day = references[read.session_date]
            quote = rules.Quote(
                stock_code=code, isin=entry.isin, series=entry.series, ltp=read.ltp,
                lower_circuit=read.lower_circuit, upper_circuit=read.upper_circuit,
                previous_close=read.previous_close, session_date=read.session_date, tick_reference=reference,
                tick_reference_month=reference_day, bid=read.bid, ask=read.ask,
            )
            out.append(
                QuoteSample(
                    payload.sha256, fetched_at, read.bid, read.ask,
                    IndiaQuoteEvidence(quote=quote, observed_at=fetched_at),
                )
            )
        return out


class SessionStoreReference:
    """Raw closes, ADV and structural actions from the seeded session store, one identity per name.

    The identity of a name is its anchor ISIN and its anchor series (``EQ``). A bar of the same ISIN in a block,
    buy-back or T+0 series is never a close. No row gives ``close_missing`` and two or more give ``close_conflict``;
    in both the name is left out of ``closes`` and recorded in ``gaps``, never guessed. What a gap means for a mark is
    the portfolio's decision (a held name that is not frozen pauses ``mark_missing``; a frozen one keeps its carried
    mark). Nothing here reads a row dated after the session it is asked about.
    """

    def __init__(self, store: PilotDataStore, members: Mapping[str, TargetMember], adv_window: int) -> None:
        self._store = store
        self._members = dict(members)
        self._adv_window = adv_window
        self.gaps: dict[str, str] = {}

    def _rows(self, session: date, isin: str) -> Optional[list[Any]]:
        member = self._members.get(isin)
        if member is None:
            return None
        return [
            bar for bar in primary_bars_on(self._store, session)
            if bar.isin == isin and bar.series == member.anchor_series and bar.series not in NON_REGULAR_SERIES
        ]

    def closes(self, session: date, isins: Sequence[str]) -> dict[str, Decimal]:
        found: dict[str, Decimal] = {}
        for isin in isins:
            rows = self._rows(session, isin)
            if not rows:
                self.gaps[isin] = "close_missing"
            elif len(rows) > 1:
                self.gaps[isin] = "close_conflict"
            else:
                found[isin] = rows[0].close
        return found

    def adv(self, isin: str, session: date) -> Optional[Decimal]:
        if self._members.get(isin) is None or not self._store.table_exists("bhavcopy_files"):
            return None
        days = self._store.query(
            "SELECT DISTINCT trade_date FROM bhavcopy_files WHERE file_kind IN ('udiff', 'cm_legacy') "
            "AND trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
            [session, self._adv_window * 3 + 10],
        )
        values: list[Decimal] = []
        for (day,) in days:
            rows = self._rows(day, isin)
            if rows is None or len(rows) > 1:
                return None
            if rows:
                values.append(rows[0].traded_value)
            if len(values) == self._adv_window:
                break
        if len(values) < self._adv_window:
            return None
        ordered = sorted(values)
        mid = len(ordered) // 2
        return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2

    def structural_actions(self, session: date, isins: Sequence[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        for isin in isins:
            member = self._members.get(isin)
            if member is None:
                continue
            kinds = {
                part.kind
                for event in events_for_symbol(self._store, member.nse_symbol, ex_from=session, ex_to=session)
                if event.ex_date == session
                for part in event.parts
                if part.kind in STRUCTURAL_KINDS
            }
            if kinds:
                found[isin] = "split" if "split" in kinds else "bonus"
        return found


# --- the runtimes ---------------------------------------------------------------------------------------------------


class OpenRunRuntime:
    """What ``open-run`` needs: the run is created on ``open_run()``, then the simulation ledger."""

    def __init__(
        self,
        pre: Preflight,
        orders: OrdersClient,
        clock: Callable[[], datetime],
        link: Optional[RelayLink],
        build: Optional[VmBuild] = None,
    ) -> None:
        self._pre = pre
        self._orders = orders
        self._clock = clock
        self._link = link
        self._build = build

    def open_run(self) -> dict[str, Any]:
        pre = self._pre
        if self._build is None:
            raise _refuse("vm_build_unavailable")
        # The nine-key hash the VM mints with (the collar lives only in execution.json): computed straight from the
        # config, before anything is created, and without an admission guard or a latch store (either would touch the
        # latch file). The manifest's ``limits_sha256`` is the IndiaLimits file hash and is not this value.
        try:
            mint_limits_sha256 = limits_from_config(pre.exec_config).sha256
        except RiskConfigError:
            raise _refuse("limits_config_refused") from None
        store = PilotDataStore(pre.session_store_root, workspace="india")
        try:
            pins = LiveTablePins()
            inputs = _inputs(pre, store, pins)
            evidence = open_run(
                pre.root, run_id=pre.run_id, inputs=inputs, orders=self._orders, clock=self._clock,
                forbidden=pre.literals, build=self._build, mint_limits_sha256=mint_limits_sha256,
                cas_procedure_version=pre.cas_procedure_version,  # type: ignore[arg-type]
            )
            ledger = open_simulation_ledger(pre.sim_root, pre.run_id, pre.seed)
            ledger.close()
            return {"run_id": pre.run_id, "run_start_session": pre.run_start_session.isoformat(), "records": evidence.head()[0]}
        finally:
            store.close()

    def shutdown(self) -> None:
        if self._link is not None:
            self._link.close()


@dataclass
class ProductionRuntime:
    """A built runner and what it must close. ``.runner`` is what the CLI drives."""

    runner: ShadowRunner
    reference: SessionStoreReference
    _closers: list[Callable[[], None]] = field(default_factory=list, repr=False)

    @property
    def portfolio(self) -> ShadowPortfolio:
        return self.runner.portfolio

    @property
    def reference_gaps(self) -> dict[str, str]:
        return dict(self.reference.gaps)

    def ambiguous_exit_isins(self) -> frozenset[str]:
        return self.runner.ambiguous_exit_isins()

    def shutdown(self) -> None:
        while self._closers:
            self._closers.pop()()


@dataclass
class ReleaseRuntime:
    """The portfolio alone, for ``resume``, ``release-halt`` and ``release-corporate-action``. No relay, no store writes.

    ``latch_present`` is what phase 1 saw on disk. A release command is refused ``latch_missing`` without one. A ``resume``
    of an ordinary pause builds without one, but the portfolio's ambiguous-exit read goes through ``LatchStore.load``, which
    creates a latch (or writes a terminal ``state_corrupt`` abort when the ledger holds fills). So with no latch file this
    runtime never asks the portfolio: it refuses ``latch_missing`` first."""

    portfolio: ShadowPortfolio
    evidence: EvidenceStore
    latch_present: bool = True
    _closers: list[Callable[[], None]] = field(default_factory=list, repr=False)

    def ambiguous_exit_isins(self) -> frozenset[str]:
        if not self.latch_present:
            raise _refuse("latch_missing")
        return self.portfolio.ambiguous_exit_isins()

    def shutdown(self) -> None:
        while self._closers:
            self._closers.pop()()


def _inputs(pre: Preflight, store: PilotDataStore, pins: LiveTablePins) -> SignalInputs:
    return SignalInputs(
        store=store, strategy=pre.strategy, targets=pre.report.targets, universe_policy=UniversePolicy(),
        calendar=pre.calendar, tolerances=CrossCheckTolerances(), window_start=pre.window_start,
        run_start_session=pre.run_start_session, dataset_sha256=pre.dataset_sha256,
        tick_sha256=pins.tick_sha256(), cost_sha256=pins.cost_sha256(), scenario_sha256=pins.scenario_sha256(),
    )


def _link_and_loader(
    link_factory: Optional[Callable[[], RelayLink]],
    gateway_config_loader: Optional[Callable[[], Any]],
) -> tuple[RelayLink, Optional[Callable[[], Any]], bool]:
    """The link, the config check and whether this module owns the link (production) and must close it."""

    if link_factory is not None:
        return link_factory(), gateway_config_loader, False
    loader = gateway_config_loader or load_gateway_config

    def opener() -> RelayClient:
        return RelayClient.open(loader())

    return RelayLink(opener), loader, True


class _RelayPreview:
    """Read-only ``preview_order``. A failed read returns nothing. It does not invent a charge."""

    def __init__(self, link: RelayLink) -> None:
        self._link = link

    def preview(
        self, *, stock_code: str, action: str, quantity: int, price: Decimal
    ) -> Mapping[str, Any] | None:
        try:
            payload = self._link.client().preview_order(
                stock_code, action=action, quantity=quantity, price=price, exchange="NSE"
            )
        except (RelayError, ValueError, TypeError):
            return None
        return _preview_fields(payload)


class _CloseSignalReplay:
    """Read-only close verification of stored Phase 62 signals and provenance."""

    def __init__(self, manifest: Any, inputs: SignalInputs, session: date) -> None:
        self._manifest = manifest
        self._inputs = inputs
        self._session = session

    def verify(self, records: Sequence[Mapping[str, Any]]) -> tuple[bool, str]:
        return verify_session_signals(
            records, manifest=self._manifest, inputs=self._inputs, decision_session=self._session
        )


def _close_ports(
    pre: Preflight, link: RelayLink, store: PilotDataStore, clock: Callable[[], datetime]
) -> tuple[IntradayFillPort, _RelayPreview]:
    """The close fill source. Construction reads pinned files only. Nothing here calls the relay."""

    scenarios = load_intraday_scenarios()
    schedules = load_schedule_set()

    def fetcher(attempt: CloseAttempt) -> IntradayEvidence | None:
        return _fetch_intraday(link, clock, attempt)

    def tick_for(attempt: CloseAttempt):
        try:
            resolved = resolve_nse_cash_tick(
                session_date=attempt.session_date,
                band_reference_price=attempt.limit_price,
                instrument_class=InstrumentClass.EQUITY,
                series=attempt.series,
            )
        except TickSizeUnavailable:
            return _unavailable_tick(attempt)
        return resolved.tick

    fills = IntradayFillPort(
        schedule=scenarios,
        clock=clock,
        fetcher=fetcher,
        cas_root=pre.session_store_root,
        tick_for=tick_for,
        band_for=lambda attempt: _band_for(store, pre.calendar, attempt),
        bhavcopy_for=lambda attempt, _evidence: _bhavcopy_day(store, attempt),
        next_session_for=lambda day: _next_session(pre.calendar, day),
        charge_schedules=schedules,
    )
    return fills, _RelayPreview(link)


def _unavailable_tick(attempt: CloseAttempt):
    """A tick the pinned table does not cover. The fill model treats this as no assumed fill."""

    raise TickSizeUnavailable(
        f"no pinned NSE cash tick for {attempt.series} on {attempt.session_date.isoformat()}"
    )


def _fetch_intraday(
    link: RelayLink, clock: Callable[[], datetime], attempt: CloseAttempt
) -> IntradayEvidence | None:
    try:
        payload = link.client().intraday_bars(attempt.stock_code, attempt.session_date)
    except (RelayError, ValueError, TypeError):
        return None
    return _evidence_from_payload(payload, attempt, clock())


def _evidence_from_payload(payload: Any, attempt: CloseAttempt, fetched_at: datetime) -> IntradayEvidence | None:
    body = getattr(payload, "body", None)
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return None
    rows = parsed.get("Success") if isinstance(parsed, dict) else None
    if not isinstance(rows, list):
        return None
    parsed_bars = [_minute_bar(row) for row in rows]
    if not parsed_bars or any(bar is None for bar in parsed_bars):
        return None
    bars = tuple(bar for bar in parsed_bars if bar is not None)
    sha = getattr(payload, "sha256", None)
    if not isinstance(sha, str) or len(sha) != 64:
        return None
    route = getattr(payload, "route", None)
    if not isinstance(route, str) or not route:
        route = "/v1/bars/intraday"
    query = getattr(payload, "query", None)
    params = tuple((str(key), str(value)) for key, value in query.items()) if isinstance(query, dict) else ()
    return IntradayEvidence(
        stock_code=attempt.stock_code,
        session_date=attempt.session_date,
        interval="1minute",
        source_sha256=sha,
        sha256_verified=True,
        fetched_at=fetched_at,
        route=route,
        request_params=params,
        empty_flag=bool(getattr(payload, "empty", False)),
        bars=bars,
    )


def _minute_bar(row: Any) -> MinuteBar | None:
    if not isinstance(row, dict):
        return None
    label = row.get("datetime")
    if not isinstance(label, str):
        return None
    prices = [_decimal_text(row.get(name)) for name in ("open", "high", "low", "close")]
    if any(price is None for price in prices):
        return None
    volume = row.get("volume")
    if isinstance(volume, str) and volume.isdigit():
        volume = int(volume)
    if isinstance(volume, bool) or not isinstance(volume, int):
        return None
    open_, high, low, close = prices
    assert open_ is not None and high is not None and low is not None and close is not None
    return MinuteBar(label, open_, high, low, close, volume)


def _decimal_text(value: Any) -> Decimal | None:
    if isinstance(value, bool) or isinstance(value, float):
        return None
    if isinstance(value, int):
        return Decimal(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _preview_fields(payload: Any) -> dict[str, str] | None:
    body = getattr(payload, "body", None)
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return None
    success = parsed.get("Success") if isinstance(parsed, dict) else None
    if isinstance(success, list):
        success = success[0] if success else None
    if not isinstance(success, dict):
        return None
    fields: dict[str, str] = {}
    for name in PREVIEW_ORDER_LINE_MAP:
        raw = success.get(name)
        if isinstance(raw, bool) or isinstance(raw, float) or raw is None:
            continue
        if isinstance(raw, int):
            fields[name] = str(raw)
        elif isinstance(raw, str) and raw:
            fields[name] = raw
    return fields or None


def _band_for(
    store: PilotDataStore, calendar: Optional[PinnedCalendar], attempt: CloseAttempt
) -> PriceBand | BandUnavailable:
    if calendar is None:
        return BandUnavailable("calendar_unpinned")
    try:
        prior = previous_session(calendar, attempt.session_date)
        observed = band_for_upcoming_session(
            store, isin=attempt.isin, prior_session=prior, session=attempt.session_date,
            calendar=calendar, workspace="india",
        )
    except (PilotDataError, SignalsError):
        return BandUnavailable("band_unavailable")
    if observed.status == "unknown" or not observed.source_sha256s:
        return BandUnavailable(observed.reason or "band_unknown")
    source_hash = observed.source_sha256s[0]
    if not isinstance(source_hash, str) or len(source_hash) != 64:
        return BandUnavailable("band_source_unhashed")
    if observed.status == "no_band":
        return PriceBand(
            category="no_band",
            lower=None,
            upper=None,
            effective_date=attempt.session_date,
            source="pilot_data.price_bands",
            source_hash=source_hash,
        )
    if observed.status == "fixed":
        if observed.percent is None or observed.percent <= 0:
            return BandUnavailable("fixed_band_percent_missing")
        try:
            prior_rows = [
                bar for bar in primary_bars_on(store, prior)
                if bar.isin == attempt.isin and bar.series == attempt.series
            ]
        except (PilotDataError, OSError, ValueError):
            return BandUnavailable("fixed_band_prior_close_unreadable")
        if len(prior_rows) != 1 or prior_rows[0].close <= 0:
            return BandUnavailable("fixed_band_prior_close_missing")
        prev_close = prior_rows[0].close
        try:
            resolved = resolve_nse_cash_tick(
                session_date=attempt.session_date,
                band_reference_price=prev_close,
                instrument_class=InstrumentClass.EQUITY,
                series=attempt.series,
            )
        except TickSizeUnavailable:
            return BandUnavailable("fixed_band_tick_unavailable")
        tick_val = resolved.tick.value
        fraction = observed.percent / Decimal(100)
        lower = ((prev_close * (1 - fraction)) / tick_val).to_integral_value(rounding=ROUND_FLOOR) * tick_val
        upper = ((prev_close * (1 + fraction)) / tick_val).to_integral_value(rounding=ROUND_CEILING) * tick_val
        if lower <= 0:
            return BandUnavailable("band_lower_not_positive")
        return PriceBand(
            category="fixed",
            lower=lower,
            upper=upper,
            effective_date=attempt.session_date,
            source="pilot_data.price_bands",
            source_hash=source_hash,
        )
    return BandUnavailable("band_status_unsupported")


def _bhavcopy_day(store: PilotDataStore, attempt: CloseAttempt) -> BhavcopyDay | None:
    try:
        rows = [
            bar for bar in primary_bars_on(store, attempt.session_date)
            if bar.isin == attempt.isin and bar.series == attempt.series
        ]
    except (PilotDataError, OSError, ValueError):
        return None
    if len(rows) != 1 or rows[0].high <= 0 or rows[0].low <= 0:
        return None
    bar = rows[0]
    return BhavcopyDay(
        isin=attempt.isin,
        series=attempt.series,
        session_date=attempt.session_date,
        total_traded_quantity=bar.volume,
        high=bar.high,
        low=bar.low,
    )


def _next_session(calendar: Optional[PinnedCalendar], day: date) -> date | None:
    if calendar is None:
        return None
    cursor = day
    for _ in range(14):
        cursor = cursor + timedelta(days=1)
        if not calendar.covers(cursor):
            return None
        if calendar.is_special(cursor):
            return cursor
        if calendar.is_weekend(cursor) or calendar.is_holiday(cursor):
            continue
        return cursor
    return None


def production_runtime(
    args: argparse.Namespace,
    *,
    link_factory: Optional[Callable[[], RelayLink]] = None,
    clock: Optional[Callable[[], datetime]] = None,
    gateway_config_loader: Optional[Callable[[], Any]] = None,
) -> Any:
    """Phases 1 to 3 for open-run, decide, close and hand-flatten.

    ``link_factory`` and ``clock`` are the test seams (an in-process link, a fixed clock). With a ``link_factory`` and no
    ``gateway_config_loader`` the gateway config file is not read at all."""

    clock = clock or _utc_now
    link, loader, owned = _link_and_loader(link_factory, gateway_config_loader)
    try:
        pre = cached_preflight(args, relay=True, calendar=True, gateway_loader=loader)  # phase 1
        orders = activate_relay(link, pre.runtime.vm_key_id)  # phase 2
        build = read_vm_build(orders)  # phase 2: read-only, before any writable open
        owner = link if owned else None
        if args.command == "open-run":
            return OpenRunRuntime(pre, orders, clock, owner, build)
        return _build_runner(pre, orders, link, clock, owner, build)  # phase 3
    except BaseException:
        if owned:
            link.close()
        raise


def _build_runner(
    pre: Preflight,
    orders: OrdersClient,
    link: RelayLink,
    clock: Callable[[], datetime],
    owner: Optional[RelayLink],
    build: VmBuild,
) -> ProductionRuntime:
    closers: list[Callable[[], None]] = []
    try:
        ledger = open_simulation_ledger(pre.sim_root, pre.run_id, pre.seed)
        closers.append(ledger.close)
        evidence = EvidenceStore.open(
            pre.root, run_id=pre.run_id, session_id=session_id_for(pre.session), clock=clock, forbidden=pre.literals
        )
        store = PilotDataStore(pre.session_store_root, workspace="india")
        closers.append(store.close)
        pins = LiveTablePins()
        inputs = _inputs(pre, store, pins)
        guard = IndiaAdmissionGuard.from_config(
            pre.exec_config, ledger, clock=clock, instruments=IndiaInstrumentMap.from_instruments(pre.instruments)
        )
        identity = VmIdentity(guard.limits_sha256, pre.strategy.params_sha256, pre.runtime.vm_key_id)
        reference = SessionStoreReference(store, pre.members, pre.strategy.params.adv_window)
        if pre.command == "close":
            fills, preview = _close_ports(pre, link, store, clock)
            signal_replay = _CloseSignalReplay(evidence.manifest, inputs, pre.session)
        else:
            fills, preview, signal_replay = NoPostSubmissionEvidence(), None, None
        ports = RunnerPorts(
            quotes=RelayQuoteSamples(link, clock=clock), reference=reference, fills=fills,
            preview=preview, signal_replay=signal_replay,
        )
        runner = assemble(
            evidence=evidence, ledger=ledger, india_guard=guard, latch=guard.store, instruments=pre.instruments,
            orders=orders, identity=identity, base_inputs=inputs, pins=pins, ports=ports,
            health=_LinkHealth(link), clock=clock, build=build, mint_limits_sha256=identity.limits_sha256,
        )
    except BaseException:
        for closer in reversed(closers):
            closer()
        raise
    if owner is not None:
        closers.append(owner.close)
    return ProductionRuntime(runner=runner, reference=reference, _closers=closers)


def release_runtime(args: argparse.Namespace, *, clock: Optional[Callable[[], datetime]] = None) -> ReleaseRuntime:
    """Phases 1 and 3 for resume and the release commands: no relay, no calendar, no session-store write.

    The release commands are refused ``latch_missing`` when no latch file exists (``LatchStore.load`` would start one). A
    ``resume`` builds without one so an ordinary pause can still be cleared, and the runtime then refuses the one read
    that would load the latch (see ``ReleaseRuntime``)."""

    clock = clock or _utc_now
    pre = cached_preflight(args, relay=False, calendar=False)
    try:
        latch = read_state(pre.latch_path)
    except StateUnreadable:
        latch = True  # an unreadable latch is the portfolio's to record (``state_corrupt``), not a missing one
    if latch is None and args.command != "resume":  # a resume of an ordinary pause needs no latch; see ReleaseRuntime
        raise _refuse("latch_missing")
    closers: list[Callable[[], None]] = []
    try:
        ledger = open_simulation_ledger(pre.sim_root, pre.run_id, pre.seed)
        closers.append(ledger.close)
        evidence = EvidenceStore.open(
            pre.root, run_id=pre.run_id, session_id=session_id_for(pre.session), clock=clock, forbidden=pre.literals
        )
        guard = IndiaAdmissionGuard.from_config(
            pre.exec_config, ledger, clock=clock, instruments=IndiaInstrumentMap.from_instruments(pre.instruments)
        )
        portfolio = ShadowPortfolio(ledger, guard.store, evidence, pre.instruments)
    except BaseException:
        for closer in reversed(closers):
            closer()
        raise
    return ReleaseRuntime(portfolio=portfolio, evidence=evidence, latch_present=latch is not None, _closers=closers)


__all__ = [
    "ForbiddenLiteralsRefused",
    "NO_FORBIDDEN_SOURCE",
    "OpenRunRuntime",
    "Preflight",
    "ProductionRuntime",
    "RelayQuoteSamples",
    "ReleaseRuntime",
    "RuntimeRefused",
    "SessionStoreReference",
    "activate_relay",
    "cached_preflight",
    "preflight",
    "production_runtime",
    "read_vm_build",
    "release_latch_path",
    "release_runtime",
]
