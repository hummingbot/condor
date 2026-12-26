"""Trading Agents API routes.

An **Agent** is the top-level unit: identity + shared brain (memory/skills) that
``condor`` can hand work to. An Agent **owns strategies** — playbooks that loop
via ``TickEngine``. So the route shape is::

    /agents                                  -> list Agents (+ their strategies)
    /agents/{slug}                           -> Agent detail
    /agents/{slug}/ask                       -> run the Agent's brain, return the answer
    /agents/{slug}/delegate                  -> run the Agent's brain in the background
    /agents/{slug}/strategies                -> CRUD strategies under an Agent
    /agents/{slug}/strategies/{sslug}/...    -> per-strategy run/journal/perf

Per-strategy operational history (sessions, learnings, experiments, routines)
hangs off ``agents/{slug}/loops/{sslug}/`` while the Agent's brain
stays shared at ``agents/{slug}/``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from dataclasses import asdict
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from condor.agents.attribution import (
    DeploymentRow,
    apply_bot_mode_pnl,
    build_deployments,
    current_owner_bases,
    session_ownership,
    session_start_epoch,
    session_windows,
    window_span,
)
from condor.agents.journal import LEARNINGS_TEMPLATE
from condor.agents.run_records import KIND_CODE
from condor.agents.sessions_index import (
    count_experiments,
    count_sessions,
    enumerate_agent_ids,
    find_experiment_file,
    find_session_dir,
    infer_latest_session_status,
    list_experiments,
    list_session_snapshots,
    list_sessions,
)
from condor.agents.strategy import LOOP_MD, LOOPS_DIRNAME
from condor.asyncutil import SingleFlight
from condor.fsutil import atomic_write_text
from condor.layering import fork_if_stock, write_preserving_stamp
from condor.web.auth import (
    check_server_access,
    get_current_user,
    report_owner_filter,
    require_admin,
)
from condor.web.models import ReportSummary, WebUser

if TYPE_CHECKING:
    from condor.agents.performance import AgentPerformance

# ── Simple in-memory TTL cache for performance data ──
# ``key -> (expires_at, value)``. The expiry is stored rather than the write
# time so one entry can be kept for less than the others (WR-03).
_PERF_CACHE: dict[str, tuple[float, Any]] = {}
_PERF_TTL = 30.0  # seconds
# How long a render that could not be fully priced is kept. Not a result worth
# 30s, but worth this: without it every poll during an outage re-walks every
# session id with no backoff at all. Short enough that the first poll a few
# seconds after the server recovers prices again (CORR-709).
_PERF_FAILED_TTL = 5.0
# One in-flight rollup per cache key. The TTL above only helps once an answer
# has arrived; at each expiry the roster, agent and strategy polls of one tab
# all miss together and would otherwise each run the whole walk (WR-03).
_PERF_INFLIGHT = SingleFlight()

# Long-lived cache for CLOSED sessions/experiments, keyed by agent_id.
# A closed session's executors are immutable (no engine running, no open
# executors), so its performance never changes — fetch it once and freeze it.
# Only ids that are inactive (no registered engine, not the newest session),
# fetched successfully, with open_count == 0, and not in controller mode land
# here; everything else keeps flowing through the 30s TTL path above.
# Bounded LRU (same idiom as condor.fetchers.archived_run): each entry holds the
# full executor rows, so an unbounded dict would grow with every session ever
# run for the life of the process. Eviction is always safe — a miss just flows
# through the normal fetch path and re-freezes.
_CLOSED_PERF_CACHE_MAX = 256
_CLOSED_PERF_CACHE: OrderedDict[str, Any] = OrderedDict()


def _closed_perf_get(agent_id: str) -> Any | None:
    """Return the frozen entry, marking it most-recently-used."""
    perf = _CLOSED_PERF_CACHE.get(agent_id)
    if perf is not None:
        _CLOSED_PERF_CACHE.move_to_end(agent_id)
    return perf


def _closed_perf_put(agent_id: str, perf: Any) -> None:
    """Store a frozen entry, evicting the least-recently-used past the cap."""
    _CLOSED_PERF_CACHE[agent_id] = perf
    _CLOSED_PERF_CACHE.move_to_end(agent_id)
    while len(_CLOSED_PERF_CACHE) > _CLOSED_PERF_CACHE_MAX:
        _CLOSED_PERF_CACHE.popitem(last=False)


def _cache_get(key: str) -> Any | None:
    entry = _PERF_CACHE.get(key)
    if not entry:
        return None
    expires_at, val = entry
    if time.time() > expires_at:
        _PERF_CACHE.pop(key, None)
        return None
    return val


def _cache_set(key: str, val: Any, ttl: float | None = None) -> None:
    _PERF_CACHE[key] = (time.time() + (_PERF_TTL if ttl is None else ttl), val)


log = logging.getLogger(__name__)
router = APIRouter(prefix="/agents", tags=["agents"])


def _runkey(agent_slug: str, sslug: str) -> str:
    """Composite run key embedded in agent_ids: ``"{agent_slug}.{strategy_slug}"``."""
    return f"{agent_slug}.{sslug}"


# ── Request/Response Models ──


class RunningInstance(BaseModel):
    agent_id: str
    session_num: int
    status: str
    agent_key: str = ""
    tick_count: int = 0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    total_pnl: float = 0.0
    volume: float = 0.0
    fees: float = 0.0
    open_count: int = 0
    closed_count: int = 0
    win_rate: float | None = None
    server_name: str = ""
    total_amount_quote: float = 100.0
    trading_context: str = ""
    frequency_sec: int = 60
    tick_timeout_sec: int = 600
    execution_mode: str = "loop"
    risk_limits: dict[str, Any] = {}
    #: ── Effective vs file ([[FEAT-136]]) ──
    #: The model the *adapter* says this session is on, which is not the
    #: ``agent_key`` pin above: a bridge that could not match the pin keeps its
    #: own default. Empty for a backend with no adapter to ask, and before the
    #: first tick has started a client.
    active_model_id: str = ""
    #: Which pins/limits this process holds that ``config.yml`` no longer says,
    #: as ``{field: {"running": ..., "file": ...}}`` — empty when they agree.
    #: An engine copies its config at start and nothing swaps it mid-tick
    #: (CORR-732), so without this the only route to "is it still running the
    #: config I edited" was the logs. Only computed by callers that loaded the
    #: file; a status-only caller leaves it empty, which reads as "no drift".
    config_drift: dict[str, Any] = {}
    # ── The loop's pulse ──
    # The engine has computed all of this since it was written; the model just
    # never carried it, so every strategy view could say a loop was "running"
    # and nothing about when it last ran, what it did, or whether it failed.
    # Same four fields the fleet band already shows (``LiveLoopModel``), so the
    # two surfaces describe one loop in one vocabulary.
    #: Unix seconds the current tick started, 0 before the first one.
    last_tick_at: float = 0.0
    #: ── Quiet or dead ([[FEAT-137]]) ──
    #: ``last_tick_at`` is set at tick *start*, so it advances on a tick whose
    #: every call failed. These two advance only on an outcome: a reading that
    #: said something, and a mutating call that worked. 0 = never.
    last_reading_at: float = 0.0
    last_successful_action_at: float = 0.0
    #: How long the last completed tick took, in seconds ([[FEAT-141]]). 0 =
    #: no tick has completed yet.
    last_tick_duration: float = 0.0
    #: 0 = unbounded; otherwise the tick this session stops at.
    max_ticks: int = 0
    #: What the loop last *said* — the journal's `Last action:` line.
    last_action: str = ""
    #: What the loop last *did* — one ``AgentAction`` row, or null.
    last_did: dict[str, Any] | None = None
    last_error: str = ""
    #: ── Throttling ([[FEAT-138]]) ──
    #: The venues that have refused *this* session, each as a venue/connector
    #: condition with the attempts / successes / refusals behind it. Beside
    #: ``last_error`` and never inside it: a throttled venue is not this agent's
    #: failure, and reading it as one is what made it look like a strategy bug.
    #: Empty = checked and nothing refused.
    throttled_venues: list[dict[str, Any]] = []


#: Why a strategy's money could not be read, or ``""`` when it could (CORR-706).
#: ``no_server`` — its config names no server; ``no_access`` — the principal may
#: not use the server it names (SEC-334); ``unreachable`` — building the client
#: failed (server offline, bad credentials). Without it all three rendered as a
#: session that traded nothing. The reason is all a refused caller gets: never
#: the creator, never a figure.
Unavailable = Literal["", "no_server", "no_access", "unreachable"]


class StrategySummary(BaseModel):
    slug: str
    name: str
    description: str
    status: str  # running, paused, stopped, idle
    agent_id: str = ""
    session_count: int = 0
    experiment_count: int = 0
    tick_count: int = 0
    #: PnL of the newest session only; ``total_pnl`` is the rollup across all
    #: sessions.
    latest_session_pnl: float = 0.0
    total_pnl: float = 0.0
    total_volume: float = 0.0
    open_positions: int = 0
    #: Where this strategy's records live — its own config's server, empty when
    #: it declared none. Carried so a reader can *fold* those records and not
    #: only read the rollup computed from them (ARCH-324).
    server_name: str = ""
    #: Why the figures above are zero when it is not "nothing traded" — see
    #: ``Unavailable``. Empty on the normal, priced payload (CORR-706).
    unavailable: Unavailable = ""
    instances: list[RunningInstance] = []


class AgentSummary(BaseModel):
    slug: str
    name: str
    description: str
    when_to_consult: str = ""
    agent_key: str = ""
    strategy_count: int = 0
    strategies: list[StrategySummary] = []
    # Aggregated performance rolled up across the agent's strategies, used by
    # the dashboard summary cards (Portfolio strip + Agents page). FEAT-004 moved
    # perf data onto strategies; these aggregates keep the agent-level views working.
    status: str = "idle"  # "running" if any strategy is running
    session_count: int = 0
    experiment_count: int = 0
    tick_count: int = 0
    #: PnL of the newest session only; ``total_pnl`` is the rollup across all
    #: sessions.
    latest_session_pnl: float = 0.0
    total_pnl: float = 0.0
    total_volume: float = 0.0
    open_positions: int = 0
    #: The agent's server *pin* — empty means "follow whichever server the chat
    #: is on", which is what most agents declare. ``AgentDetail`` has carried it
    #: since the workspace needed it; the summary did not, which is why the home
    #: overview could roll an agent's runs up but never fold its records
    #: (ARCH-324). A strategy's own ``server_name`` overrides it.
    server_name: str = ""
    instances: list[RunningInstance] = []
    #: True for an agent cloned from Botcamp whose "New" badge has not yet
    #: been retired by a first visit (``BundleStamp.hub_seen``). Always
    #: ``False`` for an agent never installed from the hub.
    is_new: bool = False


class AgentPerformanceModel(BaseModel):
    agent_id: str
    session_num: int = 0
    kind: str = "session"  # session | experiment
    #: For an experiment, which kind: ``dry_run`` or ``run_once``. Empty for a
    #: session, whose mode is always ``loop``. A reader has to be able to tell a
    #: simulation apart from a single real tick — both land in ``dry_runs/``.
    execution_mode: str = ""
    #: An experiment whose snapshot recorded an error (parsed off disk).
    error: bool = False
    status: str = ""
    #: When a session started, in unix seconds (``session_start_epoch``: its
    #: config.yml mtime). 0.0 = unknown, and always 0.0 for an experiment. The
    #: equity curve plots sessions on this, never on a made-up spacing.
    started_at: float = 0.0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    total_pnl: float = 0.0
    volume: float = 0.0
    fees: float = 0.0
    trade_count: int = 0
    # None = no closed executor rows to derive it from; see AgentPerformance.
    # Rendering it as 0% would report a bot-mode session as all-losses.
    win_rate: float | None = None
    open_count: int = 0
    closed_count: int = 0
    executors: list[dict[str, Any]] = []
    # ── Bot-mode attribution ────────────────────────────────────────────────
    # A session trading through bots earns nothing under its own agent_id: its
    # executors live inside the bot instance's own database and never reach the
    # agent_id-keyed table, and the only rows Condor can synthesize for them are
    # the positions open right now. A flat bot therefore renders as a session that
    # did nothing. These four fields carry what the aggregator already knew and
    # this model used to drop on the floor — which bots ran, which controllers,
    # what each closed, and whether the fee figure means anything.
    #
    # Populated by the per-session detail route, which resolves one session's
    # ownership exactly. The strategy rollup leaves them empty (it distributes a
    # bot's history across sessions rather than resolving instances per session)
    # and sets only ``fees_known``.
    bot_names: list[str] = []
    bot_instances: list[str] = []
    unresolved_bases: list[str] = []
    controllers: list[dict[str, Any]] = []
    close_type_counts: dict[str, int] = {}
    fees_known: bool = True
    # Whether the open book above was confirmed live; see AgentPerformance. The
    # rollup sets it too — it reads the same resolved aggregates (CORR-723).
    liveness_known: bool = True
    # Each owned base's (realized, volume, trades, fees) over this session's own
    # ownership window — what the deployment ledger's bot rows read (CORR-661).
    base_windows: dict[str, tuple[float, float, float, float]] = {}
    # ── Scope labelling (FEAT-135) ──
    # Realized PnL and volume at both scopes, each naming the instances it was
    # summed over. The figures above are one number folded from both, which is
    # how a session summary came to report "$200" for a session that earned $120
    # (GitHub #262) while a leaderboard needed exactly that $200. null = the scope
    # is unavailable (no ownership window to slice, or no instance aggregate to
    # sum) and must not be rendered as the other scope's total.
    #
    # No lifetime twin exists for unrealized_pnl, the open book or exposure: per
    # GitHub #234 those come only from instances the active-bot inventory confirms
    # and are never summed across generations.
    session_realized_pnl: float | None = None
    session_volume: float | None = None
    session_instances: list[str] = []
    lifetime_realized_pnl: float | None = None
    lifetime_volume: float | None = None
    lifetime_instances: list[str] = []
    # Only the tick's executors provider asks for the curve (PERF-639); the routes
    # serve it from fetch_agent_pnl_series, so this stays null on the wire.
    pnl_series: list[dict] | None = None
    # Whether these figures are a reading at all — ``ok`` / ``empty`` /
    # ``missing`` ([[CORR-725]]'s tri-state, rolled up to the agent). Carried
    # for the same reason ``fees_known`` is: the numbers above are 0.0 in all
    # three cases and only this says which of them is "flat" ([[FEAT-137]]).
    reading: str = "ok"

    @classmethod
    def from_perf(cls, perf: AgentPerformance, **overrides) -> AgentPerformanceModel:
        """Project an ``AgentPerformance`` onto the wire model by field name.

        The one place dataclass fields map onto this model, so a field added to
        both reaches every route without being threaded through by hand. The copy
        is shallow on purpose: ``dataclasses.asdict`` would deep-copy every
        executor row. ``overrides`` carry what the dataclass does not know (the
        session number, kind, experiment metadata).
        """
        values = {
            f.name: getattr(perf, f.name)
            for f in dataclass_fields(perf)
            if f.name in cls.model_fields
        }
        return cls(**{**values, **overrides})


class StrategyPerformanceResponse(BaseModel):
    slug: str
    sessions: list[AgentPerformanceModel] = []
    totals: dict[str, float] = {}


class SessionInfo(BaseModel):
    number: int
    #: Not read by the dashboard (only api.ts types it); a candidate to drop.
    snapshot_count: int = 0
    created_at: str = ""


class ExperimentInfo(BaseModel):
    number: int
    execution_mode: str = ""  # dry_run or run_once
    agent_key: str = ""
    snapshot_count: int = 0
    created_at: str = ""
    error: bool = False  # the tick's model call failed (Agent Response is an error)


class AgentDetail(BaseModel):
    slug: str
    name: str
    description: str
    agent_md: str
    agent_key: str = ""
    tools: list[str] = []
    when_to_consult: str = ""
    server_required: bool = True
    server_name: str = ""
    strategies: list[StrategySummary] = []


class SkillCard(BaseModel):
    """One playbook in the Agent's library. Metadata only — body on demand."""

    slug: str
    name: str
    description: str = ""
    when_to_use: str = ""
    # From the shared library (``agents/_shared/skills``) rather than this
    # Agent's own, and — when it also cannot write there — inherited read-only.
    shared: bool = False
    inherited: bool = False
    # Switched off for this Agent by the operator (FEAT-090): the panel still
    # lists and opens it, the Agent is never told it exists.
    muted: bool = False
    references_routine: str = ""
    routine_ok: bool = True


class SkillProposal(BaseModel):
    """A playbook the Agent *offered*, waiting for a human (FEAT-074).

    Carries its body, unlike a :class:`SkillCard`: there is at most one of
    these and the whole point of the card is that somebody reads what they are
    about to put in every future prompt before accepting it.
    """

    name: str
    description: str = ""
    when_to_use: str = ""
    body: str = ""
    source: str = ""
    from_conversation: str = ""
    created: str = ""


class MemoryCard(BaseModel):
    """One thing this Agent remembers about the caller. Body on demand."""

    name: str
    description: str = ""
    type: str = "fact"
    created: str = ""
    source: str = ""


class RoutineCard(BaseModel):
    """One script this Agent can run. ``source`` is ``global`` or ``agent:<slug>``."""

    name: str
    description: str = ""
    continuous: bool = False
    source: str = "global"
    category: str = ""
    # Switched off for this Agent (FEAT-090). ``/routines`` is unaffected — a
    # mute says what the Agent is told, never what a person may run.
    muted: bool = False
    # Came from an imported bundle and has not been allowed to execute on this
    # install (FEAT-147). Its metadata was read statically, so it has no
    # configuration form until it is allowed. ``pending_reason`` is
    # ``"pending"`` (never allowed) or ``"changed"`` (allowed, then edited).
    pending: bool = False
    pending_reason: str = ""


class ControllerCard(BaseModel):
    """One controller this Agent owns or inherits from ``_shared`` (FEAT-127).

    Disk only: whether a server has it costs network calls, so the tab fetches
    that itself (``GET /{slug}/controllers?server_name=``) and never ``/brain``.
    """

    name: str
    #: ``None`` when it cannot be resolved; ``type_error`` then says why.
    controller_type: str | None = None
    description: str = ""
    #: Sample config stems, sorted.
    styles: list[str] = []
    shared: bool = False
    stock: bool = False
    type_error: str = ""


class StrategyCard(BaseModel):
    """A strategy row without its performance — see ``/strategies`` for that."""

    slug: str
    name: str
    description: str = ""
    status: str = "idle"


class ToolCard(BaseModel):
    """One tool of this Agent's seat's ring (FEAT-091), and what takes it away.

    Every row of the ring is listed, so a tool switched off can be switched back
    on. Two things keep a row from being mounted, on every backend alike, since
    the spawner turns both into ``--mute-tools`` (``toolsets.seat_mutes``):
    ``muted`` is the operator's switch, and — when the Agent names an allowlist
    (``AgentBrain.tools_unrestricted`` false) — ``allowlisted`` false means the
    AGENT.md list leaves it out. What the model is handed is the rows that
    neither removes.
    """

    name: str
    #: ``condor`` or ``hummingbot`` — which subprocess registers it.
    server: str
    description: str = ""
    muted: bool = False
    allowlisted: bool = False


class AgentBrain(BaseModel):
    """Everything a conversation is actually talking to, in one read.

    Deliberately not folded into :class:`AgentDetail`: that payload is polled
    every 5s by the agent page and carries the per-strategy performance rollup,
    while this one is read once when a reader opens the panel and carries the
    four libraries the model sees in its prompt. Joining them would make every
    poll pay for a disk walk of the skill and memory stores.
    """

    slug: str
    name: str
    description: str = ""
    agent_md: str = ""
    agent_key: str = ""
    when_to_consult: str = ""
    server_required: bool = True
    server_name: str = ""
    # Every tool this Agent's seat mounts, each with its switch (FEAT-091) —
    # the real surface, not the AGENT.md allowlist, which for an ACP seat is
    # decoration. ``tools_unrestricted`` still reports on the allowlist: empty
    # means it names nothing, which is a different statement from "no tools", so
    # the reader is told which of the two it is rather than shown "0".
    tools: list[ToolCard] = []
    tools_unrestricted: bool = True
    skills: list[SkillCard] = []
    # The one playbook the Agent has offered and nobody has ruled on yet. It
    # rides along with the libraries because the panel already reads them all in
    # one fetch — a review surface that cost its own query and its own loading
    # state would be a worse trade than a nullable field.
    skill_proposal: SkillProposal | None = None
    memories: list[MemoryCard] = []
    routines: list[RoutineCard] = []
    strategies: list[StrategyCard] = []
    controllers: list[ControllerCard] = []


class SkillBody(BaseModel):
    """A playbook read in full."""

    slug: str
    name: str
    description: str = ""
    when_to_use: str = ""
    body: str = ""
    shared: bool = False
    inherited: bool = False
    # Switched off for this Agent by the operator (FEAT-090): the panel still
    # lists and opens it, the Agent is never told it exists.
    muted: bool = False
    references_routine: str = ""
    routine_ok: bool = True
    files: list[str] = []


class MemoryBody(BaseModel):
    """A memory read in full."""

    name: str
    body: str = ""


class StarterRow(BaseModel):
    """One learned opener, in the shape the chip renders (FEAT-073).

    ``prompt`` is sent verbatim on click and is the label, because the label
    *is* the message — the reflection pass names an intent as the sentence the
    user would send to start it again. It is carried explicitly all the same, so
    the wire says what will be sent rather than leaving the client to infer it.
    """

    title: str
    hint: str = ""
    prompt: str = ""
    icon: str = ""
    skill: str = ""


class StarterList(BaseModel):
    """What this Agent has learned the caller asks it for. Learned rows only."""

    starters: list[StarterRow] = []


# How many learned openers the chip row can hold. The store keeps more so a
# revived intent can climb back without being re-learned; this is what fits.
STARTERS_SERVED = 3


class StrategyDetail(BaseModel):
    slug: str
    agent_slug: str
    name: str
    description: str
    strategy_md: str
    config: dict[str, Any] = {}
    default_trading_context: str = ""
    learnings: str = ""
    status: str = "idle"
    agent_id: str = ""
    sessions: list[SessionInfo] = []
    experiments: list[ExperimentInfo] = []
    instances: list[RunningInstance] = []
    #: Same meaning as ``StrategySummary.unavailable`` (CORR-706).
    unavailable: Unavailable = ""


class SnapshotSummary(BaseModel):
    tick: int
    timestamp: str = ""
    file: str = ""


class RunRow(BaseModel):
    """One run of an agent, as the workspace's rail reads it (FEAT-099, FEAT-111).

    The wire shape of :func:`condor.agents.all_runs.list_all_runs`: a loop's
    session or experiment, plus the two kinds that belong to no strategy — a
    delegation and a conversation. There is deliberately **no money here** — see
    the route below.
    """

    #: ``s:3`` | ``e:1`` | ``d:abc123`` | ``c:7f3a`` — the ``?run=`` value,
    #: unique across every kind. The pre-FEAT-111 two-character form (``s3``)
    #: is still *parsed* by the reader; it is no longer written.
    run_id: str
    #: ``session`` | ``experiment`` | ``delegation`` | ``conversation``.
    kind: str
    #: The opaque half of ``run_id``: a number as a string for a loop run, a
    #: task or conversation id for the other two.
    id: str = ""
    #: The ordinal, for the two kinds that have one. ``0`` otherwise.
    number: int
    agent_id: str = ""
    status: str = ""
    execution_mode: str = ""
    tick_count: int = 0
    #: Not read by the dashboard (only api.ts types it); a candidate to drop.
    snapshot_count: int = 0
    #: ``journal.md``'s ctime. The file's creation, not the first tick.
    started_at: float | None = None
    #: The last recorded heartbeat, or ``None`` while the run is still live.
    ended_at: float | None = None
    error: bool = False
    #: Whether ``actions.jsonl`` exists at all. A run written before FEAT-097
    #: has none, and its ticks must not be coloured "did nothing".
    has_actions_log: bool = False
    #: Empty for a delegation and a conversation: a strategy is a loop concept.
    strategy_slug: str = ""
    strategy_name: str = ""
    #: What this run was about, for the kinds that have no strategy to name —
    #: a conversation's title, a delegation's ask. Empty for a loop run.
    title: str = ""


class RunsResponse(BaseModel):
    runs: list[RunRow] = []


class ActionModel(BaseModel):
    """One mutating tool call a session made (FEAT-097).

    The wire shape of ``condor.agents.actions.AgentAction``; see that module for
    why the record stores a rendered summary rather than a tool's result.
    """

    tick: int
    at: float = 0.0
    tool: str = ""
    verb: str = ""
    summary: str = ""
    ok: bool = False
    error: str = ""


class VenueConditionModel(BaseModel):
    """One (host, venue) pair's call accounting ([[FEAT-138]]).

    ``condition`` is ``throttled`` while the venue has refused recently, else
    ``ok``. The counts are cumulative for this process's lifetime, so "8
    attempts, 0 successes, 8 refusals" is reproducible from them rather than
    from a log sample — which is the finding this exists for (GitHub #276).
    """

    host: str = ""
    venue: str = ""
    condition: str = "ok"
    attempts: int = 0
    successes: int = 0
    refusals: int = 0
    errors: int = 0
    last_refusal_at: float = 0.0
    last_reason: str = ""


class CallerVolumeModel(BaseModel):
    """What one (agent, session, host) spent — who consumed whose budget.

    The question [[CORR-726]]'s incident could not answer: nothing showed that
    one 1.0s poller was the sole consumer starving a host. ``agent`` empty means
    the calls were made by a seat carrying no agent label (a chat session).
    """

    agent: str = ""
    agent_id: str = ""
    host: str = ""
    attempts: int = 0
    successes: int = 0
    refusals: int = 0
    errors: int = 0
    last_refusal_at: float = 0.0
    last_reason: str = ""


class VenueConditionsResponse(BaseModel):
    venues: list[VenueConditionModel] = []
    callers: list[CallerVolumeModel] = []


# ── The fleet map (FEAT-096) ──
# The wire shape of condor.agents.fleet_map's dataclasses; see that module for
# what each field is and why the map is cheap enough for the bots page to poll.


class LiveLoopModel(BaseModel):
    agent_id: str
    session_num: int = 0
    status: str = ""
    tick_count: int = 0
    last_tick_at: float = 0.0
    frequency_sec: int = 60
    #: Outcomes rather than attempts, beside the tick-start stamp above
    #: ([[FEAT-137]]); see ``condor.agents.fleet_map.LiveLoop``.
    last_reading_at: float = 0.0
    last_successful_action_at: float = 0.0
    #: How long the last completed tick took ([[FEAT-141]]) — the host-capacity
    #: signal a slow tick *is*. 0 = no tick has completed yet.
    last_tick_duration: float = 0.0
    last_action: str = ""
    #: What the loop last *did* — one ``AgentAction`` row, or null. See
    #: ``condor.agents.actions``; the band shows it above ``last_action``.
    last_did: dict[str, Any] | None = None
    last_error: str = ""


class FleetOwnerModel(BaseModel):
    run_key: str
    agent_slug: str
    agent_name: str
    strategy_slug: str
    strategy_name: str
    namespace: str
    declared_bots: list[str] = []
    agent_ids: list[str] = []
    live: LiveLoopModel | None = None


class DeedRefModel(BaseModel):
    """The run a record was traced back to by a deed Condor recorded (FEAT-106)."""

    run_key: str
    run_id: str = ""
    at: float = 0.0


class DeedIndexModel(BaseModel):
    """What Condor's own logs can attribute, and how far back they reach.

    The wire shape of ``condor.agents.deed_index.DeedIndex``. Matched **after**
    the two enforced rules on ``FleetOwnerModel``: a namespace is a proof and a
    deed is a report, and an enforced answer must never lose to an observed one.
    """

    #: Bot base name → the run that made it.
    bots: dict[str, DeedRefModel] = {}
    #: Epoch seconds before which Condor did not record everything it did, or
    #: ``0.0`` when it never has. The one timestamp that separates "made outside
    #: Condor" from "made before the ledger existed".
    since: float = 0.0


class HostLoadModel(BaseModel):
    """Condor's own host: 1-minute load against its vCPU count ([[FEAT-141]]).

    ``available`` is ``False`` where the platform has no load average or will
    not say how many CPUs it has. A reader renders that as *unknown* and never
    as *ok* — the load number alone is not a reading, since 3.0 is idle on 32
    vCPUs and on fire on 2.
    """

    available: bool = False
    load_1m: float = 0.0
    vcpus: int = 0
    load_per_vcpu: float = 0.0


class ApiLagModel(BaseModel):
    """One server's measured round-trip, as the order-placement lag it bounds.

    Read off the server-data service's own poll counters, so this is the one
    placement-lag reading available without issuing an order. A *floor*: an
    order cannot be placed faster than the API answers.
    """

    host: str = ""
    status: str = "unknown"
    last_latency_ms: float = 0.0
    consecutive_failures: int = 0


class FleetDiagnosticsModel(BaseModel):
    """The signals the fleet diagnostics view needs and nothing else produced.

    Carried on the fleet map rather than on a route of its own, and that is the
    feature's defining constraint: the view must add **no** polling cost to a
    dashboard that already polls per server, and the fleet map is the one agent
    payload the bots page already polls while making no Hummingbot call at all.
    Every field here is a counter already kept or a kernel reading, so the map
    stays as cheap as it was ([[FEAT-141]]).
    """

    host: HostLoadModel = Field(default_factory=HostLoadModel)
    api_lag: list[ApiLagModel] = []
    #: Throttling ([[FEAT-138]]), both folds: a venue condition is never an
    #: agent error, and a caller row names whose volume spent a host's budget.
    venues: list[VenueConditionModel] = []
    callers: list[CallerVolumeModel] = []


class FleetMapResponse(BaseModel):
    owners: list[FleetOwnerModel] = []
    #: Additive: a client that ignores this field behaves exactly as it did
    #: before FEAT-106, because the pseudo-runs appended to ``owners`` carry an
    #: empty namespace and so match nothing by name.
    deeds: DeedIndexModel = Field(default_factory=DeedIndexModel)
    #: Additive the same way ([[FEAT-141]]): a client that ignores this field
    #: gets the map it got before, and a client that reads it gets the host,
    #: lag and throttle signals without a second poll.
    diagnostics: FleetDiagnosticsModel = Field(default_factory=FleetDiagnosticsModel)


class StuckSwapModel(BaseModel):
    """One swap still ``SUBMITTED``, and for how long ([[FEAT-140]]).

    ``condition`` is ``unverifiable`` past the threshold and ``pending`` below
    it — never ``failed``. Upstream holds a swap in ``SUBMITTED`` until a status
    read *succeeds*, so a Gateway that cannot be reached keeps one here with no
    statement about the chain either way (GitHub #278), and reporting it as lost
    would be Condor asserting an outcome it has not observed.

    ``since`` says where the clock started: ``submitted`` is the swap's own
    recorded time, ``observed`` is Condor's first sighting of the row and can
    only understate the duration (a restart resets it), ``unknown`` means
    neither was available and ``unverifiable_for_seconds`` is ``None``.
    """

    transaction_hash: str = ""
    connector: str = ""
    network: str = ""
    trading_pair: str = ""
    side: str = ""
    status: str = "SUBMITTED"
    condition: str = "pending"
    since: str = "unknown"
    submitted_at: float | None = None
    unverifiable_for_seconds: float | None = None
    unverifiable_for: str = ""
    threshold_seconds: float = 0.0
    message: str = ""


class StuckSwapsResponse(BaseModel):
    """Every in-flight swap on one server, and which ones are alerting.

    ``alerts`` is the subset of ``swaps`` past the threshold, carried separately
    so a dashboard does not have to re-derive the threshold to know what to
    show. ``resolvable`` is unknown until a resolve is actually attempted — the
    capability answer comes from the server's own 404 — so it is deliberately
    absent here rather than guessed from a version string.
    """

    server_name: str = ""
    threshold_seconds: float = 0.0
    swaps: list[StuckSwapModel] = []
    alerts: list[StuckSwapModel] = []
    server_online: bool = True
    error_hint: str = ""


class ResolveSwapResponse(BaseModel):
    """What the server answered when asked to resolve a swap ([[FEAT-140]]).

    ``supported=False`` with an ``error_hint`` is the normal answer from a
    server that predates the route (``condor.fetchers.raw_api`` turns its 404
    into a capability answer), and the same shape
    ``PerformanceHistoryResponse`` already uses for exactly that case. Nothing
    local changes on either branch: ``result`` is the server's verbatim answer
    and Condor records no swap state of its own.
    """

    transaction_hash: str = ""
    server_name: str = ""
    supported: bool = True
    result: dict[str, Any] = Field(default_factory=dict)
    error_hint: str = ""


class CreateAgentRequest(BaseModel):
    name: str
    description: str = ""
    instructions: str = ""
    agent_key: str = ""
    tools: list[str] = []
    when_to_consult: str = ""
    server_required: bool = True
    server_name: str = ""


class UpdateAgentMdRequest(BaseModel):
    content: str


#: The one sentence every hub surface renders beside a badge (FEAT-146).
#:
#: Stated once, on the server, and returned with the catalogue rather than
#: written into the frontend: it is the *product's* claim about what a badge
#: means, and a copy of it in a component is a second claim nobody audits. See
#: ``condor/hub.py``'s trust model for the long form.
HUB_TRUST = (
    "The hub is a discovery service, not a security boundary for code. Only a "
    "version a reviewer already approved is ever served, but that is a gate "
    "on what reaches the catalogue, not a signature. Its declared skills, "
    "tools and routines land enabled, exactly as the reviewed version "
    "declared them — that review is why. A routine is still code, but here "
    "the review is the control: installing from the hub grants execution "
    "consent for that exact version and digest, so nothing further is asked "
    "before it can run. Editing a hub routine's file afterwards, or importing "
    "one from anywhere else, keeps the ordinary gate — read it, then allow it "
    "yourself."
)


class HubInstallRequest(BaseModel):
    """What to call a hub agent on the way in, and which version to clone.

    ``as_slug`` is only ever a rename. A collision that is the *same agent*
    newer is an update, not a second copy, and that branch is chosen by the
    plan rather than by the caller (FEAT-145). ``version`` defaults to
    ``"latest"``, which Botcamp itself resolves.

    ``expected_sha256`` is what install pins against (BUG-2): the preview
    response names the digest of the bytes it actually reviewed, and the
    frontend sends it back here. Botcamp approving a newer version between
    the preview and the install is then a refusal, not a silent upgrade —
    ``fetch``'s own digest check only proves install's bytes match install's
    header, never that they match what preview showed.

    ``accepted`` is the owner's own tick of the import dialog's step-2
    checkbox — the only thing that may stand between the owner and a hub
    acceptance recorded with Botcamp (:func:`install_from_hub`). Defaulting
    to ``False`` means a request that omits it, or a client that never asks,
    is refused rather than silently affirming terms nobody showed.
    """

    as_slug: str = ""
    version: str = "latest"
    expected_sha256: str = ""
    accepted: bool = False


class PublishAgentRequest(BaseModel):
    """The two things the publisher writes; the hub derives everything else.

    ``author_name`` is a claim nothing verifies — the hub attaches the account
    handle it authenticated beside it, and the two are rendered as separate
    facts because they are.
    """

    notes: str = ""
    author_name: str = ""
    #: Fingerprints of possible keys the person confirmed are not keys.
    acknowledge: list[str] = []


class SkillWriteRequest(BaseModel):
    """A playbook, created or patched from the knowledge panel.

    Every field is optional so an edit can move one line without restating the
    playbook; ``create`` enforces its own required set (name, description,
    when_to_use, body) and answers with an error the route turns into a 400.
    ``references_routine=""`` clears the reference, which is why it defaults to
    ``None`` — "leave it alone" and "unlink it" are different requests.
    """

    name: str = ""
    description: str = ""
    when_to_use: str = ""
    body: str = ""
    references_routine: str | None = None


class MemoryWriteRequest(BaseModel):
    """One thing the Agent should remember about the caller.

    ``MemoryStore.write`` creates or overwrites by slug, so this is the payload
    for both — the URL carries the name.
    """

    content: str
    description: str
    type: str = "fact"


class AgentConfigRequest(BaseModel):
    """The few front-matter fields worth a control instead of a text editor.

    Every field is optional and ``None`` means "leave it alone", so a caller
    that only wants to move the server pin does not have to restate the rest.
    """

    server_required: bool | None = None
    server_name: str | None = Field(
        default=None,
        description="Pin the Agent to this Hummingbot API server. Empty string "
        "clears the pin and lets it follow the chat's ambient selection.",
    )
    agent_key: str | None = Field(
        default=None,
        description="The model this Agent answers on, everywhere it runs — "
        "chat, delegate and loops. Empty string clears it, falling "
        "back to the chat's default model.",
    )


class RestartOnBootRequest(BaseModel):
    """Whether this strategy's loop comes back after Condor restarts."""

    enabled: bool = Field(
        description="True makes the boot pass start a fresh session for an "
        "interrupted run of this strategy; False leaves it stopped."
    )


class ClaimBotRequest(BaseModel):
    """Attribute a bot that is already running to one of this strategy's runs."""

    bot_name: str = Field(
        description="The bot to claim. A deploy suffix (-YYYYMMDD-HHMMSS) is "
        "stripped, so the running instance and its base name both work."
    )
    session_num: int = Field(
        default=0,
        description="Which session owns it; 0 = the newest one on disk.",
    )
    since: float = Field(
        default=0.0,
        description="Epoch seconds the ownership window opens at. 0 = now, "
        "which under-reports a bot that has been trading for hours; pass the "
        "bot's own deploy time to attribute what it already made.",
    )


class UnclaimBotRequest(BaseModel):
    """Take a bot back off this strategy — the undo of a claim."""

    bot_name: str = Field(
        description="The bot to unassign. A deploy suffix (-YYYYMMDD-HHMMSS) is "
        "stripped, so the running instance and its base name both work."
    )


class MuteRequest(BaseModel):
    """Switch one item off for this Agent, or back on (FEAT-090, FEAT-091)."""

    kind: str = Field(description='"skill", "routine" or "tool".')
    name: str = Field(
        description="The playbook's slug, the routine's name, or the tool's name."
    )
    muted: bool = Field(description="True switches it off, False restores it.")


class CodeTrustRequest(BaseModel):
    """Let one imported file execute in the Condor process, or stop it (FEAT-147).

    The sibling of :class:`MuteRequest` and a separate gesture from it on
    purpose: unmuting says *this Agent may use it*, allowing says *this code
    may run here*.
    """

    kind: str = Field(default="routine", description='"routine" — the only kind.')
    name: str = Field(description="The routine's name, unprefixed.")
    allowed: bool = Field(
        description="True allows the file as it stands now, False withdraws it."
    )


class CreateStrategyRequest(BaseModel):
    name: str
    description: str = ""
    instructions: str = ""
    agent_key: str | None = None
    default_trading_context: str = ""
    config: dict[str, Any] = {}


class UpdateStrategyMdRequest(BaseModel):
    content: str


class UpdateConfigRequest(BaseModel):
    config: dict[str, Any]


class UpdateLearningsRequest(BaseModel):
    content: str


class SetStateRequest(BaseModel):
    """One scratch-KV write. The namespace comes from the URL, never the body."""

    key: str
    value: Any = None
    expires_in: int | None = None
    clear: bool = False


class AskRequest(BaseModel):
    task: str
    context: str = ""
    chat_id: int = 0
    server_name: str | None = None
    # Which agent is asking, for the ask's record (FEAT-058). "" is a person
    # asking directly. A label on a record the caller already owns, so there is
    # nothing here a web caller could spoof it into meaning.
    caller: str = ""


class StartStrategyRequest(BaseModel):
    config: dict[str, Any] = {}
    trading_context: str = ""
    chat_id: int = 0  # Telegram chat for notifications (0 = web-launched, no chat)


# ── The delegation budget (ARCH-310) ──
#
# ``timeout_s`` is the wall-clock ceiling ``start_delegation`` puts around the
# whole background run. 900s stays the DEFAULT -- a reasonable guard against a
# runaway unattended session -- but a caller who knows the job is longer (a
# multi-step build, a research sweep) can raise it instead of having the work
# silently cut in half. The bounds are not decoration: 0 or a negative would
# make ``asyncio.wait_for`` kill the worker before its first tool call, and an
# ACP prompt has its own ~31-minute hard ceiling, so a budget beyond that buys
# nothing but a longer wait for the same cut-off.
DEFAULT_DELEGATE_TIMEOUT_S = 900  # in sync with delegate.DEFAULT_TIMEOUT_S (pinned)
MAX_DELEGATE_TIMEOUT_S = 1800
# ...and 900s is also the FLOOR. Since ARCH-310 a caller can name its own budget,
# and the caller is usually a model, which guesses: a real run was handed 300s and
# cut off mid-answer, having been given a third of the budget nobody asked to
# shorten. Raising the budget is a real need; lowering it below the default never
# was, so an ask under the floor is quietly raised to it rather than refused --
# a 400 would only cost the model a turn to retry with the number we already want.
MIN_DELEGATE_TIMEOUT_S = 900


class DelegateRequest(BaseModel):
    task: str
    chat_id: int = 0  # Telegram chat for the completion notification
    server_name: str | None = None
    timeout_s: int = DEFAULT_DELEGATE_TIMEOUT_S
    # Canonical key of the session asking for the work (posted by the condor MCP
    # server from CONDOR_SESSION_KEY). Resolved to a conversation id below.
    session_key: str = ""
    # "notify" (push + transcript note) or "resume" (additionally wake the
    # asking conversation with the result). See FEAT-034.
    on_complete: str = "notify"


class NotifyRequest(BaseModel):
    text: str
    parse_mode: str = "Markdown"
    chat_id: int = 0  # Telegram chat to push to (0 = nothing to push to)
    # Canonical key of the session announcing something (posted by the condor
    # MCP server from CONDOR_SESSION_KEY). Resolved to a conversation id below.
    session_key: str = ""


# ── Stores / lookups ──


def _agent_store():
    from condor.agents.agent import AgentStore

    return AgentStore()


def _strategy_store():
    from condor.agents.strategy import StrategyStore

    return StrategyStore()


def _get_agent(slug: str):
    agent = _agent_store().get(slug)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent '{slug}' not found")
    return agent


def _get_strategy(slug: str, sslug: str):
    strategy = _strategy_store().get(slug, sslug)
    if not strategy:
        raise HTTPException(
            status_code=404,
            detail=f"Strategy '{sslug}' not found under agent '{slug}'",
        )
    return strategy


def _get_engines_for(agent_slug: str, sslug: str) -> list:
    """All engines (running or paused) for a given (agent, strategy)."""
    from condor.runtime.loops import get_supervisor

    return get_supervisor().for_strategy(agent_slug, sslug)


# ── Disk lookups ──
# Enumeration/counting of sessions & experiments on disk lives in
# condor.agents.sessions_index (imported at the top), next to the journal
# code that owns the layout. This module keeps only HTTP concerns.


def _strategy_server(
    strategy_dir: Path, default_config: dict | None, session_dir: Path | None = None
) -> str:
    """Which server this strategy's records live on, or ``""`` when it has none.

    The one answer to that question, so the client this module fetches
    performance with and the server name it *reports* cannot drift apart. A
    reader that folds a strategy's records has to fetch them from the same
    place the rollup was computed from, or the two numbers are about two
    fleets (ARCH-324).

    Empty is a real state, not a missing one: ``AgentConfig`` defaults to ``""``
    (CORR-729), so an empty string is a strategy that names no server — and the
    caller is expected to say so rather than substitute one.

    A start request's server choice — Auto's resolved default included — only
    ever lands in the *session's own* ``config.yml``, never the strategy's
    (#296): none of the shipped loops pin a server at the strategy level, so
    this fell back to ``""`` for every one of them while they traded.
    ``session_dir`` names the session to read that pin from; omitted, the
    latest session stands in, so a strategy-wide rollup still sees the fleet's
    current server.
    """
    from condor.agents.config import load_full_config, load_session_pins
    from condor.agents.journal import iter_session_dirs

    try:
        server_name = (
            load_full_config(strategy_dir, default_config).get("server_name") or ""
        )
    except Exception:
        server_name = ""
    if server_name:
        return server_name
    if session_dir is None:
        try:
            sessions = iter_session_dirs(strategy_dir)
        except Exception:
            sessions = []
        session_dir = sessions[-1][1] if sessions else None
    if session_dir is None:
        return ""
    try:
        return load_session_pins(session_dir).get("server_name") or ""
    except Exception:
        return ""


def _gate_pin_change(user: WebUser, new: Any, stored: str) -> None:
    """Refuse a server pin the caller cannot reach, unless it is already stored.

    One rule for every writer of a server pin that is not a dedicated field —
    raw AGENT.md, loop.md front matter, a strategy's config dict — so they
    answer like ``POST /agents`` and ``PATCH /config`` (SEC-594) instead of
    storing whatever the body names (SEC-693). An empty pin needs no access, and
    re-sending the value already on disk is the normal editor round-trip of a
    file someone else legitimately pinned, so only a *change* is checked.
    """
    if new and new != stored:
        check_server_access(user.id, str(new))


def _frontmatter_meta(content: str) -> dict:
    """The front matter of a markdown body as a dict (``{}`` when it is not one)."""
    from condor.frontmatter import parse_frontmatter

    meta, _ = parse_frontmatter(content)
    return meta if isinstance(meta, dict) else {}


def _strategy_principal(strategy, user: WebUser) -> int:
    """Whose reach a strategy's stored server name is held to.

    Normally the caller: agents and their strategies are a single global store,
    not partitioned by owner the way conversations and delegations are, so the
    only principal these routes resolve is the one holding the JWT.

    The exception is an admin, for whom ``has_server_access`` answers True on
    any name at all. Reading someone else's strategy is not an administrative
    act on their behalf, so an admin is held to the *creator's* reach instead —
    the same subject-not-caller rule ``conversations.py`` applies (SEC-333), and
    the reason an admin stops seeing a fleet once the user who built the
    strategy has been cut off from it.

    Two cases have no subject to stand in, so the caller remains the principal:
    a strategy with no recorded creator (``created_by == 0``: everything written
    before the field existed), and one whose creator has no user record on this
    install (an imported or copied folder, a deleted user). Holding an admin to
    an id the install has never heard of protects nothing — the admin reads the
    same server through ``/servers/{name}/executors`` anyway — it only hides the
    fleet (CORR-704). A creator who *is* known but was blocked or lost the share
    still binds the admin.
    """
    from config_manager import get_config_manager

    cm = get_config_manager()
    creator = int(getattr(strategy, "created_by", 0) or 0)
    if creator and cm.is_admin(user.id) and cm.get_user(creator) is not None:
        return creator
    return user.id


def _may_use_strategy_server(server_name: str, principal: int) -> bool:
    """Whether ``principal`` may turn ``server_name`` into credentials.

    The stored-name predicate (SEC-334), which lives on the ConfigManager
    beside ``has_server_access`` because four other callers — the tick engine,
    session and toolset resolvers, and ``conversations.py`` — need the same
    rule and cannot import the web layer (ARCH-587). The level it applies is
    the TRADER floor ``check_server_access`` applies to every server-scoped web
    call.
    """
    from config_manager import get_config_manager, may_use_stored_server

    return may_use_stored_server(get_config_manager(), principal, server_name)


class StrategyClient(NamedTuple):
    """What ``_get_client_for_strategy`` resolved: a client, or why there is none."""

    client: Any
    server_name: str
    unavailable: Unavailable = ""


async def _get_client_for_strategy(
    strategy_dir: Path,
    default_config: dict | None,
    principal: int,
    session_dir: Path | None = None,
) -> StrategyClient:
    """Resolve a Hummingbot API client for a strategy, based on its config.yml.

    The single choke point where a strategy's stored server name becomes an
    authenticated client, and therefore where the name is checked against
    ``principal`` (SEC-334). Refusal is the state this module already renders —
    no client, no money — not an error. What it no longer does is look like the
    other two ways of having no client: ``unavailable`` says which of them it
    was (CORR-706), so an empty session and a withheld one are told apart. The
    reason carries nothing about the strategy's owner or its figures.

    ``session_dir``, when the caller already knows which session it is
    resolving a client for, pins ``_strategy_server``'s fallback to that
    session rather than the latest one (#296).
    """
    from config_manager import get_config_manager

    server_name = _strategy_server(strategy_dir, default_config, session_dir)
    if not server_name:
        return StrategyClient(None, "", "no_server")
    if not _may_use_strategy_server(server_name, principal):
        log.warning(
            "strategy: %s cannot reach server %s; serving it unpriced",
            principal,
            server_name,
        )
        return StrategyClient(None, server_name, "no_access")
    cm = get_config_manager()
    try:
        client = await cm.get_client(server_name)
    except Exception as e:
        log.warning("get_client(%s) failed: %s", server_name, e)
        return StrategyClient(None, server_name, "unreachable")
    return StrategyClient(client, server_name)


# ── Session-ownership PnL attribution ──
# The whole engine — session ownership resolution, owner-window tiling, the
# slice-and-merge fee rules, and the current-owner rule for the live open book —
# lives in condor.agents.attribution ([[ARCH-191]]), shared with the agent's own
# view (condor.agents.performance) so the dashboard and the tick loop compute
# from one implementation. This module keeps only HTTP concerns and the caches.


async def _compute_strategy_performance(
    run_key: str, strategy_dir: Path, default_config: dict | None, principal: int
):
    """Return list of AgentPerformanceModel, rolled-up totals and why unpriced.

    The third item is ``_get_client_for_strategy``'s ``unavailable`` reason,
    cached with the figures it explains so the two cannot disagree (CORR-706).

    The assembled rollup is cached ~30s (``_PERF_CACHE``); underneath, closed
    sessions/experiments are served from ``_CLOSED_PERF_CACHE`` so only active
    ids hit the backend after the TTL expires.

    The rollup cache is bucketed by whether ``principal`` may price this
    strategy at all, because otherwise the guard in ``_get_client_for_strategy``
    would hold for 30 seconds and then be handed the money anyway by whoever
    rendered the page first (SEC-334). ``_CLOSED_PERF_CACHE`` needs no such
    split: it is only ever read on the branch that already has a client.

    A render in which any executor fetch failed is kept only for
    ``_PERF_FAILED_TTL``, so the failed ids' $0 rows are never served for 30s.
    An ``unreachable`` render gets the same short entry (CORR-709): an outage is
    transient, and the first poll after the server recovers must price again.
    ``no_server``/``no_access`` stay cached for the full TTL.

    Concurrent callers that miss the cache share one walk (WR-03): the work
    runs as a single-flight task per cache key and writes the cache itself, so
    a caller cancelled by navigation neither abandons the fetch nor leaves the
    cache empty for the next one. Sharing by cache key is sharing by the same
    priced/unpriced bucket the cache already shares by.
    """
    priced = _may_use_strategy_server(
        _strategy_server(strategy_dir, default_config), principal
    )
    cache_key = f"perf:{run_key}" if priced else f"perf:{run_key}:unpriced"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    return await _PERF_INFLIGHT.run(
        cache_key,
        lambda: _render_strategy_performance(
            run_key, strategy_dir, default_config, principal, cache_key
        ),
    )


async def _render_strategy_performance(
    run_key: str,
    strategy_dir: Path,
    default_config: dict | None,
    principal: int,
    cache_key: str,
):
    """The uncached walk behind :func:`_compute_strategy_performance`.

    Writes ``cache_key`` itself, so the entry lands even when every caller that
    was waiting on this render has gone away.
    """
    from condor.agents.performance import fetch_agent_performance_batch

    ids = enumerate_agent_ids(run_key, strategy_dir)
    client, _server, unavailable = await _get_client_for_strategy(
        strategy_dir, default_config, principal
    )

    # An experiment's identity is on disk, not in the backend: a dry run
    # simulates and so books nothing, which is why it used to be dropped twice
    # over — once by a `trade_count == 0` filter that is the *definition* of a
    # dry run, and again whenever there was no client to price anything with.
    # Its mode and its error flag come from the snapshot file, so the row can be
    # built with or without a backend.
    exp_meta = {e["number"]: e for e in list_experiments(strategy_dir)}

    # Per-session executor fetches stay bot-free (bot_names=None below) so closed
    # sessions can be frozen; bot-mode PnL is distributed per session afterward by
    # apply_bot_mode_pnl from the controller history, which handles both fixed and
    # runtime-named (per-session config) bots.
    sessions: list[AgentPerformanceModel] = []
    fetch_failed = False
    if client and ids:
        from condor.agents.engine import get_all_engines

        # Split ids by state: closed sessions/experiments are immutable, so only
        # ids with a live engine (running/paused, incl. experiments) plus the
        # newest session — whose executors may still be closing out — are
        # re-fetched; everything else is served from the long-lived frozen cache.
        engine_ids = {e.agent_id for e in get_all_engines().values()}
        latest_session = max((n for _, n, k in ids if k == "session"), default=None)
        active_ids = {
            aid
            for aid, num, kind in ids
            if aid in engine_ids or (kind == "session" and num == latest_session)
        }
        # An id active again (e.g. restored engine) must not serve a stale
        # frozen value once it goes idle — evict so it gets one final fetch.
        for aid in active_ids:
            _CLOSED_PERF_CACHE.pop(aid, None)

        # Snapshot the frozen entries up front (marking them recently-used) so
        # an LRU eviction during the await below can't drop a session from
        # this render.
        frozen: dict[str, Any] = {}
        for aid, _, _ in ids:
            if aid not in active_ids:
                perf = _closed_perf_get(aid)
                if perf is not None:
                    frozen[aid] = perf

        fetch_ids = [aid for aid, _, _ in ids if aid in active_ids or aid not in frozen]

        perf_map: dict[str, Any] = {}
        failed_ids: set[str] = set()
        if fetch_ids:
            try:
                perf_map = await fetch_agent_performance_batch(
                    client, fetch_ids, None, failed_ids=failed_ids
                )
            except Exception as e:
                log.warning("fetch_agent_performance_batch(%s) failed: %s", run_key, e)
                perf_map = {}
                failed_ids = set(fetch_ids)
        # A failed id still comes back as an all-zero row (or not at all when
        # the batch raised); that is an outage, not a result worth caching.
        fetch_failed = bool(failed_ids)

        for agent_id, num, kind in ids:
            perf = perf_map.get(agent_id)
            if perf is None:
                perf = frozen.get(agent_id)
            if perf is None:
                continue
            # Freeze immutable results: fetched fine, no engine, not the newest
            # session, and nothing still open whose unrealized PnL could move.
            # Per-session perf is bot-free (the shared bot is merged once below),
            # so it is immutable for a closed session even in controller mode.
            if (
                agent_id in perf_map
                and agent_id not in active_ids
                and agent_id not in failed_ids
                and perf.open_count == 0
            ):
                _closed_perf_put(agent_id, perf)
            sessions.append(
                AgentPerformanceModel.from_perf(
                    perf,
                    agent_id=agent_id,
                    session_num=num,
                    kind=kind,
                    execution_mode=(
                        exp_meta.get(num, {}).get("execution_mode", "")
                        if kind == "experiment"
                        else ""
                    ),
                    error=(
                        bool(exp_meta.get(num, {}).get("error"))
                        if kind == "experiment"
                        else False
                    ),
                    started_at=(
                        session_start_epoch(strategy_dir, num)
                        if kind == "session"
                        else 0.0
                    ),
                )
            )

    # Every experiment on disk gets a row, whatever the backend could tell us
    # about it. The block above only runs `if client and ids`, and inside it a
    # fetch can still come back empty — so without this a dry run vanishes from
    # the sessions table on exactly the setup where it is most useful: no server
    # configured, nothing traded, just a simulated tick to read.
    experiments_with_rows = {s.session_num for s in sessions if s.kind == "experiment"}
    for num, meta in sorted(exp_meta.items(), reverse=True):
        if num in experiments_with_rows:
            continue
        sessions.append(
            AgentPerformanceModel(
                agent_id=f"{run_key}_e{num}",
                session_num=num,
                kind="experiment",
                execution_mode=meta.get("execution_mode", ""),
                error=bool(meta.get("error")),
            )
        )

    real_sessions = [s for s in sessions if s.kind == "session"]

    # Bot-mode: distribute each operated bot's PnL across the session windows that
    # produced it (realized/volume/trades per window; live unrealized/open on the
    # current operator). Direct-executor strategies are left untouched. Because the
    # bot is DISTRIBUTED — not duplicated — the totals below are a plain additive
    # sum of the rows and stay correct for both modes with no double counting.
    if client and real_sessions:
        # A failed bot snapshot is degraded, not empty: these rows lose their
        # unrealized PnL and open positions, so the 30s cache below must skip
        # them exactly as it skips a failed executor fetch ([[CORR-700]]).
        fetch_failed = (
            await apply_bot_mode_pnl(
                real_sessions, strategy_dir, default_config, client
            )
            or fetch_failed
        )

    totals = {
        "total_pnl": sum(s.total_pnl for s in real_sessions),
        "realized_pnl": sum(s.realized_pnl for s in real_sessions),
        "unrealized_pnl": sum(s.unrealized_pnl for s in real_sessions),
        "volume": sum(s.volume for s in real_sessions),
        "fees": sum(s.fees for s in real_sessions),
        "open_positions": sum(s.open_count for s in real_sessions),
        "trade_count": float(sum(s.trade_count for s in real_sessions)),
    }

    # A client came back, but it could not price this render: a connection
    # `get_client` still holds (it re-checks only every ~60s) to a backend that
    # has since gone down. Unreported, the failed ids' all-zero rows summed to a
    # loop that "traded nothing" — `0` where a reader needed "unavailable".
    if fetch_failed and not unavailable:
        unavailable = "unreachable"

    result = (sessions, totals, unavailable)
    # An outage is transient, not a config/permission state: keep it only long
    # enough to stop every poll re-walking a dead server, so the first poll a
    # few seconds after it recovers prices again (CORR-709, WR-03).
    if not fetch_failed and unavailable != "unreachable":
        _cache_set(cache_key, result)
    else:
        _cache_set(cache_key, result, _PERF_FAILED_TTL)
    return result


#: The money fields a running instance carries off its session's performance
#: row; absent a row, ``RunningInstance``'s own defaults apply.
_INSTANCE_PERF_FIELDS = {
    "realized_pnl",
    "unrealized_pnl",
    "total_pnl",
    "volume",
    "fees",
    "open_count",
    "closed_count",
    "win_rate",
}


def _instance_from_engine(
    engine, perf_by_id: dict, file_config: dict | None = None
) -> RunningInstance:
    # The same two reads the fleet band makes per live engine — a cached
    # summary read and a tail of actions.jsonl — reused rather than re-derived,
    # so "what the loop last did" cannot mean two different things in two
    # places. Both swallow their own errors and return empty.
    from condor.agents.config import config_drift
    from condor.agents.fleet_map import read_last_action, read_last_did

    info = engine.get_info()
    p = perf_by_id.get(info["agent_id"])
    return RunningInstance(
        agent_id=info["agent_id"],
        session_num=info["session_num"],
        status=info["status"],
        tick_count=info["tick_count"],
        # Absent a performance row, fall back to the engine's ``daily_pnl`` key,
        # which is the session's skill-data ``total_pnl`` despite its name.
        **(
            p.model_dump(include=_INSTANCE_PERF_FIELDS)
            if p
            else {"total_pnl": float(info["daily_pnl"])}
        ),
        server_name=info.get("server_name", ""),
        total_amount_quote=info.get("total_amount_quote", 100),
        trading_context=info.get("trading_context", ""),
        frequency_sec=info.get("frequency_sec", 60),
        tick_timeout_sec=info.get("tick_timeout_sec", 600),
        agent_key=info.get("agent_key", ""),
        active_model_id=info.get("active_model_id", "") or "",
        execution_mode=info.get("execution_mode", "loop"),
        risk_limits=info.get("risk_limits", {}),
        # The engine's own view against the file as it stands now. Computed here
        # because this is the one place both sides are already in hand, so no
        # caller re-implements the diff and they cannot drift apart
        # ([[FEAT-136]]).
        config_drift=config_drift(info, file_config) if file_config else {},
        last_tick_at=float(info.get("last_tick_at", 0.0) or 0.0),
        last_reading_at=float(info.get("last_reading_at", 0.0) or 0.0),
        last_successful_action_at=float(
            info.get("last_successful_action_at", 0.0) or 0.0
        ),
        last_tick_duration=float(info.get("last_tick_duration", 0.0) or 0.0),
        max_ticks=int(info.get("max_ticks", 0) or 0),
        last_action=read_last_action(getattr(engine, "journal", None)),
        last_did=read_last_did(engine),
        last_error=info.get("last_error", "") or "",
        throttled_venues=list(info.get("throttled_venues") or []),
    )


def _strategy_live_state(
    strategy_dir: Path,
    run_key: str,
    engines: list,
    perf_by_id: dict | None = None,
    file_config: dict | None = None,
) -> tuple[str, str, int, list[RunningInstance]]:
    """A strategy's headline ``(status, agent_id, tick_count, instances)``.

    The one place the rule lives: the first registered engine (running or
    paused) wins; with no engine, the latest session on disk; with neither,
    ``("idle", "", 0)``. Callers pass the engines in so their
    ``_get_engines_for`` seam stays theirs.

    ``instances`` is only built when ``perf_by_id`` is given: each one costs a
    journal summary read and an ``actions.jsonl`` tail per engine, which a
    status-only caller (the brain panel) must not pay — it gets ``[]``.

    ``file_config`` is the strategy's config as it stands on disk; pass it and
    each instance carries its effective-vs-file drift ([[FEAT-136]]). Only
    ``get_strategy`` does: it already returns that config as the response's
    ``config``, so the diff costs it no extra read. The list and card views omit
    it rather than loading a config per strategy for a badge their rows do not
    draw, and read as "no drift" — which is why the badge lives on the detail
    view that can actually tell.
    """
    instances: list[RunningInstance] = []
    if perf_by_id is not None:
        instances = [_instance_from_engine(e, perf_by_id, file_config) for e in engines]

    if engines:
        if instances:
            head = instances[0]
            return head.status, head.agent_id, head.tick_count, instances
        info = engines[0].get_info()
        return info["status"], info["agent_id"], info["tick_count"], instances

    disk_info = infer_latest_session_status(strategy_dir, run_key)
    if disk_info:
        return (
            disk_info["status"],
            disk_info["agent_id"],
            disk_info["tick_count"],
            instances,
        )
    return "idle", "", 0, instances


async def _build_strategy_summary(strategy, user: WebUser) -> StrategySummary:
    """Roll up disk + engine + performance state for one strategy.

    Takes the caller because the rollup is money: the figures come from the
    strategy's stored server, which is only queried for a principal that can
    still reach it (SEC-334).
    """
    run_key = _runkey(strategy.agent_slug, strategy.slug)
    strategy_dir = strategy.home

    try:
        sessions_perf, totals, unavailable = await _compute_strategy_performance(
            run_key,
            strategy_dir,
            strategy.default_config,
            _strategy_principal(strategy, user),
        )
    except Exception as e:
        log.warning("compute_strategy_performance(%s) failed: %s", run_key, e)
        sessions_perf, totals, unavailable = [], {}, ""
    perf_by_id = {p.agent_id: p for p in sessions_perf}

    engines = _get_engines_for(strategy.agent_slug, strategy.slug)
    status, agent_id, tick_count, instances = _strategy_live_state(
        strategy_dir, run_key, engines, perf_by_id
    )

    latest_session_pnl = 0.0
    if sessions_perf:
        latest = max(
            (p for p in sessions_perf if p.kind == "session"),
            key=lambda p: p.session_num,
            default=None,
        )
        if latest:
            latest_session_pnl = latest.total_pnl

    return StrategySummary(
        slug=strategy.slug,
        name=strategy.name,
        description=strategy.description,
        status=status,
        agent_id=agent_id,
        session_count=count_sessions(strategy_dir),
        experiment_count=count_experiments(strategy_dir),
        tick_count=tick_count,
        latest_session_pnl=latest_session_pnl,
        total_pnl=float(totals.get("total_pnl", 0.0)),
        total_volume=float(totals.get("volume", 0.0)),
        open_positions=int(totals.get("open_positions", 0)),
        server_name=_strategy_server(strategy_dir, strategy.default_config),
        unavailable=unavailable,
        instances=instances,
    )


# ── Agent routes ──


def _agent_is_new(slug: str) -> bool:
    """Whether ``slug``'s sidebar "New" badge should still be on.

    True only for a fresh Botcamp clone (``hub_slug`` set) not yet opened
    once (``hub_seen`` false) — see :func:`condor.agents.bundle.record_hub_install`
    and ``POST /agents/{slug}/hub-seen`` below, its only two writers.
    """
    from condor.agents import bundle as agent_bundle

    stamp = agent_bundle.read_stamp(agent_bundle.agent_home(slug))
    return bool(stamp and stamp.hub_slug and not stamp.hub_seen)


@router.get("", response_model=list[AgentSummary])
async def list_agents(user: WebUser = Depends(get_current_user)):
    """List all Agents, each with its strategies and their status."""
    agents = _agent_store().list_all()
    store = _strategy_store()

    # Flatten every (agent, strategy) summary into a single gather so all
    # per-strategy performance fetches run concurrently across all agents,
    # not just within each agent (cold-cache latency O(1) round-trips).
    coros = []
    owners: list[str] = []
    for agent in agents:
        for strategy in store.list(agent.slug):
            coros.append(_build_strategy_summary(strategy, user))
            owners.append(agent.slug)

    summaries = await asyncio.gather(*coros, return_exceptions=True)

    by_agent: dict[str, list[StrategySummary]] = {agent.slug: [] for agent in agents}
    for owner_slug, summary in zip(owners, summaries):
        if isinstance(summary, StrategySummary):
            by_agent[owner_slug].append(summary)

    results: list[AgentSummary] = []
    for agent in agents:
        strat_summaries = by_agent[agent.slug]
        results.append(
            AgentSummary(
                slug=agent.slug,
                name=agent.name,
                description=agent.description,
                when_to_consult=agent.consult_hint,
                agent_key=agent.agent_key,
                server_name=agent.server_name,
                strategy_count=len(strat_summaries),
                strategies=strat_summaries,
                is_new=_agent_is_new(agent.slug),
                **_aggregate_strategy_perf(strat_summaries),
            )
        )
    return results


def _aggregate_strategy_perf(strategies: list[StrategySummary]) -> dict[str, Any]:
    """Roll up per-strategy performance into agent-level aggregates for summary cards."""
    return {
        "status": (
            "running" if any(s.status == "running" for s in strategies) else "idle"
        ),
        "session_count": sum(s.session_count for s in strategies),
        "experiment_count": sum(s.experiment_count for s in strategies),
        "tick_count": sum(s.tick_count for s in strategies),
        "latest_session_pnl": sum(s.latest_session_pnl for s in strategies),
        "total_pnl": sum(s.total_pnl for s in strategies),
        "total_volume": sum(s.total_volume for s in strategies),
        "open_positions": sum(s.open_positions for s in strategies),
        "instances": [inst for s in strategies for inst in s.instances],
    }


# ── Delegation status/list routes ──
# NOTE: Starlette matches routes in registration order, so these literal
# /delegations paths MUST be registered before the /{slug} catch-all below;
# otherwise GET /agents/delegations would match get_agent with
# slug="delegations" and 404.


def _is_admin(user: WebUser) -> bool:
    from config_manager import get_config_manager

    return get_config_manager().is_admin(user.id)


def _delegation_scope(user: WebUser) -> int | None:
    """Whose delegations this caller reads: their own, or everyone's.

    The store is partitioned by owner (FEAT-051), so this is resolved *before*
    a path is built — the same idiom as ``_owner()`` in ``conversations.py``. A
    non-admin does not get someone else's record refused; they cannot name it.
    ``None`` is the admin scope, and the only one that reaches the unowned
    legacy records.
    """
    return None if _is_admin(user) else user.id


# What the store's three status words mean in the wire's vocabulary. `ok` is a
# run that finished, `error` one that raised — both exact. `timeout` is neither:
# the snippet was cut off by its budget, which the store bothered to record and
# the feed therefore keeps rather than flattening into "error".
_CODE_STATUS = {"ok": "done", "error": "error", "timeout": "timeout"}


def _code_run_row(entry: dict) -> dict:
    """A code-run index entry, in the shape the history feed already renders.

    A wire concern, so it lives beside the route and not in
    :class:`condor.code_runs.CodeRunStore` — that store knows nothing about
    delegations and gains nothing by learning.

    The fields a code run has no answer for (a caller, a conversation, a tool
    count) carry the empty value the wire already uses for "not recorded".
    ``ended_at`` is derived from a
    duration the store actually measured, so the feed's median is a real number
    rather than a stand-in.
    """
    created = entry.get("created") or 0.0
    return {
        "task_id": entry.get("id") or "",
        "agent": entry.get("agent") or "",
        "kind": KIND_CODE,
        "task": entry.get("label") or "",
        "status": _CODE_STATUS.get(entry.get("status") or "", "unknown"),
        "user_id": entry.get("user_id") or 0,
        "started_at": created,
        "ended_at": created + (entry.get("duration_ms") or 0) / 1000,
        "caller": "",
        "conversation_id": "",
        "chat_id": 0,
        "server_name": None,
        "tool_count": 0,
    }


def _can_see_delegation(record: dict, user: WebUser) -> bool:
    """Admins see everything; everyone else only what they started.

    Still a guard, no longer the fence. On disk the store is partitioned by
    owner, so a scoped read cannot return a foreign record at all; what is left
    for this check is the *live registry*, which is one dict for the whole
    process, and the unowned legacy records an admin can reach — unowned must
    not mean unguarded.
    """
    return _is_admin(user) or (
        bool(record.get("user_id")) and record["user_id"] == user.id
    )


def _visible_record(task_id: str, user: WebUser) -> dict:
    """A delegation record: live if this process still holds it, else from disk.

    The fallback is what makes every read route work for a task that outlived
    the process that ran it (FEAT-035) — the registry stays the authority for
    anything running *now*, and history answers for everything else.

    403 when the process still holds a task that is not this caller's; 404 once
    it is on disk, because there the caller's id is a path segment and a
    stranger's record is not refused so much as unnameable.
    """
    from condor.agents.delegate import get_delegation
    from condor.agents.delegation_history import read_history

    dt = get_delegation(task_id)
    record = (
        dt.to_dict()
        if dt is not None
        else read_history(_delegation_scope(user), task_id)
    )
    if record is None:
        raise HTTPException(status_code=404, detail=f"Delegation '{task_id}' not found")
    if not _can_see_delegation(record, user):
        raise HTTPException(status_code=403, detail="Not your delegation")
    return record


@router.get("/fleet-map", response_model=FleetMapResponse)
async def get_fleet_map(user: WebUser = Depends(get_current_user)):
    """Who owns which trading, and what their loop is doing (FEAT-096).

    The join key the ``/bots`` browser groups by: one row per
    ``(agent, strategy)``, carrying the namespace that proves bot ownership, the
    agent ids that tag standalone executors, and the live loop's state.

    Deliberately *not* part of ``GET /agents``, which fans out a performance
    fetch per session of every strategy and is the most expensive read in the
    app. This one makes **no Hummingbot API call at all** — a memoised directory
    walk, the in-memory loop registry, and (for ``diagnostics``) a kernel load
    reading plus one incremental read of the local call log — so the bots page
    can poll it.

    A literal path, and so registered before the ``/{slug}`` catch-all above.
    """
    from condor.agents.deed_index import build_deed_index
    from condor.agents.diagnostics import api_lag, host_load
    from condor.agents.fleet_map import build_fleet_map
    from condor.agents.throttle import ledger

    index = build_deed_index()
    # The diagnostics block rides along because it costs nothing the map does
    # not already cost: a kernel load reading, counters the poller already
    # keeps, and one incremental read of the local call log. A separate route
    # would have been a second poll, which is the one thing FEAT-141 may not
    # add.
    book = ledger()
    book.ingest()
    return FleetMapResponse(
        owners=[FleetOwnerModel(**asdict(owner)) for owner in build_fleet_map()],
        deeds=DeedIndexModel(
            bots={
                name: DeedRefModel(**asdict(ref)) for name, ref in index.bots.items()
            },
            since=index.since,
        ),
        diagnostics=FleetDiagnosticsModel(
            host=HostLoadModel(**host_load()),
            api_lag=[ApiLagModel(**row) for row in api_lag()],
            venues=[VenueConditionModel(**row) for row in book.venue_conditions()],
            callers=[CallerVolumeModel(**row) for row in book.caller_volume()],
        ),
    )


@router.get("/venue-conditions", response_model=VenueConditionsResponse)
async def get_venue_conditions(user: WebUser = Depends(get_current_user)):
    """Which venues are refusing us, and which agent spent the host's budget.

    The accounting FEAT-138 added, read off the shared call log every MCP
    subprocess appends to (:mod:`condor.agents.throttle`). Two folds of the same
    counters, because they answer two different questions: ``venues`` is a
    condition of the venue (never of an agent), and ``callers`` names the agent
    and session whose call volume consumed a host.

    Makes no Hummingbot API call and no network call at all — one incremental
    read of a local log — so a diagnostics view can poll it.

    A literal path, and so registered before the ``/{slug}`` catch-all.
    """
    from condor.agents.throttle import ledger

    book = ledger()
    book.ingest()
    return VenueConditionsResponse(
        venues=[VenueConditionModel(**row) for row in book.venue_conditions()],
        callers=[CallerVolumeModel(**row) for row in book.caller_volume()],
    )


@router.get("/stuck-swaps", response_model=StuckSwapsResponse)
async def get_stuck_swaps(
    server_name: str,
    limit: int = 100,
    user: WebUser = Depends(get_current_user),
):
    """Swaps still ``SUBMITTED`` on one server, with how long each is unverifiable.

    The diagnostic FEAT-140 adds for GitHub #278: a swap leaves ``SUBMITTED``
    only after a status read *succeeds*, so a failing Gateway ping keeps one
    there indefinitely and the dashboard showed an hourglass with no duration
    and no exit. Every row says how long, and the ones past
    :func:`condor.swap_watch.unverifiable_after_seconds` are repeated under
    ``alerts``.

    Unlike ``/venue-conditions`` this does make one API call — the swap search —
    so it is not free to poll at a venue-condition cadence. An unreachable
    server reads as ``server_online: false`` with the hint, never as "no stuck
    swaps": the whole failure mode here is a server that cannot be asked.

    A literal path, and so registered before the ``/{slug}`` catch-all.
    """
    from condor.swap_watch import unverifiable_after_seconds, watch

    client = await _controller_client(user, server_name)
    threshold = unverifiable_after_seconds()
    try:
        raw = await client.gateway_swap.search_swaps(
            status="SUBMITTED", limit=max(1, min(int(limit), 1000))
        )
    except Exception as exc:
        # The hint reaches a browser, so it carries the API's own message and
        # never ``str(exc)`` — an aiohttp error stringifies with the backend's
        # host and port in it (SEC-116).
        from condor.fetchers.executors import describe_executor_error

        log.warning("Stuck-swap search on '%s' failed: %s", server_name, exc)
        _status, message = describe_executor_error(exc)
        return StuckSwapsResponse(
            server_name=server_name,
            threshold_seconds=threshold,
            server_online=False,
            error_hint=f"Could not search swaps on '{server_name}': {message}",
        )

    rows = raw.get("data") or [] if isinstance(raw, dict) else raw or []
    book = watch()
    book.observe(rows)
    return StuckSwapsResponse(
        server_name=server_name,
        threshold_seconds=threshold,
        swaps=[StuckSwapModel(**row) for row in book.conditions(rows)],
        alerts=[StuckSwapModel(**row) for row in book.alerts(rows)],
    )


@router.post("/stuck-swaps/{transaction_hash}/resolve")
async def resolve_stuck_swap(
    transaction_hash: str,
    server_name: str,
    network: str | None = None,
    user: WebUser = Depends(get_current_user),
) -> ResolveSwapResponse:
    """Ask the server to resolve one stuck swap. Condor sets no swap state.

    The operator half of FEAT-140's exit, over the same
    :func:`condor.swap_watch.resolve` the ``resolve_swap`` MCP tool calls, so an
    agent and an operator cannot resolve a swap by different routes. The server
    reads the chain and records the outcome; the answer here is its answer.

    A server that does not serve the route answers 404, which comes back as
    ``supported: false`` and an ``error_hint`` — a capability answer, not an
    outage — and nothing has changed anywhere. Condor never marks the swap
    itself: it does not track swap confirmation and has no chain read, so a
    local status would be exactly the invented fact this feature exists to
    avoid.

    A literal prefix, and so registered before the ``/{slug}`` catch-all.
    """
    from condor.swap_watch import SwapResolveUnsupported
    from condor.swap_watch import resolve as resolve_swap

    client = await _controller_client(user, server_name)
    try:
        answered = await resolve_swap(client, transaction_hash, network=network)
    except SwapResolveUnsupported as exc:
        return ResolveSwapResponse(
            transaction_hash=transaction_hash,
            server_name=server_name,
            supported=False,
            error_hint=(
                f"'{server_name}' does not offer a swap resolve route ({exc}). "
                f"Nothing was changed; the swap is still SUBMITTED and "
                f"unverifiable."
            ),
        )
    except Exception as exc:
        from condor.web.routes._errors import upstream_error

        log.warning("Resolving swap on '%s' failed: %s", server_name, exc)
        raise upstream_error(f"Failed to resolve the swap on '{server_name}'", exc)

    result = answered.get("result")
    return ResolveSwapResponse(
        transaction_hash=transaction_hash,
        server_name=server_name,
        result=result if isinstance(result, dict) else {"answer": result},
    )


@router.get("/delegations")
async def list_delegations(user: WebUser = Depends(get_current_user)):
    """List in-flight and finished delegations (this process).

    Returns the full record per task (status + result/error) so the dashboard can
    render an at-a-glance list without a follow-up fetch per row. The registry is
    in-memory and small (ephemeral, per-process), so the payload stays cheap.

    Scoped to the caller's own delegations; admins get the whole registry.
    """
    from condor.agents.delegate import get_all_delegations

    visible = _is_admin(user)
    return {
        "delegations": [
            dt.to_dict()
            for dt in get_all_delegations().values()
            if visible or dt.user_id == user.id
        ]
    }


@router.get("/delegations/history")
async def list_delegation_history(
    agent: str | None = None,
    kind: str = "",
    limit: int = 100,
    user: WebUser = Depends(get_current_user),
):
    """Every agent run ever recorded, newest first — across restarts (FEAT-035).

    Registered above ``/delegations/{task_id}`` so the literal path wins, for the
    same reason the whole block sits above ``/{slug}``.

    The path name is historical, like the directory it reads: since FEAT-058 the
    store holds more than delegations, so this route answers "what did this agent
    do" and not only "what was it handed in the background". ``kind`` picks a
    channel — ``""`` is all of them (an agent's Activity tab, which still lists
    which lists the consults an agent answered alongside its background tasks),
    ``"delegate"`` is background tasks only (the chat dock).

    Since FEAT-061 a third channel merges in from a different store: ``"code"``
    is a snippet the agent ran, read from :class:`condor.code_runs.CodeRunStore`
    and projected by :func:`_code_run_row`. That source is gated on
    ``_may_run_code`` in addition to the ownership scope, because a run's
    recorded stdout is as sensitive as running the snippet was; a caller without
    that grant gets no code rows and an empty ``?kind=code``, not a 403.

    Returns *summary* rows: the bodies (``result``/``error``) are dropped, since
    a hundred rows must not ship a hundred answers — a row that gets opened
    fetches itself from ``/delegations/{task_id}``. Live tasks are included from
    the registry (and shadow their own on-disk copy), so this list is complete on
    its own rather than only telling half the story.
    """
    from condor.agents.delegate import get_all_delegations
    from condor.agents.delegation_history import list_history
    from condor.agents.run_records import KIND_DELEGATE
    from condor.code_runs import get_code_run_store
    from condor.web.routes.code import _may_run_code

    # Everything in the registry is a delegation by construction, so any other
    # kind filter simply excludes it rather than needing a field to test.
    #
    # The registry is one dict for the whole process, so it is scoped to the
    # caller here with `list_delegations`' predicate (CORR-688): a stranger's
    # live task must never reach `records`, where it would take a slot of the
    # `limit` page and only then be dropped, leaving a short page while more
    # of the caller's own history sits on disk.
    see_all = _is_admin(user)
    live = (
        {
            dt.task_id: dt.to_dict()
            for dt in get_all_delegations().values()
            if agent in (None, dt.agent_slug) and (see_all or dt.user_id == user.id)
        }
        if kind in ("", KIND_DELEGATE)
        else {}
    )
    # In a worker thread, not on the loop (PERF-293): the on-disk half of this
    # list is a directory walk that reads a ``status.json`` per recorded run, up
    # to retention's caps, and this loop is also uvicorn's and the Telegram
    # poller's. Same reason and same shape as the sharing routes (PERF-235); the
    # live registry above and the code-run index below are in-memory reads and
    # stay inline.
    history = await asyncio.to_thread(
        list_history,
        user_id=_delegation_scope(user),
        agent_slug=agent,
        kind=kind or None,
        limit=limit,
    )
    records = [r for r in history if r["task_id"] not in live]
    records.extend(live.values())

    # The third source (FEAT-061). It lives in its own store, keyed by an
    # in-record owner rather than by a path segment, so the merge is where the
    # two ownership models meet — scoped by the same `_delegation_scope`
    # expression the other two use, which is exactly `_owner_filter`'s contract
    # in reports.py.
    #
    # `_may_run_code` gates the whole source: a run's stdout is whatever the
    # snippet printed, and a caller who may not run code has no business reading
    # one. `?kind=code` then returns an empty list rather than a 403 — a filter
    # over a kind you have none of is honestly empty. The cost is deliberate: a
    # revoked grant also closes the window on that user's own past runs.
    if kind in ("", KIND_CODE) and _may_run_code(user.id):
        records.extend(
            _code_run_row(e)
            for e in get_code_run_store().list(
                agent=agent, limit=limit, user_id=_delegation_scope(user)
            )
        )

    records.sort(key=lambda r: r.get("started_at") or 0.0, reverse=True)
    # The final guard filters *before* the page is cut, never after (CORR-688):
    # a row the caller may not see must not count toward `limit`.
    visible_records = [r for r in records if _can_see_delegation(r, user)]

    return {
        "delegations": [
            {k: v for k, v in r.items() if k not in ("result", "error")}
            for r in visible_records[:limit]
        ]
    }


@router.get("/delegations/{task_id}")
async def get_delegation_status(
    task_id: str, user: WebUser = Depends(get_current_user)
):
    """Get a delegation's status + result/error, live or from disk."""
    return _visible_record(task_id, user)


@router.get("/delegations/{task_id}/events")
async def get_delegation_events(
    task_id: str, user: WebUser = Depends(get_current_user)
):
    """Chronological session transcript for a delegation (this process).

    Split from ``get_delegation_status`` on purpose: that route feeds the MCP
    `delegate` tool -- an *agent* polling its own task, which must not be handed
    the whole reasoning stream -- while this one feeds a *human* watching the
    work happen. Same data, opposite appetites for verbosity.

    ``status`` rides along so a client knows when to stop polling without a
    second request.

    Once the process that ran it is gone the events come from the sidecar on
    disk, in the same projection — so a finished delegation renders exactly like
    a running one. Records older than that sidecar have only their markdown
    transcript, returned in ``markdown`` for the client to render instead.
    """
    from condor.agents.delegate import events_for_wire, get_delegation
    from condor.agents.delegation_history import read_history_events

    record = _visible_record(task_id, user)
    dt = get_delegation(task_id)
    if dt is not None:
        events, markdown = events_for_wire(dt.events), ""
    else:
        # The record is already authorized, so read the transcript from its own
        # owner's directory rather than searching for it again.
        events, markdown = read_history_events(record.get("user_id") or None, task_id)

    return {
        "task_id": task_id,
        "status": record["status"],
        "events": events,
        "markdown": markdown,
    }


@router.post("/delegations/{task_id}/stop")
async def stop_delegation_route(
    task_id: str, user: WebUser = Depends(get_current_user)
):
    """Cancel a running delegation (status -> stopped).

    Gated on the record rather than the live object so stopping something this
    process no longer holds answers ``stopped: false`` — the honest outcome —
    instead of a 404 that reads like the task never existed.
    """
    from condor.agents.delegate import stop_delegation

    _visible_record(task_id, user)
    stopped = await stop_delegation(task_id)
    return {"stopped": stopped}


@router.get("/{slug}", response_model=AgentDetail)
async def get_agent(slug: str, user: WebUser = Depends(get_current_user)):
    """Get Agent detail + its strategies."""
    agent = _get_agent(slug)
    strategies = _strategy_store().list(slug)
    summaries = await asyncio.gather(
        *[_build_strategy_summary(s, user) for s in strategies],
        return_exceptions=True,
    )
    strat_summaries = [s for s in summaries if isinstance(s, StrategySummary)]

    return AgentDetail(
        slug=agent.slug,
        name=agent.name,
        description=agent.description,
        agent_md=agent.source.read_text() if agent.source else "",
        agent_key=agent.agent_key,
        tools=agent.tools,
        when_to_consult=agent.consult_hint,
        server_required=agent.server_required,
        server_name=agent.server_name,
        strategies=strat_summaries,
    )


# ── The brain, as one read ──
#
# What the model is handed at the top of every turn — its AGENT.md, the two
# indexes ``condor.memory.context`` injects, its tool allowlist, its routine
# catalog and its strategies — read back for the human on the other side of the
# conversation. Each library is fetched behind its own guard: a store that
# cannot be read leaves its section empty rather than blanking the panel, the
# same rule the prompt builder already follows for the same stores.


def _skill_store_for(slug: str):
    """The Agent's library as the **operator** sees it: muted playbooks included.

    Every read behind this panel wants the whole library — the one view that has
    to show you what you switched off is the one you switch it off from. The
    Agent's own view is the store's default (``include_muted=False``), which is
    what every injection site and the MCP tool build.
    """
    from condor.memory import SkillStore

    return SkillStore(slug, include_muted=True)


def _memory_store_for(slug: str, user_id: int):
    from condor.memory import MemoryStore

    return MemoryStore(user_id, slug)


def _proposals():
    from condor.memory import proposals

    return proposals


def _strategy_cards(slug: str) -> list[StrategyCard]:
    """Strategy rows without the performance rollup.

    ``_build_strategy_summary`` fans out to the Hummingbot API for every
    session's executors; this panel only ever says "running" or "idle", so it
    reads the same two sources that answer *that* — the live supervisor, then
    disk — and nothing else.
    """
    cards: list[StrategyCard] = []
    for strategy in _strategy_store().list(slug):
        engines = _get_engines_for(slug, strategy.slug)
        status, *_ = _strategy_live_state(
            strategy.home, _runkey(slug, strategy.slug), engines
        )
        cards.append(
            StrategyCard(
                slug=strategy.slug,
                name=strategy.name,
                description=strategy.description,
                status=status,
            )
        )
    return cards


def _routine_cards(slug: str) -> list[RoutineCard]:
    """Every routine this Agent may run — its own library over the shared one.

    The operator view, like :func:`_skill_store_for`: muted routines are listed
    and flagged rather than hidden, so the switch that muted one is still there
    to switch it back.

    This panel is where the operator reads imported code and decides, so it
    is the one surface that must never be the thing that runs it (FEAT-147) —
    for a routine still awaiting execution consent *and* for one a hub
    install already granted it. Only the shared library, which never came
    from an import and is never gated, is read through normal discovery; the
    agent's own library is read statically, via :func:`agent_routine_overview`,
    regardless of its consent state.
    """
    from condor.memory.mutes import load_mutes
    from routines.base import (
        _merged_from,
        agent_routine_overview,
        shared_routines_roots,
    )

    own = {row.name: row for row in agent_routine_overview(slug)}
    muted = load_mutes(slug)["routines"]
    cards = [
        RoutineCard(
            name=name,
            description=info.description,
            continuous=info.is_continuous,
            source=info.source,
            category=info.category,
            muted=name in muted,
        )
        for name, info in sorted(_merged_from(shared_routines_roots()).items())
        if name not in own
    ]
    cards.extend(
        RoutineCard(
            name=row.name,
            description=row.description,
            continuous=row.continuous,
            source=f"agent:{slug}",
            category=row.category,
            muted=row.muted,
            pending=not row.allowed,
            pending_reason=row.pending_reason,
        )
        for row in own.values()
    )
    return cards


def _controller_cards(slug: str) -> list[ControllerCard]:
    """The controllers this Agent can sync — its own folder over ``_shared``.

    A filesystem walk and nothing else: the per-server verdict is the tab's own
    lazy fetch, so an unreachable server can never stall this panel.
    """
    from condor.agent_controllers import agent_controllers

    return [
        ControllerCard(
            name=src.name,
            controller_type=src.controller_type,
            description=src.description,
            styles=list(src.samples),
            shared=src.shared,
            stock=src.stock,
            type_error=src.type_error,
        )
        for src in agent_controllers(slug).values()
    ]


def _tool_cards(slug: str, allowlist: list[str]) -> list[ToolCard]:
    """The seat's real tool surface, each row carrying its two flags.

    ``condor.runtime.toolsets.seat_tools`` is the single place that knows what a
    seat mounts, so the panel asks it rather than re-deriving the rings here.
    It reads the two ``profiles.py`` leaf modules — never ``server.py``, whose
    import parses argv and builds a ``MCPServer`` singleton.
    """
    from condor.runtime.toolsets import canonical_tool_name, seat_tools

    named = {canonical_tool_name(name) for name in allowlist}
    return [
        ToolCard(**row, allowlisted=row["name"] in named) for row in seat_tools(slug)
    ]


@router.get("/{slug}/brain", response_model=AgentBrain)
async def get_agent_brain(slug: str, user: WebUser = Depends(get_current_user)):
    """The Agent's identity and its four libraries, for the panel behind the chat.

    Memory is per ``(agent, user)``, so this returns *the caller's* memories
    with this Agent and never another user's — the same scope the Agent's own
    ``manage_memory`` runs under.
    """
    agent = _get_agent(slug)

    agent_md_path = agent.source

    skills: list[SkillCard] = []
    try:
        skills = [SkillCard(**row) for row in _skill_store_for(agent.slug).catalog()]
    except Exception:
        log.debug("brain: skill catalog failed for %s", slug, exc_info=True)

    proposal: SkillProposal | None = None
    try:
        pending = _proposals().get(agent.slug)
        proposal = SkillProposal(**pending) if pending else None
    except Exception:
        log.debug("brain: skill proposal failed for %s", slug, exc_info=True)

    memories: list[MemoryCard] = []
    try:
        memories = [
            MemoryCard(**row)
            for row in _memory_store_for(agent.slug, user.id).catalog()
        ]
    except Exception:
        log.debug("brain: memory catalog failed for %s", slug, exc_info=True)

    routines: list[RoutineCard] = []
    try:
        routines = _routine_cards(agent.slug)
    except Exception:
        log.debug("brain: routine catalog failed for %s", slug, exc_info=True)

    strategies: list[StrategyCard] = []
    try:
        strategies = _strategy_cards(agent.slug)
    except Exception:
        log.debug("brain: strategy cards failed for %s", slug, exc_info=True)

    tools: list[ToolCard] = []
    try:
        tools = _tool_cards(agent.slug, agent.tools)
    except Exception:
        log.debug("brain: tool cards failed for %s", slug, exc_info=True)

    controllers: list[ControllerCard] = []
    try:
        controllers = _controller_cards(agent.slug)
    except Exception:
        log.debug("brain: controller cards failed for %s", slug, exc_info=True)

    return AgentBrain(
        slug=agent.slug,
        name=agent.name,
        description=agent.description,
        agent_md=agent_md_path.read_text() if agent_md_path else "",
        agent_key=agent.agent_key,
        when_to_consult=agent.consult_hint,
        server_required=agent.server_required,
        server_name=agent.server_name,
        tools=tools,
        tools_unrestricted=not agent.tools,
        skills=skills,
        skill_proposal=proposal,
        memories=memories,
        routines=routines,
        strategies=strategies,
        controllers=controllers,
    )


@router.get("/{slug}/skills/{name}", response_model=SkillBody)
async def get_agent_skill(
    slug: str, name: str, user: WebUser = Depends(get_current_user)
):
    """Read one of the Agent's playbooks in full — what ``manage_skill`` reads."""
    from condor.memory.mutes import is_muted
    from condor.memory.store import _slugify

    agent = _get_agent(slug)
    # The operator store, so a muted playbook still opens — you cannot decide
    # whether to unmute something you are not allowed to read.
    skill = _skill_store_for(agent.slug).read(name)
    if not skill:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")
    return SkillBody(
        slug=name, muted=is_muted(agent.slug, "skill", _slugify(name)), **skill
    )


@router.get("/{slug}/memories/{name}", response_model=MemoryBody)
async def get_agent_memory(
    slug: str, name: str, user: WebUser = Depends(get_current_user)
):
    """Read one of the caller's memories with this Agent in full."""
    agent = _get_agent(slug)
    body = _memory_store_for(agent.slug, user.id).read(name)
    if body is None:
        raise HTTPException(status_code=404, detail=f"Memory '{name}' not found")
    return MemoryBody(name=name, body=body)


@router.get("/{slug}/starters", response_model=StarterList)
async def get_agent_starters(slug: str, user: WebUser = Depends(get_current_user)):
    """The openers this Agent learned *this caller* asks it for (FEAT-073).

    Per-user by the same dependency that makes ``/memories`` per-user, because
    "what you keep asking for" is a fact about one person and serving another's
    would be the bug, not a nicety.

    **Learned rows only — the static defaults are never sent.** The client has
    always owned its own cold-start copy and still does, so the split stays
    clean: the server knows what was learned, the client knows what to say when
    nothing has been. A user with nothing learned therefore gets an empty list
    and sees exactly today's chips.
    """
    from condor.agents import starters as starters_store

    agent = _get_agent(slug)
    rows = starters_store.top(user.id, agent.slug, limit=STARTERS_SERVED)
    return StarterList(
        starters=[
            StarterRow(
                title=row.label,
                hint=row.hint,
                prompt=row.label,
                icon=row.icon,
                skill=row.skill,
            )
            for row in rows
        ]
    )


# ── The brain, written back ──
#
# The stores behind these already own every rule that matters — a shared
# playbook is read-only for the agent that only inherits it, a memory belongs to
# one ``(agent, user)`` pair — and they signal a refusal by *returning* an
# ``{"error": ...}`` dict rather than raising. So each route below is the same
# three lines: call the store, turn an error dict into a 400, hand back what the
# panel needs to re-render. Nothing here re-implements a guard.


def _store_result(result: dict) -> dict:
    """Pass a store's answer through, or raise its refusal as a 400."""
    if isinstance(result, dict) and result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/{slug}/skills")
async def create_agent_skill(
    slug: str, req: SkillWriteRequest, user: WebUser = Depends(get_current_user)
):
    """Add a playbook to this Agent's own library.

    ``shared`` is deliberately not accepted: publishing to every assistant is
    Condor's own decision (see ``SkillStore.can_publish``) and is not something
    a panel button should do silently.
    """
    agent = _get_agent(slug)
    _require_no_foreign_live_run_for_agent(agent.slug, user)
    return _store_result(
        _skill_store_for(agent.slug).create(
            name=req.name,
            description=req.description,
            when_to_use=req.when_to_use,
            body=req.body,
            references_routine=req.references_routine,
            source="web",
        )
    )


@router.put("/{slug}/skills/{name}")
async def update_agent_skill(
    slug: str,
    name: str,
    req: SkillWriteRequest,
    user: WebUser = Depends(get_current_user),
):
    """Patch one of the Agent's playbooks, leaving unsent fields alone."""
    agent = _get_agent(slug)
    _require_no_foreign_live_run_for_agent(agent.slug, user)
    fields: dict[str, Any] = {}
    for key in ("description", "when_to_use", "body"):
        if getattr(req, key):
            fields[key] = getattr(req, key)
    # `None` means "leave it alone"; `""` means "unlink the routine".
    if req.references_routine is not None:
        fields["references_routine"] = req.references_routine
    return _store_result(_skill_store_for(agent.slug).edit(name, **fields))


@router.delete("/{slug}/skills/{name}")
async def delete_agent_skill(
    slug: str, name: str, user: WebUser = Depends(get_current_user)
):
    """Delete one of the Agent's playbooks. Refuses an inherited shared one."""
    agent = _get_agent(slug)
    _require_no_foreign_live_run_for_agent(agent.slug, user)
    # `delete` answers `True`, `False` for an unknown slug, or a refusal dict.
    result = _skill_store_for(agent.slug).delete(name)
    if isinstance(result, dict):
        raise HTTPException(
            status_code=400, detail=result.get("error", f"Cannot delete '{name}'")
        )
    if not result:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")
    return {"deleted": True}


@router.post("/{slug}/skill-proposals/accept")
async def accept_agent_skill_proposal(
    slug: str, user: WebUser = Depends(get_current_user)
):
    """Turn the offered playbook into a real one in this Agent's own library.

    This is the human in "the agent proposes, a human accepts" (FEAT-074) — the
    only path by which a proposed playbook ever reaches a prompt. The store does
    the work with the same ``create`` the panel's New playbook button uses, so
    what lands is an ordinary skill from here on.
    """
    agent = _get_agent(slug)
    _require_no_foreign_live_run_for_agent(agent.slug, user)
    return _store_result(_proposals().accept(agent.slug))


@router.delete("/{slug}/skill-proposals")
async def discard_agent_skill_proposal(
    slug: str, user: WebUser = Depends(get_current_user)
):
    """Throw the offered playbook away. The library is untouched either way."""
    agent = _get_agent(slug)
    _require_no_foreign_live_run_for_agent(agent.slug, user)
    if not _proposals().discard(agent.slug):
        raise HTTPException(status_code=404, detail="No proposal is pending")
    return {"discarded": True}


@router.put("/{slug}/memories/{name}")
async def save_agent_memory(
    slug: str,
    name: str,
    req: MemoryWriteRequest,
    user: WebUser = Depends(get_current_user),
):
    """Write one of the caller's memories with this Agent — create or overwrite.

    Scoped to ``(agent, caller)`` like the read above, so this can only ever
    touch the memories this user's own conversations with the Agent produced.
    """
    agent = _get_agent(slug)
    return _store_result(
        _memory_store_for(agent.slug, user.id).write(
            name=name,
            content=req.content,
            description=req.description,
            type=req.type,
            source="web",
        )
    )


@router.delete("/{slug}/memories/{name}")
async def delete_agent_memory(
    slug: str, name: str, user: WebUser = Depends(get_current_user)
):
    """Forget one of the caller's memories with this Agent."""
    agent = _get_agent(slug)
    if not _memory_store_for(agent.slug, user.id).delete(name, source="web"):
        raise HTTPException(status_code=404, detail=f"Memory '{name}' not found")
    return {"deleted": True}


@router.post("/{slug}/hub-seen")
async def mark_hub_agent_seen(slug: str, user: WebUser = Depends(get_current_user)):
    """Retire a cloned agent's sidebar "New" badge — the rail calls this the
    first time its row is opened.

    A no-op for an agent never installed from the hub, or already seen: the
    badge only ever goes from on to off, never back.
    """
    from condor.agents import bundle as agent_bundle

    agent = _get_agent(slug)
    home = agent_bundle.agent_home(agent.slug)
    stamp = agent_bundle.read_stamp(home)
    if stamp and stamp.hub_slug and not stamp.hub_seen:
        agent_bundle.write_stamp(home, stamp.model_copy(update={"hub_seen": True}))
    return {"ok": True}


def _create_refusal(exc: ValueError) -> HTTPException:
    """A store's create refusal as HTTP: 409 for a taken name, 400 otherwise.

    Uncaught, the reserved-name ``ValueError`` reached the browser as a 500,
    while the delete routes already answer 400 for the same store refusals.
    """
    from condor.agents.strategy import AlreadyExistsError

    status = 409 if isinstance(exc, AlreadyExistsError) else 400
    return HTTPException(status_code=status, detail=str(exc))


@router.post("", response_model=AgentSummary)
async def create_agent(
    req: CreateAgentRequest, user: WebUser = Depends(get_current_user)
):
    """Create a new Agent (identity + brain; strategies are added separately)."""
    from condor.preferences import get_active_agent_key

    # The pin is the same field ``update_agent_config`` gates below, so it is
    # gated identically here: creating an Agent already pinned to a server the
    # caller cannot reach is the edit they are not allowed to make afterwards.
    # Credentials never actually leak — every resolution site re-checks reach —
    # but ``SessionBinding.server_name`` reports the stored pin verbatim, so an
    # ungated create leaves an Agent naming a foreign account in the chat header
    # and in ``AgentSummary`` (SEC-594). An empty pin needs no access at all.
    if req.server_name:
        check_server_access(user.id, req.server_name)

    # Same rule as the Telegram/MCP path: an unspecified model inherits the
    # creator's active one rather than defaulting to a guess.
    try:
        agent = _agent_store().create(
            name=req.name,
            description=req.description,
            instructions=req.instructions,
            agent_key=req.agent_key or get_active_agent_key(user.id) or "",
            tools=req.tools,
            when_to_consult=req.when_to_consult,
            server_required=req.server_required,
            server_name=req.server_name,
            created_by=user.id,
        )
    except ValueError as exc:
        raise _create_refusal(exc) from exc
    return AgentSummary(
        slug=agent.slug,
        name=agent.name,
        description=agent.description,
        when_to_consult=agent.consult_hint,
        agent_key=agent.agent_key,
    )


@router.put("/{slug}")
async def update_agent_md(
    slug: str, req: UpdateAgentMdRequest, user: WebUser = Depends(get_current_user)
):
    """Update AGENT.md content."""
    agent = _get_agent(slug)
    _require_no_foreign_live_run_for_agent(agent.slug, user)
    # The front matter carries the server pin, so this raw write is held to the
    # rule the dedicated create/config routes apply to the same field (SEC-693).
    _gate_pin_change(
        user, _frontmatter_meta(req.content).get("server_name"), agent.server_name
    )
    # Straight past ``AgentStore``, so the stock guard is stated here rather
    # than inherited: a shipped AGENT.md is forked into the local root first and
    # this writes the fork (FEAT-115). The write has to go through
    # ``write_preserving_stamp`` -- ``req.content`` came from a GET that read the
    # stock file, which carries no stamp, so a plain write erases the one the
    # fork just gained.
    write_preserving_stamp(fork_if_stock(agent.slug, "AGENT.md"), req.content)
    return {"updated": True}


@router.patch("/{slug}/config")
async def update_agent_config(
    slug: str, req: AgentConfigRequest, user: WebUser = Depends(get_current_user)
):
    """Set the Agent's server pin or model without hand-editing front matter.

    ``AgentStore.update`` re-renders the whole front matter, so this is the same
    write the MCP ``manage_agents`` tool already performs — the web layer
    simply had no door to it, which is why the UI could only offer a text editor.
    """
    from condor.llm.options import AGENT_OPTIONS
    from config_manager import get_config_manager

    agent = _get_agent(slug)
    # The same front matter ``update_agent_md`` gates (SEC-638, WR-11).
    _require_no_foreign_live_run_for_agent(agent.slug, user)

    # A pin decides which account the Agent's tools trade on, so it is gated
    # like every other server-scoped write. An empty string clears the pin and
    # needs no access at all.
    if req.server_name:
        check_server_access(user.id, req.server_name)

    # Picker sentinels ("openrouter:", "custom:") are drill-downs that open a
    # model list, not startable models: stored here they would fail at every
    # session start, in every mode the Agent runs in.
    if req.agent_key and AGENT_OPTIONS.get(req.agent_key, {}).get("picker"):
        raise HTTPException(
            status_code=400, detail=f"'{req.agent_key}' is not a model, but a picker"
        )

    if req.server_name is not None:
        agent.server_name = req.server_name
    if req.server_required is not None:
        agent.server_required = req.server_required
    if req.agent_key is not None:
        agent.agent_key = req.agent_key
    _agent_store().update(agent)
    return {
        "updated": True,
        "server_name": agent.server_name,
        "server_required": agent.server_required,
        "agent_key": agent.agent_key,
    }


@router.put("/{slug}/mutes")
async def set_agent_mute(
    slug: str, req: MuteRequest, user: WebUser = Depends(get_current_user)
):
    """Switch one playbook, routine or tool off for this Agent — or back on.

    A mute is curation, not deletion: the item stays on disk, stays listed in
    this panel and stays editable, and every other Agent reading the same shared
    file is untouched. What changes is that this Agent is no longer told it
    exists and can no longer reach it — see :mod:`condor.memory.mutes`.

    It applies from the Agent's next tick, and — since FEAT-093 — from the
    user's next message in a chat that is already open. A chat session hands its
    whole configuration to the subprocess once, at ``session/new``, so applying
    a mute to a live one means rebuilding it; the runtime does that by
    fingerprinting the resolved binding and comparing it at the start of each
    turn (:meth:`~condor.runtime.binding.SessionBinding.fingerprint`). Nothing
    is published from here: this route writes a file, and the read side notices.
    That is what makes it work across processes — ``manage_agents`` and
    ``manage_routines`` write the same configuration from the MCP subprocess,
    which no in-process signal could reach.

    The earlier boundary ("adding an invalidation for that would buy a second at
    the cost of a moving target") was the right call at the time: the
    invalidation only became cheap once a content hash made the target stop
    moving. A *running* delegation still keeps the seat it started with — it is
    one-shot by construction, and killing it mid-flight to apply a mute is
    strictly worse.

    A tool name is checked against what this Agent's seat actually mounts
    (FEAT-091). The subprocess ignores a name it does not know, so an unchecked
    write would not break anything — it would just let ``mutes.yml`` fill with
    typos nobody can see, since the panel only renders switches for tools that
    exist.
    """
    from condor.memory.mutes import set_muted
    from condor.runtime.toolsets import seat_tools

    agent = _get_agent(slug)
    _require_no_foreign_live_run_for_agent(agent.slug, user)
    if (req.kind or "").strip().lower().rstrip("s") == "tool":
        if req.name not in {row["name"] for row in seat_tools(agent.slug)}:
            raise HTTPException(
                status_code=400,
                detail=f"'{req.name}' is not a tool this Agent's seat mounts",
            )
    try:
        set_muted(agent.slug, req.kind, req.name, req.muted)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"kind": req.kind, "name": req.name, "muted": req.muted}


@router.put("/{slug}/code-trust")
async def set_agent_code_trust(
    slug: str, req: CodeTrustRequest, user: WebUser = Depends(get_current_user)
):
    """Allow one imported routine file to execute here — or withdraw it.

    An agent that arrived as a bundle has its routines gated: nothing it
    brought is imported by this process until the operator has read that file
    and allowed it (:mod:`condor.agents.code_trust`). An imported routine runs
    **inside the Condor process with no sandbox**, which is why the gesture is
    separate from unmuting: a mute says what this Agent is told about, this
    says what may run at all.

    Consent is recorded against the file's sha256, so a routine allowed and
    then edited — by hand or by a bundle update (FEAT-145) — is pending again
    and has to be read again. Withdrawing consent takes effect on the next
    discovery call.

    Refused for an agent that has no consent record: those are the operator's
    own files, written in place, and writing one here would gate every sibling
    routine as a side effect of allowing one.
    """
    from condor.agents import code_trust
    from condor.memory.paths import safe_slug
    from condor.paths import UnsafeIdError
    from routines.base import assistant_routines_dirs

    agent = _get_agent(slug)
    _require_no_foreign_live_run_for_agent(agent.slug, user)
    if (req.kind or "").strip().lower().rstrip("s") != "routine":
        raise HTTPException(
            status_code=400,
            detail=f"'{req.kind}' cannot be allowed — only a routine can",
        )
    if not code_trust.is_armed(agent.slug):
        raise HTTPException(
            status_code=400,
            detail=(
                f"'{agent.slug}' was not imported from a bundle, so its "
                "routines need no execution consent"
            ),
        )
    if not req.allowed:
        code_trust.revoke(agent.slug, req.name)
        return {"kind": "routine", "name": req.name, "allowed": False, "digest": ""}

    try:
        source = next(
            path
            for root in assistant_routines_dirs(agent.slug)
            for path in [root / f"{safe_slug(req.name)}.py"]
            if path.is_file()
        )
    except (StopIteration, UnsafeIdError):
        raise HTTPException(
            status_code=404, detail=f"'{req.name}' is not a routine of this Agent"
        ) from None
    try:
        digest = code_trust.allow(agent.slug, req.name, source.read_text())
    except OSError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"kind": "routine", "name": req.name, "allowed": True, "digest": digest}


@router.delete("/{slug}")
async def delete_agent(slug: str, user: WebUser = Depends(get_current_user)):
    """Delete an Agent. Refuses if any of its strategies has a running instance."""
    _get_agent(slug)
    store = _strategy_store()
    for s in store.list(slug):
        running = [e for e in _get_engines_for(slug, s.slug) if e.is_running]
        if running:
            raise HTTPException(
                status_code=400,
                detail="Cannot delete an Agent with running strategies. Stop them first.",
            )
    try:
        _agent_store().delete(slug)
    except ValueError as exc:
        # `condor` is reserved — deleting the default agent's AGENT.md would
        # leave every unbound session without instructions or a model. The store
        # has always refused it; unhandled here that refusal reached the browser
        # as a 500, which reads as a broken server rather than a rule.
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # The deleter's chats with it go too, through the same path as deleting a
    # chat by hand: unshared first, live sessions stopped, then removed.
    chats_deleted = 0
    try:
        from condor.web.routes.conversations import forget_for_agent

        chats_deleted = await forget_for_agent(user.id, slug)
    except Exception:  # noqa: BLE001 - the agent is gone; cleanup must not undo that
        log.warning("Could not delete conversations for agent %s", slug, exc_info=True)
    return {"deleted": True, "chats_deleted": chats_deleted}


# ── An agent as one file (FEAT-133) ──
#
# Export is a download, so it answers raw bytes with a filename rather than a
# model. Import is two calls onto one builder: ``/import/preview`` computes the
# plan and writes nothing, ``/import`` writes exactly that plan. Splitting them
# is what lets the dialog show every executable file *before* anything lands,
# which is the only gate there is — an imported routine runs in this process.


def _possible_keys_response(exc) -> JSONResponse:
    """409 for an export stopped on possible keys (SEC review C2).

    ``detail`` stays the sentence every error slot already renders;
    ``possible_keys`` beside it is what a dialog asks the person about, each by
    file, line and fingerprint — never the value.
    """
    return JSONResponse(
        status_code=409,
        content={
            "detail": str(exc),
            "possible_keys": [key._asdict() for key in exc.pending],
        },
    )


def _bundle_refusal(exc: Exception) -> HTTPException:
    """A bundle refusal as HTTP: 415 for the wrong kind of file, 400 for a bad one."""
    from condor.agents.bundle import NotJsonError

    return HTTPException(
        status_code=415 if isinstance(exc, NotJsonError) else 400, detail=str(exc)
    )


async def _uploaded_bundle(file: UploadFile):
    """The parsed bundle behind a multipart upload, or the refusal to answer with.

    The size cap is applied here rather than left to the HTTP layer so the MCP
    and chat doors, which never pass through it, are held to the same bound.
    """
    from condor.agents import bundle as agent_bundle

    data = await file.read()
    if len(data) > agent_bundle.MAX_BUNDLE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"That file is {len(data)} bytes, over the "
                f"{agent_bundle.MAX_BUNDLE_BYTES}-byte bundle limit"
            ),
        )
    try:
        return agent_bundle.parse(data)
    except ValueError as exc:
        raise _bundle_refusal(exc) from exc


async def _install_capabilities(user: WebUser) -> tuple[list[str] | None, list[str]]:
    """What this install can supply an imported agent (FEAT-143).

    ``(connectors, tools)``. The connector half is ``None`` — *not asked* —
    whenever there is no server to ask or the one there is cannot be reached:
    an unreachable server is no evidence about which connectors are configured,
    and reporting every requirement as unmet because of it would be a preview
    that cries wolf. A failure here never fails the preview; the worst case is
    a plan that reports fewer unmet requirements than it could have.
    """
    from condor.runtime.toolsets import every_tool_name

    tools = sorted(every_tool_name())
    try:
        from condor.fetchers.connectors import fetch_available_cex_connectors
        from config_manager import get_config_manager

        cm = get_config_manager()
        server_name = cm.get_chat_default_server(user.id) or cm.get_default_server()
        if not server_name or not cm.has_server_access(user.id, server_name):
            return None, tools
        client = await cm.get_client(server_name)
        return list(await fetch_available_cex_connectors(client, strict=True)), tools
    except Exception as exc:  # noqa: BLE001 - no server is "not asked", not an error
        log.info("agents: import preview could not resolve connectors: %s", exc)
        return None, tools


@router.post("/import/preview")
async def preview_agent_import(
    file: UploadFile = File(...),
    as_slug: str = Form(""),
    user: WebUser = Depends(get_current_user),
):
    """What importing this bundle would do. Writes nothing.

    Declared before ``/{slug}``-shaped routes read as a sibling, not a special
    case: ``import`` is a literal first segment and no POST route here takes a
    path parameter in that position.
    """
    from condor.agents import bundle as agent_bundle

    bundle = await _uploaded_bundle(file)
    connectors, tools = await _install_capabilities(user)
    return agent_bundle.plan(
        bundle,
        as_slug=as_slug,
        user_id=user.id,
        available_connectors=connectors,
        available_tools=tools,
    ).summary()


@router.post("/import")
async def import_agent(
    file: UploadFile = File(...),
    as_slug: str = Form(""),
    user: WebUser = Depends(get_current_user),
):
    """Register the agent in this bundle, with its code switched off.

    409 on a taken slug — through the same ``_create_refusal`` that answers
    ``POST /agents``, because this is the same rule: import creates, and never
    replaces an agent somebody has already tuned.
    """
    from condor.agents import bundle as agent_bundle

    bundle = await _uploaded_bundle(file)
    connectors, tools = await _install_capabilities(user)
    plan = agent_bundle.plan(
        bundle,
        as_slug=as_slug,
        user_id=user.id,
        available_connectors=connectors,
        available_tools=tools,
    )
    try:
        return agent_bundle.apply(plan, user_id=user.id)
    except ValueError as exc:
        raise _create_refusal(exc) from exc


@router.post("/{slug}/update/preview")
async def preview_agent_update(
    slug: str,
    file: UploadFile = File(...),
    user: WebUser = Depends(get_current_user),
):
    """What updating this agent from this bundle would do. Writes nothing.

    The other half of the 409 above: a newer bundle of an agent this install
    already has is an *update*, not a name collision, and the import plan's
    ``is_update`` is what tells the dialog which of the two it is looking at
    (FEAT-145). The plan this returns is the per-path diff — replaced, kept,
    added, deleted — plus the blockers that refuse it outright.
    """
    from condor.agents import bundle as agent_bundle

    bundle = await _uploaded_bundle(file)
    connectors, tools = await _install_capabilities(user)
    return agent_bundle.plan_update(
        bundle,
        slug,
        available_connectors=connectors,
        available_tools=tools,
    ).summary()


@router.post("/{slug}/update")
async def update_agent_from_bundle(
    slug: str,
    file: UploadFile = File(...),
    user: WebUser = Depends(get_current_user),
):
    """Replace this agent's library from the bundle. Keeps what it earned.

    Re-plans rather than trusting a plan the client carried back, which is the
    same rule ``/import`` follows and matters more here: one of the blockers is
    whether a trading loop is running *right now*, and a plan computed a minute
    ago cannot answer that.

    400 on a blocker, through the plan's own sentence — a refused update is a
    rule, not a broken server, and the message names the reason and the fix.
    """
    from condor.agents import bundle as agent_bundle

    bundle = await _uploaded_bundle(file)
    connectors, tools = await _install_capabilities(user)
    plan = agent_bundle.plan_update(
        bundle,
        slug,
        available_connectors=connectors,
        available_tools=tools,
    )
    try:
        return agent_bundle.apply_update(plan, user_id=user.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/{slug}/bundle")
async def export_agent_bundle(
    slug: str,
    notes: str = "",
    author_name: str = "",
    acknowledge: list[str] = Query(default=[]),
    user: WebUser = Depends(get_current_user),
):
    """This agent as one portable file.

    Bearer-guarded like everything else here, so the frontend fetches it with
    ``authFetch`` and makes an object URL — a bare ``<a href>`` has no way to
    carry the header, which is the same reason ``useAuthedImage`` exists.

    ``notes`` is the changelog for this version and ``author_name`` is a claim
    nothing verifies (FEAT-143); both are optional and are carried verbatim.

    400 when the review finds a value that can only be a secret (FEAT-144) —
    ``build`` refuses and the sentence names the file and the byte span, which
    is what the Export button's error slot renders. Everything else the review
    found rides out as ``X-Bundle-Findings``, a header and not a body because
    this response *is* the file: the counts are there for a programmatic fetcher
    (FEAT-146's hub pulls a bundle over this endpoint and re-runs the same
    review on it), while the dashboard's own review surface is the import
    dialog, which has somewhere to put it.
    """
    from condor.agents import bundle as agent_bundle
    from condor.agents import bundle_review

    _get_agent(slug)
    try:
        bundle = agent_bundle.build(
            slug, notes=notes, author_name=author_name, acknowledged=acknowledge
        )
    except agent_bundle.PossibleKeysError as exc:
        # 409 with the list: values that may be keys, waiting for a person to
        # confirm each by fingerprint (``?acknowledge=``) — SEC review C2.
        return _possible_keys_response(exc)
    except ValueError as exc:
        raise _bundle_refusal(exc) from exc
    tally: dict[str, int] = {}
    for finding in bundle_review.review(bundle):
        tally[finding.category] = tally.get(finding.category, 0) + 1
    return Response(
        content=agent_bundle.render(bundle),
        media_type="application/json",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{agent_bundle.filename_for(slug)}"'
            ),
            "X-Bundle-Findings": json.dumps(tally, separators=(",", ":")),
        },
    )


def _chat_member_status(member: Any) -> str | None:
    """Normalize the two shapes ``get_chat_member`` can answer with.

    A live python-telegram-bot returns a ``ChatMember`` with a ``status``
    attribute; ``_HttpBot`` hands back Telegram's raw envelope (or ``None``
    when it has no token). ``None`` means "could not verify".
    """
    if member is None:
        return None
    if isinstance(member, dict):
        if not member.get("ok"):
            return None
        return (member.get("result") or {}).get("status")
    return getattr(member, "status", None)


async def _check_chat_access(user_id: int, chat_id: int) -> None:
    """403 unless ``chat_id`` is a chat the caller actually belongs to (SEC-198).

    The routes below forward a body-supplied ``chat_id`` to outbound Telegram
    sends, so an unchecked value lets any authenticated session speak with the
    bot's identity into anyone's chat. A private chat's id *is* the Telegram
    user id, so the common case (and the MCP crossback for private sessions)
    costs nothing; any other id must be a group the caller is a member of,
    verified against Telegram itself through the same bot ladder that would
    deliver the message. Verification failure fails closed: an unverifiable
    target is a refused target. Admins are exempt, mirroring the delegation
    ownership gate (SEC-081).
    """
    if not chat_id or chat_id == user_id:
        return
    from config_manager import get_config_manager

    if get_config_manager().is_admin(user_id):
        return
    from condor.agents.delegate import resolve_bot

    status = None
    try:
        member = await resolve_bot().get_chat_member(chat_id=chat_id, user_id=user_id)
        status = _chat_member_status(member)
    except Exception:
        log.warning(
            "Could not verify membership of user %s in chat %s", user_id, chat_id
        )
    if status is None or status in ("left", "kicked", "banned"):
        raise HTTPException(
            status_code=403, detail="chat_id is not a chat you belong to"
        )


@router.post("/{slug}/ask")
async def ask_agent(
    slug: str, req: AskRequest, user: WebUser = Depends(get_current_user)
):
    """Run an Agent's brain to completion and return the answer to a waiting caller.

    The blocking half of ``delegate`` (``action="ask"``) -- inter-agent
    communication. Its detached sibling is ``/delegate``, which an attended
    caller should prefer; this exists for the unattended seats, which have no
    conversation for ``on_complete="resume"`` to wake.
    """
    from condor.agents.agent_run import run_ask

    if not req.task:
        raise HTTPException(status_code=400, detail="task is required")

    # The run binds the agent's MCP toolset to ``server_name``'s live
    # credentials, so gate it on server access exactly like the portfolio/bots
    # routes do -- otherwise any session could run against a server it was
    # never granted (IDOR). Only enforce when a server is actually requested;
    # a serverless ask needs no server scope.
    if req.server_name:
        check_server_access(user.id, req.server_name)

    # The chat is where anything this run pushes would land -- same ownership
    # rule as the push target on /notify (SEC-198).
    await _check_chat_access(user.id, req.chat_id)

    # Web callers always act as themselves: a body-supplied user_id must not let
    # a session impersonate another user's memory/skill scope.
    answer = await run_ask(
        slug=slug,
        user_id=user.id,
        chat_id=req.chat_id,
        server_name=req.server_name,
        task=req.task,
        context=req.context,
        caller=req.caller,
    )
    return {"agent": slug, "answer": answer}


# ── Delegate (fire-and-forget background tasks) ──


async def _owned_conversation_for_session(session_key: str, user: WebUser) -> str:
    """Resolve the caller's own session key to the conversation behind it.

    ``session_key`` is a plain body field, and what it resolves to is where a
    delegation's completion is resumed or noted -- the session's owner's chat,
    not the caller's. So the key must be the caller's (SEC-636): a live session
    recorded under another user is refused with 403, under the same rule
    ``sessions._require_ownership`` applies (admins pass; everyone else must be
    the session's recorded ``user_id``). The MCP crossback passes untouched --
    its JWT is minted for the very user the session is recorded under.

    A missing, malformed or dead key is not an error and resolves to "": that
    is the truth for a tick- or routine-started agent. The lookup itself is
    ``condor.runtime.client``'s, as for routine runs (ARCH-089); the import
    stays lazy like this module's other runtime touchpoints.
    """
    if not session_key:
        return ""
    from condor.runtime import client
    from condor.runtime.keys import SessionKey

    try:
        info = await client.get_info(SessionKey.parse(session_key))
    except Exception:
        log.debug("Could not resolve session key %r", session_key, exc_info=True)
        return ""
    if info is None:
        return ""
    if info.user_id is None or info.user_id != user.id:
        from config_manager import get_config_manager

        if not get_config_manager().is_admin(user.id):
            raise HTTPException(status_code=403, detail="Not your session")
    return info.conversation_id


@router.post("/{slug}/delegate")
async def delegate_agent(
    slug: str, req: DelegateRequest, user: WebUser = Depends(get_current_user)
):
    """Delegate a one-off task to a detached background Agent instance.

    Returns immediately with a ``task_id``; the agent runs unattended (ACP
    auto-approve) until done, then notifies the user. The async sibling of
    ``/ask``, and what an attended caller should prefer -- a caller that wants
    the answer itself asks for ``on_complete="resume"``.

    ``timeout_s`` is the whole run's wall-clock budget: the default 900s, or
    whatever the caller asked for within the bounds above (ARCH-310) -- an ask
    below the 900s floor is raised to it.
    """
    from condor.agents.delegate import ON_COMPLETE_CHOICES, start_delegation
    from condor.runtime import wake
    from config_manager import get_config_manager

    _get_agent(slug)
    if not req.task:
        raise HTTPException(status_code=400, detail="task is required")
    if req.on_complete not in ON_COMPLETE_CHOICES:
        raise HTTPException(
            status_code=400,
            detail=f"on_complete must be one of {list(ON_COMPLETE_CHOICES)}",
        )
    if not 1 <= req.timeout_s <= MAX_DELEGATE_TIMEOUT_S:
        raise HTTPException(
            status_code=400,
            detail=(
                f"timeout_s must be between 1 and {MAX_DELEGATE_TIMEOUT_S} "
                f"seconds (default {DEFAULT_DELEGATE_TIMEOUT_S}; anything under "
                f"{MIN_DELEGATE_TIMEOUT_S} runs for {MIN_DELEGATE_TIMEOUT_S})"
            ),
        )
    timeout_s = max(req.timeout_s, MIN_DELEGATE_TIMEOUT_S)

    # Server-scope gate: a delegate binds the agent's MCP toolset
    # to ``server_name``'s live credentials, so refuse a server the caller can't access.
    if req.server_name:
        check_server_access(user.id, req.server_name)

    # ``chat_id`` is where ``_notify_done`` will push the completion text, so a
    # foreign chat here would let the delegation's summary (driven by the
    # caller's task text) land in someone else's chat (SEC-198).
    await _check_chat_access(user.id, req.chat_id)

    conversation_id = await _owned_conversation_for_session(req.session_key, user)

    # Depth 1, structurally. A delegate worker cannot delegate at all
    # (FEAT-032), and a delegation started from *inside* a wake turn is forced
    # back to "notify" here -- otherwise a chain of resumes could keep waking
    # itself. Between the two the recursion is bounded with no counter, no TTL
    # and no rate limiter.
    on_complete = req.on_complete
    if on_complete == "resume" and wake.is_waking(conversation_id):
        log.info(
            "Forcing on_complete=notify: conversation %s is already mid-wake",
            conversation_id,
        )
        on_complete = "notify"

    # Web callers always act as themselves: honoring a body-supplied user_id
    # here would let any authenticated session run a delegation under another
    # user's memory scope and server grants.
    dt = await start_delegation(
        agent_slug=slug,
        user_id=user.id,
        chat_id=req.chat_id,
        server_name=req.server_name,
        task=req.task,
        timeout_s=timeout_s,
        conversation_id=conversation_id,
        session_key=req.session_key,
        on_complete=on_complete,
    )
    return {"task_id": dt.task_id, "status": dt.status}


@router.post("/notify")
async def notify_user(req: NotifyRequest, user: WebUser = Depends(get_current_user)):
    """Announce something to the user, in the conversation *and* on Telegram.

    The MCP ``send_notification`` tool used to POST straight to Telegram, which
    made it the one user-visible tool that never crossed back into the main
    process — so it could not know where its caller lived, and the conversation
    that announced something kept no trace of it (ARCH-088). Crossing back also
    gets it the same bot ladder every other outbound message uses.

    The transcript note is the ``system`` turn ``_record_completion_turn``
    writes for a finished delegation, with ``kind="notification"``; a missing or
    dead ``session_key`` simply means there is no conversation behind this call,
    which is the truth for a routine- or tick-started agent.
    """
    if not req.text:
        raise HTTPException(status_code=400, detail="text is required")

    # The push target must belong to the caller — mirror the JWT-not-body
    # user_id rule below for the outbound address, and refuse before any side
    # effect (SEC-198).
    await _check_chat_access(user.id, req.chat_id)

    # The caller is the JWT, never a body-supplied user_id: mirror delegate so an
    # authenticated session cannot write into another user's transcript.
    conversation_id = await _owned_conversation_for_session(req.session_key, user)
    recorded = False
    if conversation_id:
        try:
            from condor.runtime.conversations import record_system

            record_system(user.id, conversation_id, req.text, kind="notification")
            recorded = True
        except Exception:
            log.debug(
                "Could not note a notification in conversation %s",
                conversation_id,
                exc_info=True,
            )

    # The Telegram push and the dashboard bell (FEAT-048) are one decision, not
    # two: ``announce`` resolves the outbound ladder once and files the bell
    # entry exactly once — the bottom rung of that ladder records the message
    # itself, so recording again here duplicated it on every install with no
    # Telegram (ARCH-212). The bell entry is addressed to the caller themselves,
    # never to ``req.chat_id``, which may legitimately be a group they belong to
    # but which has no dashboard owner. This is what makes ``send_notification``
    # succeed on an install with no Telegram: the tool already counts
    # ``recorded`` as delivered, and ``sent`` now says the honest "no".
    sent = False
    try:
        from condor.notifications import announce

        delivery = await announce(
            user.id, req.chat_id, req.text, kind="agent", parse_mode=req.parse_mode
        )
        sent = delivery.sent
        recorded = recorded or delivery.recorded
    except Exception:
        log.debug("Could not announce a notification for %s", user.id, exc_info=True)

    return {"sent": sent, "recorded": recorded}


# ── Strategy CRUD ──


@router.get("/{slug}/strategies", response_model=list[StrategySummary])
async def list_strategies(slug: str, user: WebUser = Depends(get_current_user)):
    """List strategies owned by an Agent with status/perf."""
    _get_agent(slug)
    strategies = _strategy_store().list(slug)
    summaries = await asyncio.gather(
        *[_build_strategy_summary(s, user) for s in strategies],
        return_exceptions=True,
    )
    return [s for s in summaries if isinstance(s, StrategySummary)]


@router.post("/{slug}/strategies", response_model=StrategySummary)
async def create_strategy(
    slug: str, req: CreateStrategyRequest, user: WebUser = Depends(get_current_user)
):
    """Create a new strategy (playbook) under an Agent."""
    _get_agent(slug)
    # A new strategy has no stored pin, so any non-empty one is checked (SEC-693).
    _gate_pin_change(user, (req.config or {}).get("server_name"), "")
    try:
        strategy = _strategy_store().create(
            agent_slug=slug,
            name=req.name,
            description=req.description,
            instructions=req.instructions,
            agent_key=req.agent_key,
            default_config=req.config,
            default_trading_context=req.default_trading_context,
            created_by=user.id,
        )
    except ValueError as exc:
        # Refused before anything is written, so the existing playbook's
        # loop.md and config.yml below are never touched (CORR-635).
        raise _create_refusal(exc) from exc

    if req.config:
        from condor.agents.config import load_full_config, save_full_config

        # The full pair keeps strategy-specific keys (trading_pair, venues, ...)
        # that AgentConfig does not model, while still validating and
        # defaulting the core fields (ARCH-670).
        save_full_config(strategy.home, load_full_config(strategy.home, req.config))

    learnings_path = strategy.home / "learnings.md"
    if not learnings_path.exists():
        # The journal owns this template: append_learning keys on its section
        # headers, so seeding any other layout leaves dead sections (READ-680).
        atomic_write_text(learnings_path, LEARNINGS_TEMPLATE)

    return StrategySummary(
        slug=strategy.slug,
        name=strategy.name,
        description=strategy.description,
        status="idle",
    )


@router.post("/{slug}/strategies/default", response_model=StrategySummary)
async def create_default_strategy(slug: str, user: WebUser = Depends(get_current_user)):
    """Materialize this Agent's default playbook so it can be tuned and looped.

    Every Agent is loopable — this just brings the implicit default playbook on
    disk where the normal strategy UI (config, start, sessions) can reach it.
    Idempotent: returns the existing one when it is already there.
    """
    _get_agent(slug)
    strategy = _strategy_store().ensure_default(slug)
    if strategy is None:
        raise HTTPException(
            status_code=500, detail=f"Could not create a default loop for '{slug}'"
        )
    return await _build_strategy_summary(strategy, user)


@router.get("/{slug}/strategies/{sslug}", response_model=StrategyDetail)
async def get_strategy(
    slug: str, sslug: str, user: WebUser = Depends(get_current_user)
):
    """Get strategy detail."""
    strategy = _get_strategy(slug, sslug)
    strategy_dir = strategy.home
    run_key = _runkey(slug, sslug)

    md_path = strategy_dir / LOOP_MD
    strategy_md = md_path.read_text() if md_path.exists() else ""

    from condor.agents.config import load_full_config

    config_dict = load_full_config(strategy_dir, strategy.default_config)

    learnings_path = strategy_dir / "learnings.md"
    learnings = learnings_path.read_text() if learnings_path.exists() else ""

    try:
        sessions_perf, _totals, unavailable = await _compute_strategy_performance(
            run_key,
            strategy_dir,
            strategy.default_config,
            _strategy_principal(strategy, user),
        )
    except Exception as e:
        log.warning("compute_strategy_performance(%s) failed: %s", run_key, e)
        sessions_perf, unavailable = [], ""
    perf_by_id = {p.agent_id: p for p in sessions_perf}

    engines = _get_engines_for(slug, sslug)
    # StrategyDetail carries no tick_count; the instances do.
    status, agent_id, _ticks, instances = _strategy_live_state(
        strategy_dir, run_key, engines, perf_by_id, config_dict
    )

    return StrategyDetail(
        slug=sslug,
        agent_slug=slug,
        name=strategy.name,
        description=strategy.description,
        strategy_md=strategy_md,
        config=config_dict,
        default_trading_context=strategy.default_trading_context,
        learnings=learnings,
        status=status,
        agent_id=agent_id,
        sessions=[SessionInfo(**s) for s in list_sessions(strategy_dir)],
        experiments=[ExperimentInfo(**e) for e in list_experiments(strategy_dir)],
        instances=instances,
        unavailable=unavailable,
    )


@router.put("/{slug}/strategies/{sslug}")
async def update_strategy_md(
    slug: str,
    sslug: str,
    req: UpdateStrategyMdRequest,
    user: WebUser = Depends(get_current_user),
):
    """Update loop.md content."""
    strategy = _get_strategy(slug, sslug)
    _require_no_foreign_live_run(slug, sslug, user)
    # ``default_config`` in the front matter carries the strategy's server pin;
    # compared against the same field of the file being replaced (SEC-693).
    new_defaults = _frontmatter_meta(req.content).get("default_config")
    _gate_pin_change(
        user,
        new_defaults.get("server_name") if isinstance(new_defaults, dict) else None,
        (strategy.default_config or {}).get("server_name") or "",
    )
    # Same as ``update_agent_md``: past ``StrategyStore``, so the fork is here,
    # and the stamp has to be carried across the write for the same reason.
    target = fork_if_stock(slug, LOOPS_DIRNAME, strategy.slug, LOOP_MD)
    write_preserving_stamp(target, req.content)
    return {"updated": True}


@router.put("/{slug}/strategies/{sslug}/config")
async def update_strategy_config(
    slug: str,
    sslug: str,
    req: UpdateConfigRequest,
    user: WebUser = Depends(get_current_user),
):
    """Update a strategy's runtime config."""
    strategy = _get_strategy(slug, sslug)
    _require_no_foreign_live_run(slug, sslug, user)
    from condor.agents.config import load_full_config, save_full_config

    config_dict = load_full_config(strategy.home, strategy.default_config)
    _gate_pin_change(
        user,
        req.config.get("server_name"),
        _strategy_server(strategy.home, strategy.default_config),
    )
    config_dict.update(req.config)
    save_full_config(strategy.home, config_dict)
    # The write reached the file and no running session. An engine holds the
    # config dict it was constructed with (``TickEngine.config``) and nothing swaps
    # it mid-tick on purpose — a live trading loop must not have its limits
    # changed under it. ``{"updated": True}`` alone was true of the file and
    # silent about the process, and read identically whether a session was left
    # drifting or there was none to drift, so an operator who saw it had no way
    # to learn the running agent still had the old config (CORR-732). The count
    # is the answer to "how many restarts does applying this take".
    live = len(_get_engines_for(slug, sslug))
    return {
        "updated": True,
        "config": config_dict,
        "applies_to_running": False,
        "live_engines": live,
        "message": (
            f"Saved; restart {live} session{'s' if live != 1 else ''} to apply."
            if live
            else "Saved. No session is running, so the next one starts on it."
        ),
    }


@router.post("/{slug}/strategies/{sslug}/config/diff")
async def preview_strategy_config_diff(
    slug: str,
    sslug: str,
    req: UpdateConfigRequest,
    user: WebUser = Depends(get_current_user),
):
    """Old→new lines a proposed config write would produce, without writing it.

    Reuses FEAT-192's own diff (``describe_loop_update``) so a review surface
    outside chat — the import flow's review step (FEAT-202) — shows the
    identical confirmation text a chat-driven ``manage_loops(action="update")``
    would, rather than a second diff implementation drifting from it.

    ``describe_loop_update`` was written for ``update_strategy``, which
    assigns ``default_config`` whole, so it reports a key ``incoming`` omits
    as ``(removed)``. ``update_strategy_config`` (this route's own write,
    just above) *merges* instead (``config_dict.update(req.config)``), so the
    diff is computed against the merge's own result — a shallow top-level
    merge here too — rather than against ``req.config`` alone, or every
    untouched key would read as a change this write does not make.
    """
    strategy = _get_strategy(slug, sslug)
    from condor.agents.config import describe_loop_update, load_full_config

    current = load_full_config(strategy.home, strategy.default_config)
    merged = {**current, **req.config}
    lines = describe_loop_update({"config": current}, {"config": merged})
    return {"lines": lines}


@router.delete("/{slug}/strategies/{sslug}")
async def delete_strategy(
    slug: str, sslug: str, user: WebUser = Depends(get_current_user)
):
    """Delete a strategy. Refuses if it has a running instance."""
    _get_strategy(slug, sslug)
    running = [e for e in _get_engines_for(slug, sslug) if e.is_running]
    if running:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete a running strategy. Stop all instances first.",
        )
    try:
        removed = _strategy_store().delete(slug, sslug)
    except ValueError as exc:
        # A strategy whose ``loop.md`` is still the shipped one is refused
        # by the store (layering.stock_delete_error). Unhandled here that
        # refusal reached the browser as a 500, which the delete dialog reports
        # as "it may be running" — the one thing it certainly was not.
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(
            status_code=500,
            detail="Could not remove the strategy folder — see the server log.",
        )
    return {"deleted": True}


# ── Strategy performance ──


@router.get(
    "/{slug}/strategies/{sslug}/performance",
    response_model=StrategyPerformanceResponse,
)
async def get_strategy_performance(
    slug: str, sslug: str, user: WebUser = Depends(get_current_user)
):
    """Return per-session performance and roll-up totals for a strategy."""
    strategy = _get_strategy(slug, sslug)
    run_key = _runkey(slug, sslug)
    sessions, totals, _unavailable = await _compute_strategy_performance(
        run_key,
        strategy.home,
        strategy.default_config,
        _strategy_principal(strategy, user),
    )
    running_ids = {e.agent_id for e in _get_engines_for(slug, sslug) if e.is_running}
    for s in sessions:
        s.status = "running" if s.agent_id in running_ids else "closed"
    return StrategyPerformanceResponse(slug=sslug, sessions=sessions, totals=totals)


@router.get("/{slug}/strategies/{sslug}/sessions/{session_num}/executors")
async def get_session_executors(
    slug: str,
    sslug: str,
    session_num: int,
    user: WebUser = Depends(get_current_user),
):
    """Return executors + performance for a single session."""
    from condor.agents.performance import (
        fetch_agent_performance,
        fetch_agent_pnl_series,
    )

    strategy = _get_strategy(slug, sslug)
    agent_id = f"{_runkey(slug, sslug)}_{session_num}"
    session_dir = find_session_dir(strategy.home, session_num)
    client, _server, unavailable = await _get_client_for_strategy(
        strategy.home,
        strategy.default_config,
        _strategy_principal(strategy, user),
        session_dir,
    )
    if client is None:
        # Still no money on any branch; ``unavailable`` only says which of the
        # three no-client states this is, so it is not read as "traded nothing".
        return {
            "executors": [],
            "performance": AgentPerformanceModel(
                agent_id=agent_id, session_num=session_num
            ).model_dump(),
            "pnl_series": [],
            "deployments": [],
            "unavailable": unavailable,
        }
    # Bot-mode: the session operates named bots whose executors live in the bot
    # container, not the agent_id-keyed table. Every base it ever owned is sliced
    # to the window it held that base over — cut at its release and at the next
    # owner's takeover by the same tiling apply_bot_mode_pnl uses — so the detail
    # reports exactly the session's row in the strategy list, a finished session
    # included. Only a base whose window is still open (this session CURRENTLY
    # owns it) brings the live open book; a session that handed its bot over
    # keeps its realized slice and nothing that belongs to the next operator.
    session_nums = [
        n
        for _, n, k in enumerate_agent_ids(_runkey(slug, sslug), strategy.home)
        if k == "session"
    ]
    windows = session_windows(
        strategy.home, strategy.default_config, session_nums, session_num
    )
    bot_names = current_owner_bases(
        strategy.home, strategy.default_config, session_nums, session_num
    )
    owned = session_ownership(strategy.home, strategy.default_config, session_num)
    # Same rule as the rollup: a held client to a backend that has gone down
    # still answers, with zeros — say it was unreachable, not "traded nothing".
    failed_ids: set[str] = set()
    # ``pnl_series=True``: the curve below is cut from the histories these
    # figures are already sliced from, so the poll walks them once (WR-04).
    perf = await fetch_agent_performance(
        client, agent_id, windows=windows, pnl_series=True, failed_ids=failed_ids
    )
    # close_type_counts is base-lifetime, not window-sliced: the payload counts
    # closes per controller with no timestamp to slice on. Equal to the session's
    # own closes whenever the session deployed the bases it owns (the normal
    # case); a superset when it adopted a base another session had traded.
    # The UI labels it as the bots' breakdown for exactly that reason.
    model = AgentPerformanceModel.from_perf(
        perf, agent_id=agent_id, session_num=session_num
    )
    # The equity curve, sliced from the same ownership windows as the figures
    # above. The journal's per-tick snapshots are only what the aggregator
    # believed at the time, so a session that ran while it was blind to its bots
    # has a permanently flat record; this is derived and therefore self-correcting.
    # A session that let go of every base stops the curve where it last held one.
    # ``perf.pnl_series`` is ``None`` whenever that one walk is not exactly what
    # the standalone fetch would make (a released session, a base with no known
    # takeover); only then is the second fetch paid for.
    pnl_series = perf.pnl_series
    if pnl_series is None:
        since, until = window_span(windows)
        try:
            pnl_series = await fetch_agent_pnl_series(
                client, list(windows), since, until=until
            )
        except Exception as e:
            log.warning("pnl series for %s failed: %s", agent_id, e)
            pnl_series = []
    # What this run put into the world (FEAT-100). Every input is already on this
    # stack; the only new I/O is the actions log, and a run without one simply
    # gets no tick numbers.
    from condor.agents.actions import read_actions

    deployments = build_deployments(
        owned,
        bot_names,
        perf,
        read_actions(session_dir, limit=2000) if session_dir else [],
        agent_id,
    )
    return {
        "executors": perf.executors,
        "performance": model.model_dump(),
        "pnl_series": pnl_series,
        "deployments": [d.model_dump() for d in deployments],
        "unavailable": "unreachable" if failed_ids else "",
    }


# ── Strategy lifecycle ──


@router.post("/{slug}/start")
async def start_agent_loop(
    slug: str,
    req: StartStrategyRequest,
    user: WebUser = Depends(get_current_user),
):
    """Start this Agent's loop without naming a strategy.

    Every Agent is loopable: one that owns a single playbook runs it, and one
    that owns none runs the default playbook built from its identity (created
    here on first start). Naming a strategy explicitly is the ``/{slug}/
    strategies/{sslug}/start`` route.
    """
    agent = _get_agent(slug)
    strategy = _strategy_store().resolve_for_loop(slug)
    if strategy is None:
        raise HTTPException(
            status_code=500, detail=f"Could not resolve a loop for agent '{slug}'"
        )
    return await _start(agent, strategy, req, user.id)


@router.post("/{slug}/strategies/{sslug}/start")
async def start_strategy(
    slug: str,
    sslug: str,
    req: StartStrategyRequest,
    user: WebUser = Depends(get_current_user),
):
    """Start a strategy (creates a new session under its Agent)."""
    return await _start(_get_agent(slug), _get_strategy(slug, sslug), req, user.id)


async def _start(agent, strategy, req: StartStrategyRequest, user_id: int) -> dict:
    """Spawn a TickEngine session for ``strategy`` under ``agent``."""
    from condor.agents.config import apply_overrides, load_full_config
    from condor.agents.engine import TickEngine
    from config_manager import get_config_manager

    config_dict = load_full_config(strategy.home, strategy.default_config)
    if req.config:
        # A patch, not a replacement (SH-2). The Start dialog sends three
        # generic risk limits and inherits everything else; ``update`` replaced
        # the whole ``risk_limits`` block with those three, so a loop that
        # configured any other limit started without it and said nothing. See
        # ``apply_overrides`` for why the editor's route keeps ``update``.
        config_dict = apply_overrides(config_dict, req.config)

    # The engine notifies ``chat_id`` on every tick, so the same ownership rule
    # as /notify applies to it (SEC-198).
    await _check_chat_access(user_id, req.chat_id)

    # ``TickEngine._resolve_server`` trades on ``config["server_name"]`` and the
    # request body is a free-form dict, so without this gate any authenticated
    # user could start a live loop on another user's stored credentials — the
    # same check the config pin and delegate already apply. A name the
    # body asked for is held to it strictly; an inherited one (a strategy
    # default) only matters when it resolves to a real server, since otherwise
    # the engine falls through to the caller's own accessible servers, which is
    # scoped already. ``asked_for_it`` is also what pins the engine, so a name
    # the body chose keeps resolving to that server for the life of the loop
    # (CORR-729).
    cm = get_config_manager()
    server_name = config_dict.get("server_name")
    asked_for_it = bool(req.config and req.config.get("server_name"))
    if server_name and (asked_for_it or cm.get_server(server_name)):
        check_server_access(user_id, server_name)
        # A name the body asked for must also name something. An unknown one
        # used to be waved through on the reasoning that it borrows no
        # credentials, but ``has_server_access`` answers True for an admin on
        # any string, and the loop it starts outlives the check: the engine
        # would bind to whatever gets created under that name later (SEC-164).
        # Refused only *after* the access check, so a caller with no access
        # still gets the same "No access" a real server gives them and this
        # route never reveals which names exist.
        if not cm.get_server(server_name):
            raise HTTPException(status_code=404, detail="Server not found")

    # The model is held to the same up-front check as the server. The loop runs
    # in the background, so a key that could not run used to answer "started"
    # and then fail its first tick where nobody saw it.
    from condor.agents.engine import resolve_agent_key
    from condor.runtime.llm_client import agent_key_error

    agent_key = resolve_agent_key(config_dict, strategy, agent)
    problem = await agent_key_error(
        agent_key,
        user_id=user_id,
        base_url_override=config_dict.get("model_base_url") or None,
    )
    if problem:
        raise HTTPException(
            status_code=422, detail=f"Model '{agent_key}' cannot run: {problem}"
        )

    if req.trading_context:
        config_dict["trading_context"] = req.trading_context
    elif not config_dict.get("trading_context") and strategy.default_trading_context:
        config_dict["trading_context"] = strategy.default_trading_context

    # Web callers always act as themselves (mirror delegate): honoring a
    # body-supplied user_id would let any authenticated session start the engine
    # under another user's memory scope and accessible-servers fallback.
    new_engine = TickEngine(
        agent=agent,
        strategy=strategy,
        config=config_dict,
        chat_id=req.chat_id,
        user_id=user_id,
        # The same distinction this route's server gate draws, carried into the
        # run: a name the body asked for must keep resolving to that server for
        # the life of the loop, never to another one (CORR-729).
        server_pinned=asked_for_it,
    )
    # The trading preflight (FEAT-139) runs inside ``start`` so the boot restart
    # goes through it too; a stated requirement that does not hold answers here,
    # before a tick, with the line the operator can act on.
    from condor.preflight import PreflightFailed

    try:
        await new_engine.start()
    except PreflightFailed as failed:
        raise HTTPException(
            status_code=422,
            detail=f"Trading preflight failed: {failed.report.reason}",
        )

    # "Started" used to mean "a task was created": a run whose very first tick
    # died answered success, and the operator found out from the session page
    # much later (CORR-728). Wait for the tick, bounded — a tick can honestly
    # take minutes, so one still in flight at the bound counts as came-up and
    # only a tick that failed, or a run that ended before ticking, is a failure.
    # Imported at call time so a test can shorten the bound.
    from condor.agents.engine import FIRST_TICK_WAIT_SEC

    problem = await new_engine.wait_first_tick(FIRST_TICK_WAIT_SEC)
    if problem:
        # Nothing is left ticking behind a reported failure: a loop running on
        # after "could not start" is the same untruth in the other direction,
        # and an operator who retries would then be starting a second session.
        await new_engine.stop()
        raise HTTPException(
            status_code=502,
            detail=(
                f"Session {new_engine.session_num} was created but could not "
                f"run ({problem}); it has been stopped"
            ),
        )
    return {
        "started": True,
        "strategy": strategy.slug,
        "agent_id": new_engine.agent_id,
        "session_num": new_engine.session_num,
    }


# ── Loop lifecycle ──


def _owns_engine(engine, user: WebUser) -> bool:
    """Whether ``user`` is the one who started this loop.

    The owner is the JWT id ``_start`` forces into the ``TickEngine``, which is
    also the id ``_resolve_server`` keys credentials on — so it is the only
    thing that may decide who gets to stop, wind down, pause or resume the run.
    An engine with no owner (``user_id == 0``: a session restored from a status
    file written before the field existed, whose strategy/agent frontmatter
    named no creator either — see ``LoopSupervisor._owner_of``) belongs to
    nobody and stays out of every non-admin's reach, the same call
    ``routes/routines.py`` makes for an unowned routine instance.
    """
    owner = getattr(engine, "user_id", 0) or 0
    return bool(owner) and owner == user.id


def _require_engine_owner(engine, user: WebUser) -> None:
    """Admins reach every loop; everyone else only their own (SEC-251)."""
    if _is_admin(user):
        return
    if not _owns_engine(engine, user):
        raise HTTPException(status_code=403, detail="Not your agent")


def _authorized_engine(agent_id: str, user: WebUser):
    """The named engine, 404 if absent and 403 if it belongs to someone else."""
    from condor.agents.engine import get_engine

    engine = get_engine(agent_id)
    if not engine:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")
    _require_engine_owner(engine, user)
    return engine


def _authorized_engines_for(slug: str, sslug: str, user: WebUser) -> list:
    """Every engine of this strategy the caller may act on (SEC-251).

    ``get_engine``/``for_strategy`` are process-global registries, so the
    no-``agent_id`` branch would otherwise broadcast over loops started by
    other users. Filtered rather than checked one by one: someone else's engine
    is simply not part of the set, and the caller gets the same "no running
    strategy" a genuinely idle strategy gives them instead of a 403 admitting
    the run exists.
    """
    return [
        e
        for e in _get_engines_for(slug, sslug)
        if _is_admin(user) or _owns_engine(e, user)
    ]


def _require_no_foreign_live_run(slug: str, sslug: str, user: WebUser) -> None:
    """Refuse a write into a strategy someone else's loop is running (SEC-638).

    Definitions are shared (SEC-617), but a live loop re-reads its learnings,
    scratch state, skills and mutes every tick and trades on its owner's
    credentials, so an edit there is an instruction to *that owner's* run — the
    outcome SEC-251 gates the lifecycle verbs against. Every registered engine
    counts, paused included: a paused loop resumes with the same inputs. The
    403 admits nothing new, since the strategy page already shows the run. No
    supervisor (tests, a bare import) means no loop, so the write goes through.
    """
    try:
        engines = _get_engines_for(slug, sslug)
    except Exception:  # noqa: BLE001 - no supervisor is no live run
        return
    if any(not _owns_engine(e, user) for e in engines) and not _is_admin(user):
        raise HTTPException(
            status_code=403,
            detail="Another user's loop is running this strategy — stop it first",
        )


def _require_no_foreign_live_run_for_agent(slug: str, user: WebUser) -> None:
    """The same refusal for an agent-level input every strategy's loop reads."""
    for strategy in _strategy_store().list(slug):
        _require_no_foreign_live_run(slug, strategy.slug, user)


def _target_engines(
    slug: str,
    sslug: str,
    agent_id: str | None,
    user: WebUser,
    *,
    running_only: bool = False,
) -> list:
    """The engines a lifecycle verb acts on, or the one not-found 404.

    Named ``agent_id``: that engine alone (403 if it is someone else's, see
    ``_authorized_engine``). No ``agent_id``: every engine of this strategy the
    caller may act on, since the dashboard never names an instance and a
    strategy can run several at once. ``running_only`` drops engines whose tick
    task has finished; a paused engine still counts as running.
    """
    if agent_id:
        engines = [_authorized_engine(agent_id, user)]
    else:
        engines = _authorized_engines_for(slug, sslug, user)
    if running_only:
        engines = [e for e in engines if e.is_running]
    if not engines:
        raise HTTPException(status_code=404, detail="No running strategy found")
    return engines


async def _wind_down_all(engines: list, verb: str, action) -> None:
    """Run ``action(engine)`` on every engine at once, then 500 if any raised.

    Instances are independent, so one engine's wind-down (a tick cancel, an ACP
    reap, a whole emergency winddown) must neither wait behind another's nor be
    skipped because an earlier one raised. Every failure is logged with its
    agent_id before the route reports it.
    """
    results = await asyncio.gather(
        *(action(engine) for engine in engines), return_exceptions=True
    )
    failed = 0
    for engine, result in zip(engines, results):
        if isinstance(result, BaseException):
            failed += 1
            log.error(
                "Failed to %s agent %s",
                verb,
                getattr(engine, "agent_id", "?"),
                exc_info=result,
            )
    if failed:
        raise HTTPException(
            status_code=500,
            detail=f"{failed} of {len(engines)} instances failed to {verb}",
        )


@router.post("/{slug}/strategies/{sslug}/stop")
async def stop_strategy(
    slug: str,
    sslug: str,
    agent_id: str | None = None,
    user: WebUser = Depends(get_current_user),
):
    """Stop a running strategy. If agent_id given, stop that instance; else all."""
    engines = _target_engines(slug, sslug, agent_id, user)
    await _wind_down_all(engines, "stop", lambda e: e.stop())
    return {"stopped": True}


@router.post("/{slug}/strategies/{sslug}/shutdown")
async def shutdown_strategy(
    slug: str,
    sslug: str,
    agent_id: str | None = None,
    user: WebUser = Depends(get_current_user),
):
    """Emergency shutdown: wind down positions/executors per shutdown.md, then stop.

    Escalation above the plain (position-preserving) ``/stop``. If ``agent_id`` is
    given, only that instance is wound down; otherwise every running instance of
    this strategy is.
    """
    engines = _target_engines(slug, sslug, agent_id, user)
    await _wind_down_all(
        engines,
        "shut down",
        # Engine-held and shielded: this request being cancelled (uvicorn's
        # graceful-shutdown timeout on a restart) must not cancel the winddown.
        lambda e: e.shutdown(reason="manual emergency stop"),
    )
    return {"shutdown": True}


@router.post("/{slug}/strategies/{sslug}/pause")
async def pause_strategy(
    slug: str,
    sslug: str,
    agent_id: str | None = None,
    user: WebUser = Depends(get_current_user),
):
    """Pause a running strategy. If agent_id given, pause that instance; else all."""
    for engine in _target_engines(slug, sslug, agent_id, user, running_only=True):
        engine.pause()
    return {"paused": True}


@router.post("/{slug}/strategies/{sslug}/resume")
async def resume_strategy(
    slug: str,
    sslug: str,
    agent_id: str | None = None,
    user: WebUser = Depends(get_current_user),
):
    """Resume a paused strategy. If agent_id given, resume that instance; else all."""
    for engine in _target_engines(slug, sslug, agent_id, user):
        engine.resume()
    return {"resumed": True}


#: The reason a dashboard "Tick now" shows the model.
TICK_NOW_REASON = "manual: Tick now from the dashboard"


@router.post("/{slug}/strategies/{sslug}/tick-now")
async def tick_now(
    slug: str,
    sslug: str,
    agent_id: str | None = None,
    user: WebUser = Depends(get_current_user),
):
    """Ask a running strategy to tick before its schedule

    The same ownership rule as pause/resume, and the same limits as any other
    early tick (minimum gap, hourly cap), so the button cannot bypass them.
    Returns each instance's answer: ``accepted``, or why it was ignored.
    """
    engines = _target_engines(slug, sslug, agent_id, user, running_only=True)
    return {
        "results": {
            engine.agent_id: engine.request_early_tick(TICK_NOW_REASON)
            for engine in engines
        }
    }


@router.post("/{slug}/strategies/{sslug}/restart-on-boot")
async def set_restart_on_boot(
    slug: str,
    sslug: str,
    req: RestartOnBootRequest,
    user: WebUser = Depends(get_current_user),
):
    """Opt this strategy's loop in or out of resuming after a Condor restart.

    ``LoopSupervisor.reconcile_boot`` has always been able to restart an
    interrupted run, but only for a session whose status file carries
    ``restart_on_boot`` — and nothing ever set it, so every loop died at a
    restart no matter what its owner wanted. This is the switch.

    It writes in **two places on purpose**, because a strategy has two futures:

    * the stored config, so the *next* session starts opted in; and
    * every live engine's config, re-recording its status file immediately, so
      the session already running is covered without being stopped first. That
      second half is the one that matters in practice — you decide you want a
      loop to survive restarts precisely while watching it run, and telling
      someone to stop and restart a live trading loop to set that is telling
      them to take the risk the switch exists to avoid.

    Persisting to config.yml rather than the strategy's front matter keeps it
    beside every other run field ``load_full_config`` overlays, which is what
    ``_restart`` re-reads when the boot pass fires.
    """
    from condor.agents.config import load_full_config, save_full_config
    from condor.runtime.loops import get_supervisor

    strategy = _get_strategy(slug, sslug)
    _require_no_foreign_live_run(slug, sslug, user)

    config = load_full_config(strategy.home, strategy.default_config)
    config["restart_on_boot"] = req.enabled
    save_full_config(strategy.home, config)

    # The engines the caller may act on — someone else's loop is simply not in
    # the set, the same rule stop/pause/resume follow (SEC-251).
    supervisor = get_supervisor()
    live = 0
    for engine in _authorized_engines_for(slug, sslug, user):
        engine.config["restart_on_boot"] = req.enabled
        # Re-record rather than wait for the next tick: a loop on an hourly
        # cadence would otherwise carry the old answer on disk for an hour,
        # which is exactly the window a restart happens in. Its *current* state
        # goes back down verbatim — ``LoopState``'s values are these strings —
        # so recording the flag never also changes what the run claims to be.
        supervisor.record(engine, engine.status)
        live += 1

    return {"restart_on_boot": req.enabled, "applied_to_running": live}


def _live_ledgers(agent_slug: str, strategy_slug: str, session_dir=None) -> list:
    """The ledgers a *running* loop for this strategy holds in memory.

    An ownership repair written only to disk does not survive the next thing the
    loop records: a tick engine keeps its ledger in memory and
    :meth:`BotLedger._save` rewrites the whole file, so the entry a route just
    deleted comes straight back — and the entry it just added disappears.
    ``session_dir`` narrows to the one run the write targeted; without it, every
    run of the strategy is patched, which is what an unassign wants.
    """
    out = []
    try:
        engines = _get_engines_for(agent_slug, strategy_slug)
    except Exception:  # noqa: BLE001 - no supervisor is not a failed repair
        return out
    for engine in engines:
        ledger = getattr(engine, "ledger", None)
        if ledger is None:
            continue
        if (
            session_dir is not None
            and getattr(engine, "session_dir", None) != session_dir
        ):
            continue
        out.append(ledger)
    return out


def _reset_ownership_caches(who: str) -> None:
    """Drop the memoised fleet map, so a repair is visible now and not in a minute.

    Best-effort on purpose: a stale cache is a display that lags by up to
    ``REGISTRY_TTL``, and that must never turn a completed write into a failed
    request.
    """
    try:
        from condor.agents.fleet_map import reset_fleet_map_cache

        reset_fleet_map_cache()
    except Exception:  # noqa: BLE001
        log.debug("%s: could not reset the fleet map cache", who, exc_info=True)


def _require_strategy_server_reach(strategy, user: WebUser, session_dir=None) -> None:
    """Refuse an ownership repair on a fleet the caller cannot reach (WR-01).

    A claim moves a bot's PnL onto this strategy's book and an unclaim takes it
    off, so both are statements about the server the strategy trades on. A
    strategy that names no server has nothing to reach and passes.
    """
    server = _strategy_server(strategy.home, strategy.default_config, session_dir)
    if server and not _may_use_strategy_server(
        server, _strategy_principal(strategy, user)
    ):
        raise HTTPException(status_code=403, detail="No access")


@router.post("/{slug}/strategies/{sslug}/claim-bot")
async def claim_bot(
    slug: str,
    sslug: str,
    req: ClaimBotRequest,
    user: WebUser = Depends(get_current_user),
):
    """Attribute an already-running bot to one of this strategy's sessions.

    The repair for a run whose ownership claim never landed. A session records
    what it deployed in ``owned_bots.json``, and everything downstream —
    ``condor.agents.attribution``, the strategy's performance panel, the fleet
    browser's tree — keys on that file. When the claim is lost, the fleet trades
    on unattributed and every money surface for the agent reads ``$0.00`` while
    ``/bots`` shows the controllers live with real volume.

    The claim used to be lost routinely: over the ACP bridge a tool call's
    arguments arrive as ``rawInput``, and until that was translated at the
    boundary nothing could see *which* bot a ``manage_bots`` call had deployed.
    That is fixed for new runs, and this is the door for the ones that already
    happened — plus for the honest general case of a bot deployed by hand, or by
    a previous install, that someone now wants a strategy to answer for.

    Deliberately **manual**. A name-based sweep is the tempting automation and
    the wrong one: a bot outside the strategy's namespace looks exactly like
    somebody else's bot, and claiming another run's trading is a mis-attribution
    that quietly moves money between two agents' books. A person naming the bot
    is the only evidence there is.

    ``since`` is the load-bearing parameter. The ledger slices PnL over the
    window it owns a bot for, so claiming at "now" credits the strategy with
    nothing it has already made; passing the bot's deploy time is what makes the
    back-fill actually report the run's history.
    """
    from condor.agents.config import load_full_config
    from condor.agents.journal import iter_session_dirs
    from condor.agents.ownership import (
        LEDGER_FILENAME,
        BotLedger,
        bot_namespace,
        declared_names,
        reown,
        strip_deploy_suffix,
    )

    strategy = _get_strategy(slug, sslug)
    _require_no_foreign_live_run(slug, sslug, user)

    base = strip_deploy_suffix((req.bot_name or "").strip())
    if not base:
        raise HTTPException(status_code=400, detail="No bot name given")

    sessions_root = strategy.home / "sessions"
    if req.session_num:
        session_dir = sessions_root / f"session_{req.session_num}"
    else:
        # The highest-numbered session, as the strategy card reports it — not
        # the dir with the newest mtime, which any ledger write (an unclaim
        # rewrites every session's owned_bots.json) moves onto an old session.
        sessions = iter_session_dirs(strategy.home)
        session_dir = sessions[-1][1] if sessions else None
    if session_dir is None or not session_dir.is_dir():
        raise HTTPException(
            status_code=404,
            detail="This strategy has no session to attribute the bot to. "
            "Start it once, then claim.",
        )

    _require_strategy_server_reach(strategy, user, session_dir)

    # A claim is the same authority that disowns, so it outranks a standing
    # disown rather than being silently skipped by the next adoption pass.
    reown(strategy.home, base)

    namespace = bot_namespace(slug, sslug)
    config = load_full_config(strategy.home, strategy.default_config)
    # The claim is the evidence, and the namespace rule is exactly what a
    # hand-deployed bot fails — but that intent travels in ``declared`` (and in
    # the recorded entry itself), which is what makes a later reopen of this
    # ledger still read the bot as owned. The session's own ``enforced`` is not
    # this route's to restate: ``None`` recovers what the session wrote, so a
    # claim cannot rewrite a controller-mode session as unenforced (WR-01). A
    # session with no ledger yet has nothing to recover and stays unenforced.
    ledger = BotLedger(
        namespace,
        session_dir,
        declared=[*declared_names(config, namespace), base],
        enforced=None if (session_dir / LEDGER_FILENAME).exists() else False,
    )
    ledger.adopt(base, req.since or None)
    for live in _live_ledgers(slug, sslug, session_dir):
        live.adopt(base, req.since or None)

    _reset_ownership_caches("claim_bot")

    return {
        "claimed": base,
        "session": session_dir.name,
        "owned": [bot.base for bot in ledger.owned()],
    }


@router.post("/{slug}/strategies/{sslug}/unclaim-bot")
async def unclaim_bot(
    slug: str,
    sslug: str,
    req: UnclaimBotRequest,
    user: WebUser = Depends(get_current_user),
):
    """Take a bot back off this strategy — the undo of :func:`claim_bot`.

    Claiming was one-way, and that made a misclick permanent in the one place it
    is least affordable: the claimed window is sliced into the strategy's PnL,
    so a bot attached to the wrong strategy moves real money onto the wrong
    book, and the only repair was hand-editing JSON under ``.condor/``.

    Worse, the obvious repair was wrong. Deleting the entry from the newest
    session looks like it worked and undoes itself on the next restart:
    ``_adopt_running_bots`` re-derives ownership from the namespace, from every
    *prior* session's ledger, and from this session's recorded deploys. So this
    goes through :func:`~condor.agents.ownership.disown`, which clears every
    session and writes the standing "not ours" that adoption consults first.

    Three surfaces have to agree or the unassign only looks done: the ledgers on
    disk, the ledger a **running loop** holds in memory (it rewrites the whole
    file on its next save, restoring exactly what was deleted), and the memoised
    fleet map the browser reads.
    """
    from condor.agents.ownership import disown, strip_deploy_suffix

    strategy = _get_strategy(slug, sslug)
    _require_no_foreign_live_run(slug, sslug, user)

    base = strip_deploy_suffix((req.bot_name or "").strip())
    if not base:
        raise HTTPException(status_code=400, detail="No bot name given")

    _require_strategy_server_reach(strategy, user)

    result = disown(strategy.home, base)
    live = sum(1 for ledger in _live_ledgers(slug, sslug) if ledger.forget(base))

    _reset_ownership_caches("unclaim_bot")

    return {
        "unclaimed": base,
        "sessions": result["sessions"],
        "live_runs": live,
    }


# ── Learnings ──


@router.get("/{slug}/strategies/{sslug}/learnings")
async def get_learnings(
    slug: str, sslug: str, user: WebUser = Depends(get_current_user)
):
    """Read a strategy's learnings.md."""
    strategy = _get_strategy(slug, sslug)
    learnings_path = strategy.home / "learnings.md"
    content = learnings_path.read_text() if learnings_path.exists() else ""
    return {"content": content}


@router.put("/{slug}/strategies/{sslug}/learnings")
async def update_learnings(
    slug: str,
    sslug: str,
    req: UpdateLearningsRequest,
    user: WebUser = Depends(get_current_user),
):
    """Update a strategy's learnings.md."""
    strategy = _get_strategy(slug, sslug)
    _require_no_foreign_live_run(slug, sslug, user)
    # The third raw write, and the one with no fork question to ask: learnings
    # are this install's output, so ``home`` is local by construction and there
    # is no shipped counterpart to shadow.
    atomic_write_text(strategy.home / "learnings.md", req.content)
    return {"updated": True}


# ── Runtime state ──
#
# The scratch KV a loop uses for cursors and cooldowns. Distinct from memory
# (durable, curated, the agent's reasoning) and from the journal (append-only
# narrative). See condor/runtime/state.py.


@router.get("/{slug}/strategies/{sslug}/state")
async def get_strategy_state(
    slug: str, sslug: str, user: WebUser = Depends(get_current_user)
):
    """Every live key in this strategy's namespace."""
    from condor.runtime.state import list_state, namespace_for_strategy

    _get_strategy(slug, sslug)  # 404s if it does not exist
    return {"state": list_state(namespace_for_strategy(slug, sslug))}


@router.post("/{slug}/strategies/{sslug}/state")
async def set_strategy_state(
    slug: str,
    sslug: str,
    req: SetStateRequest,
    user: WebUser = Depends(get_current_user),
):
    """Set or clear one key. The namespace is derived, never caller-supplied."""
    from condor.runtime.state import clear_state, namespace_for_strategy, set_state

    _get_strategy(slug, sslug)
    _require_no_foreign_live_run(slug, sslug, user)
    namespace = namespace_for_strategy(slug, sslug)

    if req.clear:
        return {"cleared": clear_state(namespace, req.key)}
    try:
        set_state(namespace, req.key, req.value, expires_in=req.expires_in)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}


# ── Runs ──

#: One page of the rail, and the ceiling a caller can ask for. The window is
#: the rail's own state (a "show more" raises it), so the cap is what stops a
#: hand-typed ``?limit=`` from turning a 5s poll into an archive dump.
DEFAULT_RUN_LIMIT = 100
MAX_RUN_LIMIT = 500


@router.get("/{slug}/runs", response_model=RunsResponse)
async def list_agent_runs(
    slug: str,
    limit: int = DEFAULT_RUN_LIMIT,
    user: WebUser = Depends(get_current_user),
):
    """Every stretch of work this agent has done (FEAT-099, FEAT-111).

    Four kinds, one time-ordered list: a loop's ``sessions/session_N/``, an
    experiment's ``dry_runs/experiment_M.md``, a delegation's status record and
    a conversation's ``meta.json``. Two of them live under a strategy and two
    belong to no strategy at all — which is why an agent that only ever gets
    chatted with, Condor included, used to have an empty Runs rail.

    Deliberately **disk only** — no ``get_client``, no
    ``_compute_strategy_performance``, no Hummingbot request of any kind — which
    is exactly what licenses a 5s poll, the same bargain ``fleet-map`` makes.
    Money is the opposite shape: it fans a backend fetch out per session id, and
    putting it here would either make the rail slow or make it lie. A run's PnL
    is read in the run overview, from the strategy's ``/performance`` query.

    ``limit`` is the rail's window over delegations and conversations, not a
    filter: a chatty install has hundreds of conversations and the rail asks
    for a bigger page when the reader wants one. Loop runs are always carried,
    however many newer chats there are, so the response can hold more than
    ``limit`` rows. The two per-user kinds are scoped to the caller, because a conversation
    is private — so two people legitimately see different rails for one agent,
    and the rail says so rather than letting it read as data loss.
    """
    from condor.agents.all_runs import list_all_runs

    _get_agent(slug)
    # In a worker thread, not on the loop (PERF-650): three disk walks (every
    # session of every strategy, the delegation records, the conversation
    # metas) on a 5s poll, and this loop is also uvicorn's, the Telegram
    # poller's and the chat WebSocket's. Same shape as list_delegation_history
    # (PERF-293). The agent lookup above stays inline so an unknown slug 404s
    # before any listing runs.
    rows = await asyncio.to_thread(
        list_all_runs, slug, user.id, limit=max(1, min(limit, MAX_RUN_LIMIT))
    )
    return RunsResponse(runs=[RunRow(**row) for row in rows])


# ── Sessions ──


@router.get("/{slug}/strategies/{sslug}/sessions")
async def list_strategy_sessions(
    slug: str, sslug: str, user: WebUser = Depends(get_current_user)
):
    """List sessions for a strategy."""
    strategy = _get_strategy(slug, sslug)
    sessions = list_sessions(strategy.home)
    return {"sessions": [SessionInfo(**s).model_dump() for s in sessions]}


@router.get("/{slug}/strategies/{sslug}/sessions/{session_num}/journal")
async def get_journal(
    slug: str,
    sslug: str,
    session_num: int,
    user: WebUser = Depends(get_current_user),
):
    """Read journal.md for a session."""
    strategy = _get_strategy(slug, sslug)
    session_dir = find_session_dir(strategy.home, session_num)
    if not session_dir:
        raise HTTPException(status_code=404, detail=f"Session {session_num} not found")
    journal_path = session_dir / "journal.md"
    content = journal_path.read_text() if journal_path.exists() else ""
    return {"content": content}


@router.get("/{slug}/strategies/{sslug}/sessions/{session_num}/canvas")
async def get_session_canvas(
    slug: str,
    sslug: str,
    session_num: int,
    user: WebUser = Depends(get_current_user),
):
    """The agent's own thesis for this session, plus how it changed.

    The canvas is the only artifact in a session that says *why* — the numbers
    say what happened, the snapshots say what was called, and neither says what
    the agent believed. It was written on every tick and read by nothing outside
    the live report.

    ``sections`` is the current text keyed by section; ``revisions`` is every
    edit newest first, so a thesis can be read against the tick that changed it.
    """
    from condor.agents import canvas as canvas_mod

    strategy = _get_strategy(slug, sslug)
    session_dir = find_session_dir(strategy.home, session_num)
    if not session_dir:
        raise HTTPException(status_code=404, detail=f"Session {session_num} not found")
    return {
        "sections": canvas_mod.read_sections(session_dir),
        "section_titles": canvas_mod.SECTION_TITLES,
        "section_order": list(canvas_mod.CANVAS_SECTIONS),
        "last_revised_tick": canvas_mod.last_revised_tick(session_dir),
        "revisions": canvas_mod.recent_revisions(session_dir, limit=50),
    }


@router.get("/{slug}/strategies/{sslug}/sessions/{session_num}/report")
async def get_session_report(
    slug: str,
    sslug: str,
    session_num: int,
    user: WebUser = Depends(get_current_user),
):
    """The live report ``SessionReport`` keeps for this session, if there is one.

    Matched on the ``{run_key}/session_{N}`` source name the report is saved
    under, which is the only handle tying a report to the session that produced
    it. Returns ``{"report": null}`` rather than 404 for a session whose loop
    predates the live report or never ticked — a missing report is a normal
    state, not an error the caller should have to distinguish.
    """
    _get_strategy(slug, sslug)
    from condor.reports import list_reports

    reports, _total = list_reports(
        source_type="routine",
        source_name=f"{_runkey(slug, sslug)}/session_{session_num}",
        limit=1,
        owner_id=report_owner_filter(user),
    )
    return {"report": ReportSummary(**reports[0]).model_dump() if reports else None}


@router.get("/{slug}/strategies/{sslug}/sessions/{session_num}/closeout")
async def get_session_closeout(
    slug: str,
    sslug: str,
    session_num: int,
    user: WebUser = Depends(get_current_user),
):
    """What this session's stop closed and what it left (FEAT-134).

    One read of ``sessions/session_{N}/closeout.json`` — **no Hummingbot API
    call** — because the venue was read once, when the stop happened, and that
    reading is the artifact. Re-deriving it now would answer a different
    question (what is open *today*), which is the question
    ``POST .../close-out`` is for.

    ``{"closeout": null}`` rather than 404 for a session that is still running
    or that stopped before this report existed: having no close-out is a normal
    state, not an error the caller should have to tell apart from a missing
    session.
    """
    from condor.agents.closeout import read_closeout

    strategy = _get_strategy(slug, sslug)
    session_dir = find_session_dir(strategy.home, session_num)
    if not session_dir:
        raise HTTPException(status_code=404, detail=f"Session {session_num} not found")
    return {"closeout": read_closeout(session_dir)}


@router.post("/{slug}/strategies/{sslug}/close-out")
async def close_out_strategy(
    slug: str,
    sslug: str,
    user: WebUser = Depends(get_current_user),
):
    """Close everything this strategy's lineage still holds, and report it.

    The post-mortem door #273 needed: it takes the strategy rather than a live
    engine, so it works on an agent that is **already stopped** — which is when
    the operator actually goes looking, and which is why it cannot be a variant
    of ``/stop`` or ``/shutdown`` (both 404 without a running engine).

    Scoped to the lineage, so a previous session's executor is closed too
    instead of being refused by the per-session stop gate (CORR-726). It stops
    the live executors per ``shutdown.md``, sweeps the resting orders, then reads
    the venue — so the report describes the state it left, not the one it found.

    Refused while someone else's loop is running this strategy (SEC-638): the
    close-out would be flattening *that* owner's live run. Its own owner's live
    run is allowed, since the lineage is theirs either way and ``_finish`` will
    emit its own report on top.
    """
    from condor.agents.closeout import close_out_agent
    from condor.agents.journal import iter_session_dirs
    from condor.agents.shutdown import load_shutdown_policy

    strategy = _get_strategy(slug, sslug)
    _require_no_foreign_live_run(slug, sslug, user)

    resolved = await _get_client_for_strategy(
        strategy.home, strategy.default_config, _strategy_principal(strategy, user)
    )
    if resolved.client is None:
        raise HTTPException(
            status_code=503,
            detail=f"No Hummingbot API client for this strategy ({resolved.unavailable})",
        )

    policy, _body = load_shutdown_policy(strategy)
    # The newest session, so the record lands beside the journal it belongs
    # with. A strategy that has never run has nowhere to file it, and the
    # report is still returned to the caller.
    sessions = iter_session_dirs(strategy.home)
    report = await close_out_agent(
        resolved.client,
        slug,
        strategy.slug,
        policy=policy,
        session_dir=sessions[-1][1] if sessions else None,
    )
    return {"closeout": report.to_dict()}


@router.get("/{slug}/strategies/{sslug}/sessions/{session_num}/actions")
async def list_session_actions(
    slug: str,
    sslug: str,
    session_num: int,
    limit: int = 100,
    user: WebUser = Depends(get_current_user),
):
    """What this session actually **did**, oldest-last (FEAT-097).

    One tail read of ``sessions/session_{N}/actions.jsonl`` — **no Hummingbot
    API call** — so the reviewer's Actions block costs nothing to open. A
    session that never acted, or one that ran before the log existed, answers
    ``{"actions": []}`` rather than 404: having done nothing is a normal state,
    not an error the caller should have to distinguish from a missing session.

    A literal *last* segment, so the ``GET /{slug}`` catch-all does not shadow
    it — only first segments are at risk there.
    """
    strategy = _get_strategy(slug, sslug)
    session_dir = find_session_dir(strategy.home, session_num)
    if not session_dir:
        raise HTTPException(status_code=404, detail=f"Session {session_num} not found")

    from condor.agents.actions import read_actions

    limit = max(1, min(limit, 1000))
    rows = read_actions(session_dir, limit=limit)
    return {"actions": [ActionModel(**asdict(row)).model_dump() for row in rows]}


@router.get("/{slug}/strategies/{sslug}/sessions/{session_num}/snapshots")
async def list_snapshots(
    slug: str,
    sslug: str,
    session_num: int,
    user: WebUser = Depends(get_current_user),
):
    """List snapshots for a session."""
    strategy = _get_strategy(slug, sslug)
    session_dir = find_session_dir(strategy.home, session_num)
    if not session_dir:
        raise HTTPException(status_code=404, detail=f"Session {session_num} not found")

    snapshots = list_session_snapshots(session_dir)
    return {"snapshots": [SnapshotSummary(**s).model_dump() for s in snapshots]}


@router.get("/{slug}/strategies/{sslug}/sessions/{session_num}/snapshots/{tick}")
async def get_snapshot(
    slug: str,
    sslug: str,
    session_num: int,
    tick: int,
    user: WebUser = Depends(get_current_user),
):
    """Read a specific snapshot."""
    strategy = _get_strategy(slug, sslug)
    session_dir = find_session_dir(strategy.home, session_num)
    if not session_dir:
        raise HTTPException(status_code=404, detail=f"Session {session_num} not found")

    for snap_dir_name, prefix in [("snapshots", "snapshot"), ("runs", "run")]:
        path = session_dir / snap_dir_name / f"{prefix}_{tick}.md"
        if path.exists():
            return {"content": path.read_text(), "tick": tick}
    raise HTTPException(status_code=404, detail=f"Snapshot {tick} not found")


# ── Experiments ──


@router.get("/{slug}/strategies/{sslug}/experiments")
async def list_strategy_experiments(
    slug: str, sslug: str, user: WebUser = Depends(get_current_user)
):
    """List experiments for a strategy."""
    strategy = _get_strategy(slug, sslug)
    experiments = list_experiments(strategy.home)
    return {"experiments": [ExperimentInfo(**e).model_dump() for e in experiments]}


@router.get("/{slug}/strategies/{sslug}/experiments/{exp_num}")
async def get_experiment(
    slug: str, sslug: str, exp_num: int, user: WebUser = Depends(get_current_user)
):
    """Read an experiment snapshot."""
    strategy = _get_strategy(slug, sslug)
    path = find_experiment_file(strategy.home, exp_num)
    if not path:
        raise HTTPException(status_code=404, detail=f"Experiment {exp_num} not found")
    return {"content": path.read_text(), "number": exp_num}


# ── Routines / reports ──


@router.get("/{slug}/strategies/{sslug}/routines")
async def get_strategy_routines(
    slug: str, sslug: str, user: WebUser = Depends(get_current_user)
):
    """List routines available to this strategy.

    Routines live at the **agent** level (``agents/{slug}/routines``) and
    are shared across all of the agent's strategies, so this lists the owning
    agent's routines (keyed ``{agent_slug}/{name}`` in the store).
    """
    _get_strategy(slug, sslug)  # validate exists
    from condor.routine_store import get_routine_store

    store = get_routine_store()
    all_routines = store.list_routines(owner_id=report_owner_filter(user))
    prefix = f"{slug}/"
    return [r for r in all_routines if r.get("name", "").startswith(prefix)]


@router.get("/{slug}/strategies/{sslug}/reports")
async def get_strategy_reports(
    slug: str,
    sslug: str,
    limit: int = 50,
    user: WebUser = Depends(get_current_user),
):
    """Get reports generated by this strategy's routines."""
    _get_strategy(slug, sslug)  # validate exists
    from condor.reports import list_reports

    reports, total = list_reports(
        source_type="routine",
        source_prefix=f"{_runkey(slug, sslug)}/",
        limit=limit,
        owner_id=report_owner_filter(user),
    )
    return {
        "reports": [ReportSummary(**r).model_dump() for r in reports],
        "total": total,
    }


# ── Agent-owned controller source (FEAT-126) ──
#
# The folder is ``agents/{slug}/controllers/<name>/`` (+ the ``_shared`` library
# every agent reads under its own); :mod:`condor.agent_controllers` resolves it
# and :mod:`condor.agent_controllers_sync` does the server I/O. These routes are
# the one door the MCP subprocess (``manage_agent_controllers``) and the
# dashboard use. Refusals (drift, missing, validation) come back as 200 with
# ``refused: true`` so the caller can read the diff; only a caller error is 4xx.


class ControllerSyncRequest(BaseModel):
    server_name: str
    overwrite: bool = False


class ControllerConfigUploadRequest(BaseModel):
    server_name: str
    config_name: str | None = None
    overwrite: bool = False


class ControllerPullRequest(BaseModel):
    server_name: str
    controller_type: Literal["directional_trading", "market_making", "generic"]
    controller_name: str
    configs: list[str] = Field(default_factory=list)
    overwrite: bool = False


def _agent_controller(slug: str, name: str):
    """The controller ``name`` as agent ``slug`` sees it, or 404."""
    from condor.agent_controllers import get_controller

    _get_agent(slug)
    src = get_controller(slug, name)
    if src is None:
        raise HTTPException(
            status_code=404,
            detail=f"Controller '{name}' not found for agent '{slug}'",
        )
    return src


async def _controller_client(user: WebUser, server_name: str):
    """The API client for ``server_name`` after the TRADER floor, or 502."""
    from config_manager import get_config_manager

    check_server_access(user.id, server_name)
    try:
        return await get_config_manager().get_client(server_name)
    except Exception as exc:
        # The exception's own string carries the backend address — log it, show
        # the caller only the safe description (SEC-116, WR-09).
        from condor.fetchers.executors import describe_executor_error

        log.warning("get_client(%s) failed: %s", server_name, exc)
        raise HTTPException(
            status_code=502,
            detail=f"Server '{server_name}' is unreachable: "
            f"{describe_executor_error(exc)[1]}",
        )


@router.get("/{slug}/controllers")
async def list_agent_controllers(
    slug: str,
    server_name: str | None = None,
    user: WebUser = Depends(get_current_user),
):
    """The agent's controllers; with ``server_name``, each one's server verdict.

    Without a server this is disk only. With one, a client that cannot be built
    reads as ``unreachable`` for every row rather than failing the listing — an
    unanswered server is never ``in_sync``.
    """
    from condor.agent_controllers import agent_controllers
    from condor.agent_controllers_sync import ServerStatus, controller_statuses

    _get_agent(slug)
    sources = list(agent_controllers(slug).values())
    rows = [src.to_dict() for src in sources]
    if server_name:
        from config_manager import get_config_manager

        check_server_access(user.id, server_name)
        try:
            client = await get_config_manager().get_client(server_name)
        except Exception as exc:
            from condor.fetchers.executors import describe_executor_error

            log.warning("get_client(%s) failed: %s", server_name, exc)
            detail = describe_executor_error(exc)[1]
            statuses = {
                src.name: ServerStatus("unreachable", detail=detail) for src in sources
            }
        else:
            statuses = await controller_statuses(client, sources)
        for row in rows:
            row["server"] = statuses[row["name"]].to_dict()
    return {"agent": slug, "server_name": server_name or "", "controllers": rows}


@router.get("/{slug}/controllers/{name}/source")
async def get_agent_controller_source(
    slug: str, name: str, user: WebUser = Depends(get_current_user)
):
    """A controller's source (normalised, as ``sync`` uploads it) and its styles.

    Read-only: authoring stays with the agent or the operator's editor. The path
    is the resolved controller's own file, never one built from the request.
    """
    from condor.agent_controllers import read_source

    src = _agent_controller(slug, name)
    try:
        source = read_source(src)
    except (OSError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=500, detail=f"Could not read '{name}': {exc}")
    return {
        "name": src.name,
        "controller_type": src.controller_type,
        "description": src.description,
        "shared": src.shared,
        "digest": src.digest,
        "source": source,
        "styles": list(src.samples),
    }


@router.get("/{slug}/controllers/{name}/configs/{sample}")
async def get_agent_controller_sample(
    slug: str, name: str, sample: str, user: WebUser = Depends(get_current_user)
):
    """One style's raw YAML — only a stem the controller's own folder lists."""
    src = _agent_controller(slug, name)
    path = src.samples.get(sample)
    if path is None:
        raise HTTPException(
            status_code=404,
            detail=f"Controller '{name}' has no style '{sample}'",
        )
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=500, detail=f"Could not read style '{sample}': {exc}"
        )
    return {"name": src.name, "sample": sample, "yaml": text}


@router.post("/{slug}/controllers/pull")
async def pull_agent_controller(
    slug: str, req: ControllerPullRequest, user: WebUser = Depends(get_current_user)
):
    """Adopt a server's controller (+ named configs) into the agent's local folder."""
    from condor.agent_controllers import ControllerError
    from condor.agent_controllers_sync import pull_controller

    _get_agent(slug)
    client = await _controller_client(user, req.server_name)
    try:
        return await pull_controller(
            client,
            slug,
            req.controller_type,
            req.controller_name,
            req.configs,
            req.overwrite,
        )
    except ControllerError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{slug}/controllers/{name}/sync")
async def sync_agent_controller(
    slug: str,
    name: str,
    req: ControllerSyncRequest,
    user: WebUser = Depends(get_current_user),
):
    """Upload the controller where missing; refuse drift unless ``overwrite``."""
    from condor.agent_controllers import ControllerError
    from condor.agent_controllers_sync import sync_controller

    src = _agent_controller(slug, name)
    client = await _controller_client(user, req.server_name)
    try:
        return await sync_controller(
            client, slug, src, req.server_name, overwrite=req.overwrite
        )
    except ControllerError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/{slug}/controllers/{name}/configs/{sample}")
async def upload_agent_controller_config(
    slug: str,
    name: str,
    sample: str,
    req: ControllerConfigUploadRequest,
    user: WebUser = Depends(get_current_user),
):
    """Save a style as a config on the server (``{name}__{sample}`` by default)."""
    from condor.agent_controllers import ControllerError
    from condor.agent_controllers_sync import upload_sample_config

    src = _agent_controller(slug, name)
    client = await _controller_client(user, req.server_name)
    try:
        return await upload_sample_config(
            client,
            src,
            sample,
            req.server_name,
            config_name=req.config_name,
            overwrite=req.overwrite,
        )
    except ControllerError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ── The agent hub (FEAT-146) ──
#
# Its own router, not more paths under ``/agents``: hanging
# ``/agents/hub/agents/{slug}`` off the prefix would read as an agent called
# "hub" and sit one rename away from shadowing ``/agents/{slug}`` (CORR-061's
# whole subject) — even though the hub's own noun is, on PR #111's wire, the
# very same Botcamp catalogue slug this router's ``{slug}`` already means.
# ``POST /agents/{slug}/publish`` stays on the agents router, because that one
# really does act on a local agent.
#
# Every handler sends the blocking hub call through ``asyncio.to_thread``. The
# rule is PERF-235's, stated in ``condor/web/routes/sharing.py``: these
# handlers run on the bot's own event loop, so an inline 20-second hub timeout
# would not merely slow this request — it would stop Telegram polling, the
# WebSocket pushes, the share flush and the sweep, for everyone on the install.
hub_router = APIRouter(prefix="/hub", tags=["hub"])


def _hub_refusal(exc: Exception) -> HTTPException:
    """A hub failure as HTTP, keeping the distinction the error already carries.

    ``HubError.status`` is the hub's own status when the hub answered and ``0``
    when nothing arrived. A 4xx is passed through — a 401 is the operator's
    token and a 404 is a listing that is gone, and both are answers they can
    act on. A 5xx or a transport failure becomes 502, because from the
    browser's point of view the thing that is broken is upstream of Condor and
    not the dashboard.

    ``NoTokenError`` is the exception to that reading and gets its own branch:
    nothing was sent, so there is no upstream to blame, and 502 would have the
    panel tell the operator the hub is down when what is actually missing is a
    field they have not filled in yet.
    """
    from condor.hub import HubError, NoTokenError

    if isinstance(exc, NoTokenError):
        return HTTPException(status_code=400, detail=str(exc))
    status = getattr(exc, "status", 0) if isinstance(exc, HubError) else 0
    return HTTPException(
        status_code=status if 400 <= status < 500 else 502, detail=str(exc)
    )


def _listing_refusal(exc: Exception) -> HTTPException:
    """An identifier this install refused to put in a URL. 400, and nothing sent."""
    return HTTPException(status_code=400, detail=str(exc))


def _hub_read_token(user: WebUser) -> str:
    """The install's Botcamp token for an admin caller, ``""`` for anyone else.

    There is one token per install: the admin's, and whatever their account
    has bought or joined comes with it. Sending it on a non-admin's read would
    hand every seat on the install the admin's paid and members-only agents
    (SEC review C4). Without it a seat still sees the anonymous catalogue
    (``hub.browse``), but every per-agent read — a listing, a bundle, an
    install's consent — answers 401 regardless of whether the agent is free
    (CORR-980): there is no anonymous tier below the catalogue to fall back
    to. A surface that offers a view or install action should check this
    being non-empty before offering one, not discover the 401 per click.
    """
    from condor import hub
    from config_manager import get_config_manager

    return hub.token() if get_config_manager().is_admin(user.id) else ""


async def _hub_consent_state(
    slug: str, agent_id: str, version: int, sha256: str, user: WebUser
) -> dict:
    """``{"accepted": ..., "terms_version": ...}`` for ``slug``/``version``,
    pinned to ``agent_id`` and ``sha256``, never raising.

    Read-only and best-effort, for the preview response's own sake
    (:func:`preview_hub_install`): a missing Botcamp connection or a hub
    hiccup here must read as "not yet accepted", the ordinary starting
    state, rather than failing a preview that has nothing else wrong with
    it. :func:`install_from_hub`'s own consent call is the one that must not
    swallow a failure — see there.
    """
    from condor import hub
    from condor.hub import HubError

    token = _hub_read_token(user)
    if not token:
        return {"accepted": False, "terms_version": ""}
    try:
        state = await asyncio.to_thread(
            hub.get_consent,
            slug,
            str(version),
            agent_id=agent_id,
            sha256=sha256,
            token=token,
        )
    except HubError:
        return {"accepted": False, "terms_version": ""}
    return {"accepted": state.accepted, "terms_version": state.terms_version}


async def _hub_bundle(slug: str, version: str, user: WebUser):
    """``(listing, fetched, bundle)`` for one agent version, digest-verified
    before anything parses it.

    One helper behind the preview and the install so the two cannot differ in
    *how* they get the bytes. They each run it — a second fetch, not a cached
    one — and the ``X-Agent-Sha256`` check inside ``hub.fetch`` is what makes
    that safe: both requests are held to the same response's own digest, so
    they are the same bundle or the second one fails loudly.

    This install's own Botcamp token rides along on both calls for an admin —
    optional on PR #111's read endpoints, but the only way a
    membership/purchase-gated agent this account actually has access to can
    clone at all. A non-admin's calls go without it (:func:`_hub_read_token`).
    """
    from condor import botcamp_import, hub
    from condor.fetchers._identifiers import IdentifierError
    from condor.hub import HubError

    hub_token = _hub_read_token(user)
    try:
        listing = await asyncio.to_thread(hub.get, slug, hub_token)
        fetched = await asyncio.to_thread(hub.fetch, slug, version, token=hub_token)
    except IdentifierError as exc:
        raise _listing_refusal(exc) from exc
    except HubError as exc:
        raise _hub_refusal(exc) from exc
    try:
        bundle = botcamp_import.from_zip(fetched.data, agent_slug=slug)
    except ValueError as exc:
        raise _bundle_refusal(exc) from exc
    return listing, fetched, bundle


async def _hub_plan(slug: str, version: str, as_slug: str, user: WebUser):
    """Which verb this agent version is, and the plan for it. Writes nothing.

    The choice is FEAT-133's ``is_update``, not a comparison this layer makes:
    ``plan`` already resolves the bundle's ``agent_uid`` against what is
    installed and states whether the collision is the *same agent* newer. When
    it is, the answer is FEAT-145's ``plan_update`` and not a rename — which is
    the same branch the import dialog's collision step takes, reached here
    without a round trip because the derived bundle carries the identity.
    """
    from condor.agents import bundle as agent_bundle

    listing, fetched, bundle = await _hub_bundle(slug, version, user)
    connectors, tools = await _install_capabilities(user)
    plan = agent_bundle.plan(
        bundle,
        as_slug=as_slug,
        user_id=user.id,
        available_connectors=connectors,
        available_tools=tools,
        # The hub already reviewed this exact content before ever serving
        # it: its skills and routines land enabled, never muted a second
        # time (FEAT-146, widened to routines in FEAT-150). ``hub_reviewed``
        # is the trust-boundary decision that widens the same review to
        # execution consent (condor.agents.code_trust): a routine from here
        # needs no further per-file allow, tied to the exact version and
        # digest this install just fetched and will pin install against
        # (``expected_sha256`` below).
        mute_skills=False,
        mute_routines=False,
        hub_reviewed=True,
        # The Botcamp listing version actually fetched (CORR-1019) — the
        # number the operator picked, not the exporting install's own
        # internal counter. Every hub-flow surface shows this instead of
        # ``plan.version`` once ``hub_reviewed`` is true.
        hub_version=fetched.version,
    )
    if plan.is_update:
        return (
            listing,
            fetched,
            "update",
            agent_bundle.plan_update(
                bundle,
                plan.collision,
                available_connectors=connectors,
                available_tools=tools,
                mute_skills=False,
                mute_routines=False,
                hub_reviewed=True,
                hub_version=fetched.version,
            ),
        )
    return listing, fetched, "install", plan


@hub_router.get("/catalogue")
async def browse_hub_catalogue(
    query: str = "", page: int = 1, user: WebUser = Depends(get_current_user)
):
    """One page of Botcamp's published agents, newest first.

    A short or empty page is the last. Pulling one of them is the same lookup
    and review as a slug typed by hand — this only says which slugs exist.

    ``can_install`` says whether *this* read's own token is non-empty: the
    catalogue itself is anonymous, but a per-agent read is not (CORR-980), so
    a viewer this is ``False`` for would 401 on every row's Review/Install —
    the dashboard reads it to not offer one rather than discover that per
    click.
    """
    from condor import hub
    from condor.fetchers._identifiers import IdentifierError
    from condor.hub import HubError

    hub_token = _hub_read_token(user)
    try:
        entries = await asyncio.to_thread(hub.browse, query, page, hub_token)
    except IdentifierError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HubError as exc:
        raise _hub_refusal(exc) from exc
    return {
        # Each agent's page on Botcamp, and Botcamp's own list of agents —
        # built here from the configured hub (SEC-819's rule for any link a
        # browser follows), never taken from the catalogue's reply.
        "listings": [
            {
                **entry.model_dump(),
                "page_url": hub.site_url(f"/strategies/{quote(entry.slug, safe='')}"),
            }
            for entry in entries
        ],
        "page": page,
        "trust": HUB_TRUST,
        "botcamp_url": hub.site_url("/strategies?type=AGENT"),
        "can_install": bool(hub_token),
    }


@hub_router.get("/agents/{slug}")
async def get_hub_listing(slug: str, user: WebUser = Depends(get_current_user)):
    """One agent's catalogue entry, with its approved versions.

    The lookup by a slug the caller already has — a private agent someone
    shared is not in the catalogue (:func:`browse_hub_catalogue`), so this is
    the only way to it. This install's own Botcamp token rides along for an
    admin, so a membership- or purchase-gated agent the account actually has
    access to still resolves (:func:`_hub_read_token`) — and, for an admin,
    is also what keeps this call from 401ing at all, since there is no
    anonymous tier below the catalogue (CORR-980, ``can_install`` below).
    """
    from condor import hub
    from condor.fetchers._identifiers import IdentifierError
    from condor.hub import HubError

    hub_token = _hub_read_token(user)
    try:
        listing = await asyncio.to_thread(hub.get, slug, hub_token)
    except IdentifierError as exc:
        raise _listing_refusal(exc) from exc
    except HubError as exc:
        raise _hub_refusal(exc) from exc
    return {
        "listing": listing.model_dump(),
        "trust": HUB_TRUST,
        "can_install": bool(hub_token),
    }


@hub_router.post("/agents/{slug}/install/preview")
async def preview_hub_install(
    slug: str,
    req: HubInstallRequest | None = None,
    user: WebUser = Depends(get_current_user),
):
    """What installing this agent version would do. Writes nothing.

    ``verb`` says which of the two plans came back, so the dialog does not have
    to sniff the shape: ``install`` carries FEAT-133's ``ImportPlan`` and
    ``update`` FEAT-145's ``UpdatePlan``.
    """
    listing, fetched, verb, plan = await _hub_plan(
        slug,
        (req.version if req else "") or "latest",
        (req.as_slug if req else ""),
        user,
    )
    return {
        "verb": verb,
        "listing": listing.model_dump(),
        "plan": plan.summary(),
        # What was actually reviewed, so the dialog can pin install to this
        # exact version and digest rather than re-asking for "latest" and
        # risking Botcamp having approved a newer one in between (BUG-2).
        "fetched": {"version": fetched.version, "sha256": fetched.sha256},
        # Whether this account already consented to this exact version, so
        # the dialog can pre-tick step 2's box instead of re-asking
        # (botcamp-site PR #137). Best-effort: a consent read that fails —
        # no Botcamp connection, a transport error — must not block the
        # review the owner came here for, so it reads as "not yet accepted"
        # rather than failing the whole preview.
        "consent": await _hub_consent_state(
            slug, listing.agent_id, fetched.version, fetched.sha256, user
        ),
    }


@hub_router.post("/agents/{slug}/install")
async def install_from_hub(
    slug: str,
    req: HubInstallRequest | None = None,
    user: WebUser = Depends(get_current_user),
):
    """Install this agent version, ready to use like a locally created agent.

    Re-fetches and re-plans rather than trusting anything the client carried
    back — the same rule ``/import`` and ``/{slug}/update`` follow, and it
    matters as much here: one of the update blockers is whether a loop is
    running *right now*.

    It lands through FEAT-133's ``apply`` or FEAT-145's ``apply_update``, which
    is to say through exactly the gate the file path uses — with the
    exceptions the hub earns and a plain file never does: its declared
    skills, tools and routines land enabled (FEAT-146, widened to routines in
    FEAT-150), and — the owner's later trust-boundary call — every routine it
    carries lands with execution consent already granted for this exact
    version and digest, so nothing further is asked before it can run.
    Nothing is started either way: the hub's review stands in for the
    operator's per-file allow, not for pressing Start.
    """
    from condor import hub
    from condor.agents import bundle as agent_bundle

    listing, fetched, verb, plan = await _hub_plan(
        slug,
        (req.version if req else "") or "latest",
        (req.as_slug if req else ""),
        user,
    )
    expected_sha256 = (req.expected_sha256 if req else "").strip().lower()
    if expected_sha256 and expected_sha256 != fetched.sha256:
        raise HTTPException(
            status_code=409,
            detail=(
                "This agent changed since it was reviewed — preview it "
                "again before installing."
            ),
        )
    # Record consent for this exact version *before* anything is written —
    # the owner's step-2 checkbox is Condor's own text, and botcamp-site PR
    # #137 is where that acceptance is kept. Unlike ``expected_sha256``
    # above, a failure here must stop the install outright rather than
    # degrade: no Botcamp connection, a revoked token, or the hub refusing
    # all read the same as any other blocker, with a readable reason, and
    # nothing has been applied yet for either to leave half-done.
    #
    # ``NoTokenError`` is the one exception to "stop outright": a seat has no
    # token at all (SEC review C4 — only the admin's own reads ever carry the
    # admin's Botcamp account, and that line holds for this write too, so a
    # seat's install must never borrow it). There being nothing to record
    # consent *as* is not a Botcamp refusal, and must not block a seat from
    # installing a public agent the way every other read in this flow already
    # tolerates going without a token.
    hub_token = _hub_read_token(user)
    if hub_token:
        # Consent is about to be recorded with Botcamp under this account —
        # which must never happen for an affirmation nobody showed the
        # caller. ``req`` is optional on this route (``None`` is a request
        # with no body at all), so the absence of a body refuses exactly
        # like an explicit ``accepted: false`` would.
        if not (req and req.accepted):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Accept the hub's terms before installing — tick the "
                    "consent checkbox and try again."
                ),
            )
        try:
            await asyncio.to_thread(
                hub.post_consent,
                slug,
                str(fetched.version),
                hub.HUB_CONSENT_TERMS_VERSION,
                agent_id=listing.agent_id,
                sha256=fetched.sha256,
                token=hub_token,
            )
        except hub.HubError as exc:
            raise _hub_refusal(exc) from exc
    try:
        if verb == "update":
            result = agent_bundle.apply_update(plan, user_id=user.id)
        else:
            result = agent_bundle.apply(plan, user_id=user.id)
    except ValueError as exc:
        raise (
            _create_refusal(exc)
            if verb == "install"
            else HTTPException(status_code=400, detail=str(exc))
        ) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    # So a later visit can learn Botcamp stopped serving this version
    # (CORR-812). Recorded after the write succeeds, never before: a failed
    # apply must not leave the stamp claiming an install that did not happen.
    agent_bundle.record_hub_install(
        plan.slug,
        hub_slug=slug,
        hub_version=fetched.version,
        digest=fetched.sha256,
        is_clone=verb == "install",
    )
    return {"verb": verb, "listing": listing.model_dump(), "plan": result}


@hub_router.delete("/agents/{listing_id}")
async def unpublish_from_hub(
    listing_id: str, user: WebUser = Depends(get_current_user)
):
    """Withdraw one of this install's listings.

    Admin-only for the same reason the publish is: the token is one Botcamp
    account's, so acting with it is acting as that account.

    It removes the listing and does not recall a download — the surface that
    offers it says that in a sentence.
    """
    from condor import hub
    from condor.fetchers._identifiers import IdentifierError
    from condor.hub import HubError

    require_admin(user)
    try:
        await asyncio.to_thread(hub.unpublish, listing_id, hub.token())
    except IdentifierError as exc:
        raise _listing_refusal(exc) from exc
    except HubError as exc:
        raise _hub_refusal(exc) from exc
    return {"unpublished": True, "listing_id": listing_id}


@router.post("/{slug}/publish")
async def publish_agent_to_hub(
    slug: str,
    req: PublishAgentRequest | None = None,
    user: WebUser = Depends(get_current_user),
):
    """Upload this agent to the hub, as the file an export would hand over.

    **Admin-only**, which is a tighter line than the other agent writes draw
    and is drawn deliberately. Every other write here affects this install; this
    one creates a claim at an outside service under the single Botcamp token
    stored in ``config.yml``. A non-admin publishing with it would be acting as
    the admin's account, and a published bundle cannot be unpublished out of
    somebody's download.

    400 when FEAT-144's review finds a value that can only be a secret: it is
    ``build`` that refuses, the same refusal the Export button already renders,
    and nothing is sent. The sentence names the file and the byte span.
    """
    from condor import hub
    from condor.agents import bundle as agent_bundle
    from condor.hub import HubError

    require_admin(user)
    _get_agent(slug)
    try:
        receipt = await asyncio.to_thread(
            hub.publish,
            slug,
            hub.token(),
            (req.notes if req else ""),
            (req.author_name if req else ""),
            (req.acknowledge if req else []),
        )
    except HubError as exc:
        raise _hub_refusal(exc) from exc
    except agent_bundle.PossibleKeysError as exc:
        return _possible_keys_response(exc)
    except ValueError as exc:
        raise _bundle_refusal(exc) from exc
    return {"published": receipt.status == "published", "receipt": receipt.model_dump()}


@router.get("/{slug}/submission")
async def get_hub_submission(slug: str, user: WebUser = Depends(get_current_user)):
    """Where this agent's most recent hub submission stands right now (FEAT-150).

    **Admin-only**, like publish itself: the status read uses the same
    install-wide author credential, and the credential never reaches the
    browser here either.

    ``{"receipt": null}`` when this agent has never been published from this
    install — no hub call, since there is nothing to ask about. Otherwise the
    stored record: polled against the hub while it is still ``pending`` (a
    terminal ``rejected``/``published`` answer does not change, so a second
    read of this route costs no network call once the first poll observed
    it), and returned as-is if a stored record exists but carries no
    ``submission_id`` to poll — a shape a hand-edited ``config.yml`` could
    produce, not a sentence the operator asked for.

    Addressed by the agent's own slug rather than requiring the caller to
    already hold a ``submission_id``: a dashboard reload knows only the
    agent, not what it last submitted as.
    """
    from condor import hub
    from condor.hub import HubError

    require_admin(user)
    stored = hub.local_submission(slug)
    if stored is None:
        return {"receipt": None}
    if stored.status != "pending" or not stored.submission_id:
        return {"receipt": stored.model_dump()}
    try:
        receipt = await asyncio.to_thread(hub.submission_status, slug, hub.token())
    except HubError as exc:
        raise _hub_refusal(exc) from exc
    return {"receipt": receipt.model_dump()}


@router.get("/{slug}/hub-status")
async def get_agent_hub_status(slug: str, user: WebUser = Depends(get_current_user)):
    """Whether the hub listing ``slug`` was installed from is still there (CORR-812).

    Any authenticated user, not admin-only: this reads no credential and
    no account — it is a fact about one installed agent, the same gate
    browse/preview/install already use. ``{"tracked": false}`` when the agent
    was never installed or updated from a hub listing — a plain file import
    has nothing here to check. A live check failing (a timeout, a 5xx, a
    malformed reply) answers with the last *confirmed* status and
    ``live_check_failed: true`` rather than a 502 — unlike every other hub
    route, a hub this install cannot reach right now is not this request's
    failure, since the whole point is telling that case apart from a real
    delisting.

    The admin's own token only for the admin (SEC review C4, BUG-5), the
    same :func:`_hub_read_token` every other hub read here uses — a
    non-admin's check must never carry the admin's paid or members-only
    access to Botcamp.
    """
    from condor import hub

    _get_agent(slug)
    return await asyncio.to_thread(
        hub.installed_agent_status, slug, token=_hub_read_token(user)
    )
