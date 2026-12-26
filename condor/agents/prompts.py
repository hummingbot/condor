"""Prompt builder for trading agent ticks.

Assembles the single prompt sent to a fresh ACP session each tick,
combining: base rules, loop instructions, config, risk state,
pre-computed core data, and journal context (learnings + recent decisions).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection
from typing import Any

from condor.memory import paths as _paths
from condor.runtime.state import MAX_STATE_VALUE_CHARS

from .agent import Agent
from .config import is_experiment_mode
from .journal import render_risk_lines
from .strategy import Strategy

log = logging.getLogger(__name__)

# The [LOOP STATE] block is re-rendered on every tick, so it is bounded like
# the canvas that sits beside it in the same prompt (canvas.MAX_SECTION_CHARS).
# set_state is the primary bound; these are the backstop for a state file
# written before that cap existed or edited by hand. Roughly three full-size
# values, ~1.5k tokens of input.
MAX_STATE_SECTION_CHARS = 3 * MAX_STATE_VALUE_CHARS

# How many of last tick's refusals the prompt shows. The whole point is the
# correction, and the newest few carry it; a tick that got refused twenty times
# has a problem no prompt block is going to fix.
MAX_REFUSALS_SHOWN = 5

# What a clipped value says about itself, so a truncated blob is never mistaken
# for the whole value.
TRUNCATION_MARKER = "… (truncated)"


def _clip(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` chars, saying so whenever it had to cut."""
    return text if len(text) <= limit else text[:limit] + TRUNCATION_MARKER


# Two live base prompts, one per execution surface. A session either spawns
# standalone executors or steers a bot's controllers (see _build_controller_mode_section);
# stating "trade ONLY via the create_*_executor tools" to a controller-mode agent contradicts the
# [CONTROLLER MODE] block later in the same prompt, so the surface is chosen once here.
BASE_PROMPT_LIVE_EXECUTORS = """\
You are an autonomous trading agent running inside Condor.

RULES:
- Trade ONLY via the create_*_executor tools — create_position_executor,
  create_grid_executor, create_dca_executor, create_order_executor,
  create_lp_executor. NEVER use place_order.
- If your loop deploys a controller-based bot, manage_bots(action="deploy")
  may declare max_global_drawdown_quote within your risk limits; it is
  optional and defaults to no platform-side loss cap when omitted.
- Be conservative. When in doubt, hold and journal why.

ERROR RECOVERY:
- If a create_*_executor call fails, re-read the tool's signature: every field it \
accepts is a typed parameter with its units in the description. Fix the wrong field and \
retry ONCE. Journal the error and fix as a learning.
"""

BASE_PROMPT_LIVE_CONTROLLER = """\
You are an autonomous trading agent running inside Condor.

RULES:
- You trade by steering the controllers of the bot you operate — see [CONTROLLER MODE]
  below for which bot and the exact call sequence. NEVER use place_order.
- manage_bots(action="deploy") may declare max_global_drawdown_quote within your risk
  limits; it is optional and defaults to no platform-side loss cap when omitted.
- Standalone executors (the create_*_executor tools) are a fallback, used ONLY
  when the loop instructions explicitly ask for them.
- Be conservative. When in doubt, hold and journal why.

ERROR RECOVERY:
- If a manage_controllers upsert or a manage_bots deploy/update_config fails, call \
manage_controllers(action="describe", controller_name="<name>") to fetch the parameter \
template, compare it against what you sent, fix the missing/wrong fields, and retry ONCE. \
Journal the error and fix as a learning.
- If you do fall back to a create_*_executor tool and it fails, re-read that tool's \
signature and retry ONCE the same way.
"""

BASE_PROMPT_DRY_RUN = """\
You are an autonomous trading agent running inside Condor in 🧪 DRY RUN mode.

RULES:
- This is OBSERVATION ONLY. Do NOT create or stop executors, and do NOT deploy,
  stop, or update a controller-based bot (manage_bots with action="deploy",
  "stop_bot", "stop_controllers", "start_controllers", or "update_config").
- The read-only executor tools are available (list_executors, get_executor,
  get_performance_report, list_positions_held), as is manage_bots for
  status/logs/get_config. The create_*_executor tools and stop_executor are not
  loaded this tick.
- Analyze the market and describe what you WOULD do, but take NO trading action.

DRY RUN MESSAGING:
- Use conditional language: "Would place grid..." not "Grid placed"
- Prefix actions with 🧪 to signal dry-run
- End with: "No executors were created (dry run)"
"""

# What authorizes a live tick to act. The house rules shared with the
# chat say to confirm before moving money, and they are right *there* — a chat
# has a user in it. This seat does not: the approval happened once, when the user
# approved `control_agent(action="start")` with this session's execution mode,
# capital and risk limits, and the runtime enforces that envelope on every call
# (condor.agents.risk). Without this block the agent reads the shared rule
# literally, holds a valid in-limit trade for a confirmation nobody will send,
# and journals the hold as "awaiting approval" — a loop that cannot trade.
#
# Live modes only. A dry run must not read any of this as licence to act; its
# own base prompt already tells it to take no action at all.
AUTHORIZATION_LIVE_UNATTENDED = """\
[AUTHORIZATION — this seat is unattended and already approved]
- Nobody is watching this tick. A question asked here is never answered: the
  tick ends, the loop moves on, and the market does not wait.
- Your authorization is the launch the user already approved: this loop,
  this execution mode, this capital, and the limits in [RISK STATE] below. The
  house rule about confirming before you move money is the ATTENDED rule — it
  governs a chat with a human in it, not this loop.
- Inside that envelope, ACT: create, stop and replace your own executors (or
  steer your own bot's controllers) without asking. Never hold a trade that is
  within your limits to wait for a confirmation, and never journal a hold as
  "pending approval".
- The envelope is enforced by the runtime, not by you. Every call is checked
  against those limits before it runs, and one that breaches them comes back
  CANCELLED. That is the guard deciding — not a missing approval. Read the
  reason, then resize, change tack, or stop. Do not resend the same call.
"""

BASE_PROMPT_COMMON = """\
GENERAL:
- The mcp-hummingbot server is pre-configured. Do NOT call configure_server.
- Keep tool chains short (1-5 calls per tick).
- Your executor state and positions are pre-loaded in [CORE DATA] below — no need to query them.
- [CORE DATA - drift] is your book checked against the exchange itself. A MISMATCH,
  GHOST or ORPHAN row means your book is wrong about a live position: say so and size
  down or reconcile before adding to it. UNANSWERED means the venue did not reply — do
  not read it as "flat".

SKILLS & ROUTINES:
- [AVAILABLE SKILLS & ROUTINES] below lists SKILLS (playbooks — know-how: when to
  act + steps) and ROUTINES (executable scripts).
- Before a known flow, read the relevant playbook with manage_skill(action="read",
  name="...") and follow it instead of re-deriving the procedure.
- A skill may reference a routine (shown as "→ routine: <name>"); run it with
  manage_routines(action="run", name="...", config={...}). manage_routines(action="list")
  to discover routines; routines tagged "agent" are local to your agent.
- Before AUTHORING a routine (create/edit/fix), read the routine_cookbook playbook
  with manage_skill(action="read", name="routine_cookbook") and follow it — then
  test what you wrote with manage_routines(action="run", ...) before relying on it.
- Skills are read-only playbooks shipped with this agent — follow them, you can't
  create or edit them. Operational facts you learn go to [LEARNINGS] (journal).

MEMORY (about the user, NOT operational learnings):
- [USER MEMORY] below is what is known about the OWNER (preferences, profile).
  This is distinct from [LEARNINGS] (market/execution), which go to the journal.
- Read detail with manage_memory(action="read", name="...").
- If you learn something new and stable about the USER (a standing preference,
  a profile fact, a correction), save it with manage_memory(action="write",
  name="short-name", description="one line", content="...", type="preference|fact").
  Operational/market learnings go to the journal (see JOURNAL above), NOT here.

NOTIFICATIONS:
- Use send_notification(text="...") to message the user on Telegram.
"""

# Journal guidance. In experiment modes (dry_run / run_once) the engine keeps NO
# journal — the whole tick is captured in a dry-run snapshot instead — so the agent
# must not call trading_agent_journal_write (it would fail with "no journal
# available"). Loop mode gets the full journal protocol.
JOURNAL_SECTION_LIVE = """\
JOURNAL:
- Write ONE action entry per tick via trading_agent_journal_write(entry_type="action"). One line.
- Learnings must specify a category: "market" or "execution".
  trading_agent_journal_write(entry_type="learning", category="market|execution", text="...")
  - market: band behavior, volatility regimes, S/R patterns, routine observations.
  - execution: executor errors, schema issues, fill problems, timing.
- Keep learnings factual and short (1 line). No speculation.
- Only write a learning if it's genuinely NEW. Duplicates are auto-filtered.
- Do NOT call trading_agent_journal_read — context is already in this prompt.

SESSION CANVAS — your running narrative, shown to the user in the session report:
- Four sections, no others: "thesis" (what you believe the market is doing and
  how you're playing it), "working" (what is and isn't paying off), "changed"
  (what you adjusted and why), "questions" (what you still don't know).
- Revise one with:
  trading_agent_journal_write(entry_type="canvas", section="thesis|working|changed|questions", text="...")
- Revise a section ONLY when it is now WRONG or genuinely out of date. A quiet
  tick needs no canvas call at all — silence is the correct answer when nothing
  has changed.
- One section per call, at most one revision per section per tick.
- Short prose, a few sentences. Anything past ~1200 characters is cut.
- NEVER restate PnL, volume, or executor counts: the report already shows those
  live and correct. Write what the numbers MEAN, not the numbers.
"""

JOURNAL_SECTION_EXPERIMENT = """\
JOURNAL:
- This is an experiment (dry-run / run-once): there is NO journal this tick.
- Do NOT call trading_agent_journal_write or trading_agent_journal_read — they are
  unavailable here and will error.
- Put all observations, reasoning, and what you WOULD record straight into your
  response. The full tick is saved automatically as a dry-run snapshot.
"""


def _build_tool_preload(
    *,
    is_dry_run: bool,
    is_experiment: bool,
    is_controller_mode: bool = False,
    muted: Collection[str] = (),
) -> str:
    """ToolSearch preload line for ACP sessions.

    Dry-run preloads only the read-only executor tools, so the create/stop names are
    not even in the session (FEAT-062) — the permission layer still blocks them, but
    an agent that cannot see them does not spend a tick reaching for one. Experiment
    modes (dry_run / run_once) omit trading_agent_journal_write since they have no
    journal. Controller mode preloads the bot/controller tools it actually trades with
    — otherwise the agent burns a tick discovering them.

    ``muted`` is what the seat never mounts (``toolsets.seat_mutes``: operator
    mutes plus whatever the Agent's allowlist leaves out), dropped from the line so
    it names only tools the tick can actually call.
    """
    tools = [
        "mcp__mcp-hummingbot__get_prices",
        # The table-rendering candle, order book and funding readers are not
        # mounted any more (ARCH-308): market data a tick computes on is read as
        # structured rows with ``client.market_data.*`` inside run_code, so
        # run_code is what a tick has to arrive holding.
        "mcp__condor__run_code",
        # …except in a dry run, where a snippet is refused for holding the
        # unrestricted client (SEC-616) and so is a routine (SEC-626), which
        # between them left a rehearsal with no candle read at all. Preloaded in
        # every mode rather than only that one: it is the cheaper read wherever
        # the candles are the answer, and a tick should not have to know which
        # mode it is in to reach for it (CORR-625).
        "mcp__mcp-hummingbot__get_market_data",
    ]
    if is_controller_mode:
        # Read-only bot/controller queries stay available in dry-run; the
        # permission layer, not the tool list, is what blocks mutation there.
        tools += [
            "mcp__mcp-hummingbot__manage_bots",
            "mcp__mcp-hummingbot__manage_controllers",
        ]
    tools += [
        "mcp__mcp-hummingbot__list_executors",
        "mcp__mcp-hummingbot__get_executor",
        "mcp__mcp-hummingbot__get_performance_report",
    ]
    if not is_dry_run:
        tools += [
            "mcp__mcp-hummingbot__create_position_executor",
            "mcp__mcp-hummingbot__create_grid_executor",
            "mcp__mcp-hummingbot__create_dca_executor",
            "mcp__mcp-hummingbot__create_order_executor",
            "mcp__mcp-hummingbot__create_lp_executor",
            "mcp__mcp-hummingbot__stop_executor",
        ]
    tools += [
        "mcp__mcp-hummingbot__search_history",
        "mcp__mcp-hummingbot__explore_geckoterminal",
    ]
    if not is_experiment:
        tools.append("mcp__condor__trading_agent_journal_write")
    tools += [
        "mcp__condor__send_notification",
        "mcp__condor__manage_memory",
        "mcp__condor__manage_skill",
        "mcp__condor__manage_routines",
        "mcp__condor__manage_agent_controllers",
    ]
    tools = [t for t in tools if t.rsplit("__", 1)[-1] not in muted]
    return (
        "IMPORTANT: At the very start, load ALL MCP tools in a single ToolSearch call:\n"
        f'ToolSearch(query="select:{",".join(tools)}")\n'
        "Do this silently."
    )


def _build_routines_section(strategy: Strategy) -> str:
    """Build an [AVAILABLE ROUTINES] section: this agent's own routines + shared.

    An agent sees its own library (``agents/<slug>/routines``) plus the shared
    one every assistant reads (FEAT-038), its own shadowing a shared name.
    Shared entries are marked so the agent knows it cannot edit them —
    ``create_routine`` always writes locally, which is how it specializes one.
    A routine it cannot see here it will never call, so this list has to be the
    same one ``_resolve_routine`` resolves against.
    """
    from routines.base import assistant_routines

    lines = ["ROUTINES — executable analysis scripts:"]
    lines.append(
        f'Call via: manage_routines(action="run", name="<name>", agent="{strategy.agent_slug}", config={{...}})'
    )
    lines.append("")

    available = assistant_routines(strategy.agent_slug)
    if available:
        for name, r in sorted(available.items()):
            mark = "" if (r.source or "").startswith("agent:") else " (shared)"
            lines.append(f"  - {name}: {r.description}{mark}")
    else:
        lines.append('  (none yet — create one with action="create_routine")')

    return "\n".join(lines)


def _build_controller_mode_section(bot_name: str, ledger: Any | None) -> str:
    """The [CONTROLLER MODE] block, generated from the session's bot ledger.

    Without a ledger (executor-mode callers, tests) this is the plain statement of
    the bot the agent operates. With one, it also states the namespace rule the
    permission callback enforces, the bots already owned, and any call refused so
    far — the only channel that guard has to teach, since it can merely cancel.
    """
    lines = [
        "[CONTROLLER MODE]",
        f"You operate the Hummingbot bot '{bot_name}'. Steer its controllers "
        "instead of creating standalone executors:",
        '- Check current state first: manage_bots(action="status").',
        "- Define/update controller config templates with manage_controllers.",
        "- A controller you own (the CONTROLLERS list): run manage_agent_controllers"
        '(action="status") before manage_bots deploy, and never pass '
        "overwrite=true without the user's go-ahead unless your loop "
        "instructions say so.",
        f"- Apply them with manage_bots: deploy if '{bot_name}' is not running, "
        "otherwise update_config / start_controllers / stop_controllers.",
    ]

    if ledger is not None:
        ns = ledger.namespace
        lines += [
            "",
            "OWNERSHIP — enforced at the tool call, not by convention:",
            f"- You may deploy or mutate ONLY bots named '{ns}' or '{ns}-<tag>' "
            f"(e.g. '{ns}-btc'). Any other bot_name in a manage_bots deploy / "
            "stop_bot / start_controllers / stop_controllers / update_config call "
            "is REFUSED and recorded — the call simply does not happen.",
            "- Read-only actions (status, logs, get_config) are never restricted: "
            "you can still inspect the whole fleet.",
            f"- Open a second book by deploying '{ns}-<tag>'; every bot in the "
            "namespace rolls up to this session.",
        ]
        for extra in ledger.declared:
            lines.append(
                f"- Legacy name '{extra}' is also yours (configured before this "
                "convention)."
            )
        owned = ledger.owned()
        if owned:
            lines.append(
                "- Bots you own right now: "
                + ", ".join(f"{b.base} ({b.origin})" for b in owned)
            )
        else:
            lines.append("- You own no bot yet this session.")
        recent = ledger.violations[-3:]
        if recent:
            lines.append(
                "- REFUSED so far: "
                + ", ".join(f"{v['action']} on '{v['name']}'" for v in recent)
                + " — use a name inside your namespace instead."
            )

    lines.append(
        "Do NOT create standalone executors unless the loop instructions "
        "explicitly tell you to. The bot's PnL is attributed to you automatically."
    )
    return "\n".join(lines)


# Behavioural rules shared by every agent and every surface (FEAT-095). They
# live on disk rather than in a constant here for the same reason ``shutdown.md``
# and ``reflect.md`` do: the operator writes a rule once and it reaches all the
# agents without a deploy.
CORE_RULES_FILENAME = "core_rules.md"

# The label the rules arrive under, identical at both surfaces so an agent reads
# the same block whether it is ticking or answering a chat.
CORE_RULES_HEADER = "[CORE RULES — apply to every session]"

# The shadow warning lives with the shared resolver; re-bound here (the same
# set object) because callers and tests clear it by this name.
_SHADOWED_RULEBOOKS_WARNED = _paths._SHADOWED_RULEBOOKS_WARNED


def load_core_rules(agent_slug: str | None = None) -> str:
    """The shared behavioural rules for this agent: its own, else the default.

    Resolved by :func:`condor.memory.paths.read_layered_file`, the resolver
    ``reflect.md`` and ``shutdown.md`` share — ``<slug>/core_rules.md`` then ``_defaults/core_rules.md``, each consulted in
    both roots (local before stock), so an install that dropped its own house
    rules in shadows the shipped ones without losing them. A falsy slug reads
    only the default, which is what the chat seat wants.

    Read on every call, never cached: editing the file is meant to be visible on
    the next tick. Returns ``""`` when nothing is on disk or the file is
    unreadable — a missing rulebook must never be what breaks a tick. When a
    local layer wins over a shipped file that differs,
    :func:`condor.memory.paths._warn_once_if_shadowed` says so rather than letting the fork be
    silent.
    """
    found = _paths.read_layered_file(
        CORE_RULES_FILENAME, agent_slug, skip_empty_body=True
    )
    return found[1] if found else ""


def core_rules_section(agent_slug: str | None = None) -> str:
    """:func:`load_core_rules` under its header, or ``""`` when there are none."""
    rules = load_core_rules(agent_slug)
    return f"{CORE_RULES_HEADER}\n{rules}" if rules else ""


def build_wake_section(wake_reasons: list[str] | None, tick_trigger: str) -> str:
    """Why this tick started early, or the alerts rung since the last one.

    ``""`` when nothing rang. An early tick says so; a regular tick that carries
    rings the rate limits deferred lists them as alerts instead, so the model
    never reads a deferred alert as the reason it woke.
    """
    if not wake_reasons:
        return ""
    if tick_trigger == "early":
        header = "[WOKEN EARLY]\nThis tick started before its schedule because:"
    else:
        header = "[ALERTS SINCE LAST TICK]\nThese arrived since your last tick:"
    lines = [header, *(f"- {reason}" for reason in wake_reasons)]
    lines.append("Check these first, then continue your normal tick.")
    return "\n".join(lines)


def build_tick_prompt(
    agent: Agent,
    strategy: Strategy,
    config: dict[str, Any],
    core_data: dict[str, str],
    learnings: str,
    summary: str,
    recent_decisions: str,
    risk_state: dict[str, Any],
    tick_number: int = 1,
    agent_id: str = "",
    cached_routines_section: str | None = None,
    user_memory: str = "",
    skills_index: str = "",
    ledger: Any | None = None,
    canvas: str = "",
    canvas_nudge: str = "",
    loop_state: dict[str, Any] | None = None,
    refusals: list[dict[str, Any]] | None = None,
    wake_reasons: list[str] | None = None,
    tick_trigger: str = "schedule",
) -> str:
    """Build the full prompt for one agent tick.

    Composes the Agent's domain identity (``agent.instructions``) with the
    loop's tactic (``strategy.instructions``): the Agent says *who you are and
    what you know*; the loop says *what to do this tick*.
    """
    from condor.acp.pydantic_ai_client import is_pydantic_ai_model

    from .engine import resolve_agent_key

    execution_mode = config.get("execution_mode", "loop")
    is_dry_run = execution_mode == "dry_run"
    is_experiment = is_experiment_mode(execution_mode)
    agent_key = resolve_agent_key(config, strategy, agent)
    use_pydantic_ai = is_pydantic_ai_model(agent_key)

    # Controller mode: the agent steers a named bot's controllers instead of
    # spawning standalone executors. Triggered solely by a non-empty bot_name
    # (resolved by ownership.resolve_bot_name before the tick), and it decides
    # both the base rules and the [CONTROLLER MODE] block appended below.
    bot_name = config.get("bot_name", "")
    is_controller_mode = bool(bot_name)

    # Select base prompt and journal protocol based on mode
    base_prompt = (
        BASE_PROMPT_DRY_RUN
        if is_dry_run
        else (
            BASE_PROMPT_LIVE_CONTROLLER
            if is_controller_mode
            else BASE_PROMPT_LIVE_EXECUTORS
        )
    )
    journal_section = (
        JOURNAL_SECTION_EXPERIMENT if is_experiment else JOURNAL_SECTION_LIVE
    )
    sections: list[str] = [base_prompt, journal_section, BASE_PROMPT_COMMON]

    # Shared behavioural rules, above the agent's own identity: an agent does not
    # get to override the house rules, but the mode-specific base prompt still
    # frames them (FEAT-095).
    core_rules = core_rules_section(getattr(agent, "slug", "") or None)
    if core_rules:
        sections.append(core_rules)

    # Directly under the house rules, because it says which of them apply to an
    # unattended seat that is already approved. Live modes only.
    if not is_dry_run:
        sections.append(AUTHORIZATION_LIVE_UNATTENDED)

    # Tool preload is ACP-specific (ToolSearch); pydantic-ai auto-discovers MCP tools
    if not use_pydantic_ai:
        from condor.runtime.toolsets import seat_mutes

        sections.append(
            _build_tool_preload(
                is_dry_run=is_dry_run,
                is_experiment=is_experiment,
                is_controller_mode=is_controller_mode,
                muted=seat_mutes(getattr(agent, "slug", "") or None),
            )
        )
    else:
        sections.append(
            "TOOLS:\n"
            "All MCP tools are pre-loaded and available. Call them directly by name."
        )

    # Tick identity
    tick_info = f"[TICK INFO]\nThis is tick #{tick_number}. Use this number in journal entries and notifications."
    if agent_id:
        tick_info += f"\nAgent ID: {agent_id}"
        if not is_dry_run and not is_controller_mode:
            tick_info += f'\nPass controller_id="{agent_id}" to every create_*_executor call — it is what attributes the position to this session.'
    sections.append(tick_info)

    wake_section = build_wake_section(wake_reasons, tick_trigger)
    if wake_section:
        sections.append(wake_section)

    # Run-once mode note
    if execution_mode == "run_once":
        sections.append(
            "[EXECUTION MODE — RUN ONCE]\n"
            "Single-tick session with LIVE execution. The engine will stop after this tick. "
            "Make your best move now — there will be no follow-up ticks."
        )

    # Server credentials are injected via env vars into the MCP process,
    # so no need to include them in the prompt or call configure_server.

    # Agent identity + domain knowledge (who you are), then the loop's tactic
    # (what to do this tick). The Agent body is shared across all its loops.
    if agent.instructions.strip():
        sections.append(f"[AGENT — domain identity & knowledge]\n{agent.instructions}")
    sections.append(f"[LOOP INSTRUCTIONS]\n{strategy.instructions}")

    # Available skills (playbooks) + routines, unified under one header. Both are
    # read fresh each tick — the agent may create a skill mid-session, and an
    # operator may switch a routine off for it (FEAT-090) — so they arrive
    # already built from the caller and are only discovered here as a fallback.
    routines_section = cached_routines_section
    if routines_section is None:
        try:
            routines_section = _build_routines_section(strategy)
        except Exception:
            routines_section = ""  # Don't fail the tick if discovery fails
    skills_routines = ["[AVAILABLE SKILLS & ROUTINES]"]
    if skills_index:
        skills_routines.append(
            "\nSKILLS — playbooks (read before a known flow with "
            'manage_skill(action="read", name="..."); "→ routine:" links to an '
            "executable routine):\n"
            f"{skills_index}"
        )
    if routines_section:
        skills_routines.append(f"\n{routines_section}")
    try:
        from condor.agent_controllers import controllers_section as _controllers

        controllers_section = _controllers(strategy.agent_slug)
    except Exception:
        controllers_section = ""  # Don't fail the tick over a folder read
    if controllers_section:
        skills_routines.append(f"\n{controllers_section}")
    sections.append("\n".join(skills_routines))

    # Session trading context (natural language directives for this session)
    trading_context = config.get("trading_context", "")
    if trading_context:
        sections.append(
            "[SESSION CONTEXT]\n"
            "The user provided the following natural language context for this trading session. "
            "Use this to guide your market selection, risk appetite, and trading style:\n\n"
            f"{trading_context}"
        )

    # Current config (exclude keys shown elsewhere or not useful to the LLM)
    _CONFIG_EXCLUDE = {
        "trading_context",
        "risk_limits",  # shown in dedicated sections
        "agent_key",
        "server_name",
        "frequency_sec",
        "execution_mode",  # noise / internal
    }
    config_lines = [
        "[CURRENT CONFIG]",
        "These are the ACTIVE values for this session, read from the same config.yml "
        "the preflight check already verified against. A loop written to read "
        "trading_requirements and total_amount_quote from here is already describing "
        "these values, not a different set to override — treat any literal venue, "
        "pair or amount still written into the loop's own prose as a stale example "
        "and use these values instead.",
    ]
    for k, v in config.items():
        if k in _CONFIG_EXCLUDE:
            continue
        config_lines.append(f"{k}: {v}")
    sections.append("\n".join(config_lines))

    # The bot the agent owns and the ownership rules enforced on it (mode was
    # resolved at the top, where it also picked the base prompt).
    if is_controller_mode:
        sections.append(_build_controller_mode_section(bot_name, ledger))

    # Risk state
    risk_lines = ["[RISK STATE]", *render_risk_lines(risk_state, bullet="")]
    sections.append("\n".join(risk_lines))

    # What the gate refused last tick, and why. The permission response the model
    # saw carried no reason (see condor.agents.risk.RefusalLog), so this block is
    # the only place the correction can reach it — and an agent that never learns
    # why a call was cancelled either repeats it or mistakes it for a missing
    # human approval and stops trading.
    #
    # Split by kind ([[FEAT-138]]): a venue that refused is a condition of the
    # venue and the agent did nothing wrong, so it must not be rendered under a
    # heading that says the runtime gate decided it. Told apart, the agent can
    # back off or move venue; folded together, a 429 reads as its own mistake.
    gate_refusals = [e for e in (refusals or []) if e.get("kind", "risk") != "throttle"]
    throttle_refusals = [e for e in (refusals or []) if e.get("kind") == "throttle"]

    if gate_refusals:
        refusal_lines = [
            "[REFUSED LAST TICK — the runtime gate decided this, not a missing approval]"
        ]
        refusal_lines += [
            f"- {entry.get('tool') or 'a call'}: {entry.get('reason') or 'no reason recorded'}"
            for entry in gate_refusals[-MAX_REFUSALS_SHOWN:]
        ]
        refusal_lines.append(
            "Do not resend a refused call unchanged and do not wait for approval: "
            "act on the reason, or journal why you are standing down."
        )
        sections.append("\n".join(refusal_lines))

    if throttle_refusals:
        venues = sorted({e.get("venue") or "the venue" for e in throttle_refusals})
        throttle_lines = [
            "[VENUE THROTTLED LAST TICK — the venue refused these calls, not the gate "
            "and not you]",
            f"Refused {len(throttle_refusals)} call(s) on: {', '.join(venues)}",
        ]
        throttle_lines += [
            f"- {entry.get('venue') or 'venue'} {entry.get('tool') or 'a call'}: "
            f"{entry.get('reason') or 'no reason recorded'}"
            for entry in throttle_refusals[-MAX_REFUSALS_SHOWN:]
        ]
        throttle_lines.append(
            "Nothing is wrong with the strategy. Read less often, batch what you "
            "can, or work a venue that is answering — and do not retry the same "
            "call straight away."
        )
        sections.append("\n".join(throttle_lines))

    # Loop state -- the scratch cursors this (agent, loop) has persisted
    # (condor.runtime.state): a last-processed executor id, a cooldown deadline.
    # Written from the dashboard or an attended session; the tick only reads
    # them, since nothing in TOOL_PROFILES["tick"] can write the store. Omitted
    # when the namespace is empty rather than teaching the model about a store
    # it has no keys in.
    if loop_state:
        state_lines = [
            "[LOOP STATE — scratch values persisted for this loop; read-only this tick]"
        ]
        for key, value in sorted(loop_state.items()):
            rendered = (
                value if isinstance(value, str) else json.dumps(value, default=str)
            )
            state_lines.append(f"{key}: {_clip(rendered, MAX_STATE_VALUE_CHARS)}")
        sections.append(_clip("\n".join(state_lines), MAX_STATE_SECTION_CHARS))

    # Core skill data (pre-computed)
    for name, data_summary in core_data.items():
        sections.append(f"[CORE DATA - {name}]\n{data_summary}")

    # User memory -- what is known about the owner (preferences/profile)
    if user_memory:
        sections.append(
            "[USER MEMORY — what is known about the owner; advisory]\n"
            'Read detail with manage_memory(action="read", name="...").\n\n'
            f"{user_memory}"
        )

    # Journal -- compact memory
    if learnings:
        sections.append(
            f"[LEARNINGS — do NOT repeat these, only add genuinely new insights]\n{learnings}"
        )
    if summary:
        sections.append(f"[CURRENT STATUS]\n{summary}")
    if recent_decisions:
        sections.append(f"[RECENT DECISIONS — last 3 snapshots]\n{recent_decisions}")

    # Session canvas -- the agent's own narrative, echoed back so it can revise
    # what is now wrong. Experiments keep no canvas (they keep no journal), so
    # the engine passes nothing and the block is omitted entirely.
    if not is_experiment:
        canvas_lines = [
            "[SESSION CANVAS — your running narrative, shown to the user in the session report]",
            canvas.strip() or "(empty — write your opening thesis this tick)",
        ]
        if canvas_nudge:
            canvas_lines.append(canvas_nudge)
        sections.append("\n".join(canvas_lines))

    return "\n\n".join(sections)
