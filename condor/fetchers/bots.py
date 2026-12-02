"""Fetch bot data from Hummingbot API."""

import asyncio
import logging
import time
from typing import Any, NamedTuple, Optional

from condor.asyncutil import SingleFlight

# ``_server_key`` is the package's one rule for "which server does this client
# talk to" (base_url, never id(client), whose reuse after GC would hand one
# server's answer to another); shared rather than re-derived here.
from condor.fetchers._server import _server_key
from condor.fetchers.bot_performance import fetch_latest_snapshots

logger = logging.getLogger(__name__)

# Per-call budget for one of the optional enrichment fetches below. The bots
# page renders without them (no age / config / DB perf), so a slow server
# should cost us those columns, never the whole response.
ENRICHMENT_TIMEOUT = 15.0


def extract_bots_list(result: Any) -> list[dict]:
    """Normalize the various API response formats into a list of bot dicts."""
    if result is None:
        logger.warning("Bot status API returned None")
        return []
    if isinstance(result, str):
        logger.warning(
            "Bot status API returned string (possibly HTML error page): %s",
            result[:200],
        )
        return []
    if isinstance(result, dict):
        if result.get("status") == "error":
            logger.warning(
                "Bot status API returned error: %s", result.get("message", result)
            )
            return []
        data = result.get("data", {})
        if isinstance(data, dict):
            return [
                {"bot_name": k, **v} for k, v in data.items() if isinstance(v, dict)
            ]
        elif isinstance(data, list):
            return [b for b in data if isinstance(b, dict)]
        return []
    elif isinstance(result, list):
        return [b for b in result if isinstance(b, dict)]
    logger.warning("Bot status API returned unexpected type: %s", type(result).__name__)
    return []


def _pick_value(live: dict, db: dict, key: str, default: Any = None) -> Any:
    """Merge a field preferring live, by key presence — not truthiness.

    An empty live reading (``0``, ``{}``, ``[]``) is legitimate — a freshly
    redeployed controller has closed nothing and holds no positions — so it must
    win over the DB snapshot instead of falling through to a stale value from a
    previous deploy. Only an absent key falls back to the DB.
    """
    if key in live:
        return live[key]
    return db.get(key, default)


def _pick(live: dict, db: dict, key: str, default: float = 0.0) -> float:
    """Presence-based merge of a numeric field, coerced to float."""
    val = _pick_value(live, db, key, default)
    return float(val if val is not None else default)


def build_bots_page(
    raw_status: Any,
    *,
    ctrl_configs: Optional[dict[str, dict]] = None,
    bot_runs: Optional[dict[str, str]] = None,
    latest_perf: Optional[dict[str, dict]] = None,
) -> dict:
    """Transform raw BOTS_STATUS data into a BotsPageResponse-shaped dict.

    Single source of truth for the {controllers, bots, total_pnl, total_volume}
    transform, shared by the REST route and the WS broadcast path. Both feed it
    the same enrichment, fetched once by :func:`fetch_bots_enrichment` and
    cached per server, so a WS frame carries the same config, deployed_at,
    controller_id and connector/trading_pair as the REST body.

    The kwargs still default to empty maps, but that is degradation, not a
    supported mode: with no configs a controller reports ``config={}``, an
    empty ``controller_name`` (its class is unknown), no deploy age, its raw performance key as its id, and a connector/pair guessed
    by splitting that key on underscores.

    Args:
        raw_status: Raw bot status API response (any of the shapes handled by
            ``extract_bots_list``).
        ctrl_configs: Controller configs keyed by config id / controller name.
        bot_runs: Deployed-at timestamps keyed by bot name.
        latest_perf: Latest DB performance snapshots keyed by controller_id.
    """
    ctrl_configs = ctrl_configs or {}
    bot_runs = bot_runs or {}
    latest_perf = latest_perf or {}

    bots_list = extract_bots_list(raw_status)
    controllers: list[dict] = []
    bots: list[dict] = []
    total_pnl = 0.0
    total_volume = 0.0

    for bot_data in bots_list:
        bot_name = bot_data.get("bot_name", "")
        bot_status = bot_data.get("status", "unknown")
        performance = bot_data.get("performance", {})
        error_logs = bot_data.get("error_logs", [])
        general_logs = bot_data.get("general_logs", [])
        if not isinstance(error_logs, list):
            error_logs = []
        if not isinstance(general_logs, list):
            general_logs = []

        num_controllers = 0

        if isinstance(performance, dict):
            for ctrl_name, ctrl_info in performance.items():
                if not isinstance(ctrl_info, dict):
                    continue

                num_controllers += 1
                # An absent status is unknown, never "running": the snapshot of
                # an archived instance already says ``running`` on its own
                # ([[CORR-633]]), so defaulting the missing case the same way
                # left a reader no value that means "nobody told us"
                # ([[CORR-725]]).
                ctrl_status = ctrl_info.get("status") or "unknown"

                # Get config from pre-fetched configs
                ctrl_config = ctrl_configs.get(ctrl_name, {})
                config_id = ctrl_config.get("id") or ctrl_config.get(
                    "controller_id", ctrl_name
                )

                # Use latest DB performance if available, fallback to live bot status
                db_snap = latest_perf.get(config_id) or latest_perf.get(ctrl_name)
                if db_snap:
                    db_perf = db_snap.get("performance", db_snap)
                    if not isinstance(db_perf, dict):
                        db_perf = {}
                else:
                    db_perf = {}

                # Live performance from bot status (always available)
                live_perf = ctrl_info.get("performance", {})
                if not isinstance(live_perf, dict):
                    live_perf = {}

                # Merge: prefer live data for real-time fields, DB for historical consistency
                realized = _pick(live_perf, db_perf, "realized_pnl_quote")
                unrealized = _pick(live_perf, db_perf, "unrealized_pnl_quote")
                global_pnl = realized + unrealized
                global_pnl_pct = _pick(live_perf, db_perf, "global_pnl_pct")
                volume = _pick(live_perf, db_perf, "volume_traded")
                close_types = _pick_value(live_perf, db_perf, "close_type_counts", {})
                if not isinstance(close_types, dict):
                    close_types = {}
                positions = _pick_value(live_perf, db_perf, "positions_summary", [])
                if not isinstance(positions, list):
                    positions = []
                custom_info = ctrl_info.get("custom_info", {})
                if not isinstance(custom_info, dict):
                    custom_info = {}

                # Primary: config dict (correct keys)
                connector = ctrl_config.get("connector_name", "")
                trading_pair = ctrl_config.get("trading_pair", "")

                # Fallback: try DB snapshot, then parse from controller name
                if not connector:
                    connector = db_perf.get(
                        "connector", db_perf.get("connector_name", "")
                    )
                if not trading_pair:
                    trading_pair = db_perf.get("trading_pair", "")

                if not connector or not trading_pair:
                    parts = ctrl_name.split("_")
                    for i, part in enumerate(parts):
                        if "-" in part and part[0].isupper():
                            if not trading_pair:
                                trading_pair = part
                            if not connector and i > 0:
                                connector = "_".join(parts[:i])
                            break

                total_pnl += global_pnl
                total_volume += volume

                display_id = config_id or ctrl_name

                controllers.append(
                    {
                        # The class, and only the config knows it. Never the id
                        # in its place: the dashboard groups and filters by this
                        # field, so a degraded frame would turn every controller
                        # into a "type" of its own until the next good one.
                        "controller_name": ctrl_config.get("controller_name", ""),
                        "controller_id": display_id,
                        "bot_name": bot_name,
                        "status": ctrl_status,
                        "connector": connector,
                        "trading_pair": trading_pair,
                        "realized_pnl_quote": realized,
                        "unrealized_pnl_quote": unrealized,
                        "global_pnl_quote": global_pnl,
                        "global_pnl_pct": global_pnl_pct,
                        "volume_traded": volume,
                        "close_type_counts": close_types,
                        "positions_summary": positions,
                        "deployed_at": bot_runs.get(bot_name),
                        "config": ctrl_config,
                        "custom_info": custom_info,
                    }
                )

        # The shape GitHub #272 cost a race entry on: the container is up and
        # the orchestrator still says ``running``, but the performance object
        # came back empty, so the controller loop above never iterated and
        # nothing is actually trading. Flagged once here instead of being
        # re-derived from two fields by every reader ([[CORR-725]]).
        running_without_controllers = (
            num_controllers == 0 and str(bot_status).lower() == "running"
        )

        bots.append(
            {
                "bot_name": bot_name,
                "status": bot_status,
                "num_controllers": num_controllers,
                "running_without_controllers": running_without_controllers,
                "error_count": len(error_logs),
                "deployed_at": bot_runs.get(bot_name),
                "error_logs": error_logs[-100:],
                "general_logs": general_logs[-100:],
            }
        )

    return {
        "controllers": controllers,
        "bots": bots,
        "total_pnl": total_pnl,
        "total_volume": total_volume,
        "server_online": True,
    }


async def fetch_bots_status(client, **_kw):
    """Fetch active bots status."""
    return await client.bot_orchestration.get_active_bots_status()


async def fetch_bot_runs(client, **_kw):
    """Fetch bot run history."""
    return await client.bot_orchestration.get_bot_runs()


# ── Bots-page enrichment ──


class BotsEnrichment(NamedTuple):
    """The three optional inputs :func:`build_bots_page` enriches its output with."""

    #: Controller configs keyed by config id *and* controller name.
    ctrl_configs: dict[str, dict]
    #: Deployed-at timestamps keyed by bot name.
    bot_runs: dict[str, str]
    #: Latest DB performance snapshots keyed by controller id.
    latest_perf: dict[str, dict]

    @classmethod
    def empty(cls) -> "BotsEnrichment":
        """A fresh, empty enrichment — what a caller falls back to on failure."""
        return cls({}, {}, {})


def _collect_bot_runs(result: Any, runs: dict[str, str]) -> None:
    """Merge a bot-runs API response into ``runs`` (bot_name -> deployed_at)."""
    if not isinstance(result, dict):
        return
    runs_data = result.get("data", result)
    if isinstance(runs_data, dict):
        for bot_name, run_info in runs_data.items():
            if isinstance(run_info, dict):
                deployed = run_info.get("deployed_at") or run_info.get("created_at")
                if deployed:
                    runs[bot_name] = str(deployed)
            elif isinstance(run_info, str):
                runs[bot_name] = run_info
    elif isinstance(runs_data, list):
        for run in runs_data:
            if isinstance(run, dict):
                bn = run.get("bot_name", "")
                deployed = run.get("deployed_at") or run.get("created_at")
                if bn and deployed:
                    runs[bn] = str(deployed)


async def _with_enrichment_timeout(coro, label: str, default: Any) -> Any:
    """Cap one enrichment call so a slow server degrades instead of hanging.

    Each fetcher gets its own budget: one slow endpoint must not cost us the
    other two.
    """
    try:
        return await asyncio.wait_for(coro, timeout=ENRICHMENT_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning(
            "Bots enrichment '%s' timed out after %.0fs", label, ENRICHMENT_TIMEOUT
        )
        return default


# ── Controller-config cache (PERF-578) ──
#
# One entry per (server, bot) — never per batch: the fan-out below is re-run
# whenever the fleet changes, and a batch key would make a single newly deployed
# bot invalidate every other bot's configs (PERF-600).
#
# A bot's controller configs are near-static — they change only when someone
# edits a config — while this fan-out runs on every BOTS_ENRICHMENT refresh (SDS
# polls it every 30s per server), costing one upstream request per bot each
# time. The TTL is the real freshness bound rather than the invalidation below,
# because the same configs are also mutated from Telegram (handlers/bots/menu.py)
# and MCP (mcp_servers/hummingbot_api/tools/bot_management.py), which cannot call
# in here; 60s matches the ttl ServerDataService already applies to the whole
# enrichment, so the read path is no staler than it already was, and it halves
# the request volume of a 30s poll. Stamped at insert, after the await, so a
# round-trip slower than the TTL cannot write an already-stale entry (CORR-584).
#
# The fan-out itself is deliberately unbounded, as it was before: it is one
# gather of small GETs already capped by ENRICHMENT_TIMEOUT, and bounding it
# would serialise the *cold* path — the one case where the page has nothing to
# render — to save requests the cache now removes anyway.
_CTRL_CONFIGS_TTL = 60.0
_ctrl_configs_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_ctrl_configs_inflight = SingleFlight()


def clear_ctrl_configs_cache() -> None:
    """Drop every cached bot controller-config list (tests, reconfiguration)."""
    _ctrl_configs_cache.clear()
    _ctrl_configs_inflight.clear()


def invalidate_ctrl_configs(client, bot_name: Optional[str] = None) -> None:
    """Forget cached controller configs for one bot, or for the whole server.

    Called by the routes that edit a controller config so an edit made in the
    UI shows up on the next bots page instead of after the TTL. ``bot_name`` is
    optional because a *saved* config is edited by id, with no bot attached: the
    server's entries are dropped wholesale in that case.
    """
    server = _server_key(client)
    if not server:
        return
    for key in [
        k
        for k in _ctrl_configs_cache
        if k[0] == server and (bot_name is None or k[1] == bot_name)
    ]:
        _ctrl_configs_cache.pop(key, None)


async def _fetch_one_bot_configs(client, bot_name: str) -> list[dict]:
    """The raw upstream call for one bot's controller configs."""
    configs = await client.controllers.get_bot_controller_configs(bot_name)
    if not isinstance(configs, list):
        return []
    return [cfg for cfg in configs if isinstance(cfg, dict)]


async def _get_bot_configs(client, bot_name: str) -> list[dict]:
    """One bot's controller configs, TTL-cached per server and coalesced.

    A call that raises propagates and is never cached: the next caller retries.
    A client with no ``base_url`` (test doubles) cannot be told apart from any
    other server's, so it is not cached at all. The returned list is shared
    between callers and must be treated as read-only.
    """
    server = _server_key(client)
    if not server:
        return await _fetch_one_bot_configs(client, bot_name)

    key = (server, bot_name)
    entry = _ctrl_configs_cache.get(key)
    if entry is not None and time.monotonic() - entry[0] <= _CTRL_CONFIGS_TTL:
        return entry[1]

    configs = await _ctrl_configs_inflight.run(
        key, lambda: _fetch_one_bot_configs(client, bot_name)
    )
    _ctrl_configs_cache[key] = (time.monotonic(), configs)
    return configs


def _prune_ctrl_configs(server: str, live: set[str]) -> None:
    """Forget cached configs for bots that have left the fleet."""
    for key in [k for k in _ctrl_configs_cache if k[0] == server and k[1] not in live]:
        _ctrl_configs_cache.pop(key, None)


def _index_ctrl_configs(configs_map: dict[str, dict], configs: list[dict]) -> None:
    for cfg in configs:
        cid = cfg.get("id") or cfg.get("controller_id", "")
        if cid:
            configs_map[cid] = cfg
        cname = cfg.get("controller_name", "")
        if cname and cname != cid:
            configs_map[cname] = cfg


def _last_known_ctrl_configs(client, bot_names: list[str]) -> dict[str, dict]:
    """The configs we last fetched for these bots, however old.

    What a failed or timed-out refresh answers with instead of nothing. A
    config is near-static, so the last good copy is almost always still right,
    while an empty map strips every controller of its class, pair and deploy
    config for as long as the SDS caches the degraded enrichment. Expired
    entries are only ever overwritten or pruned, never dropped on expiry, so
    they are still here; an invalidated bot has none and stays degraded.
    """
    configs_map: dict[str, dict] = {}
    server = _server_key(client)
    if not server:
        return configs_map
    for bn in bot_names:
        entry = _ctrl_configs_cache.get((server, bn))
        if entry is not None:
            _index_ctrl_configs(configs_map, entry[1])
    return configs_map


async def _fetch_ctrl_configs(client, bot_names: list[str]) -> dict[str, dict]:
    """Controller configs for the given bots, keyed by config id and by name."""
    configs_map: dict[str, dict] = {}
    if not bot_names:
        return configs_map

    async def _get_one(bn: str):
        try:
            configs = await _get_bot_configs(client, bn)
        except Exception:
            configs = []
            configs_map.update(_last_known_ctrl_configs(client, [bn]))
        _index_ctrl_configs(configs_map, configs)

    await asyncio.gather(*[_get_one(bn) for bn in bot_names])
    _prune_ctrl_configs(_server_key(client), set(bot_names))
    return configs_map


async def _fetch_deployed_runs(client, bot_names: list[str]) -> dict[str, str]:
    """Deployed-at timestamps keyed by bot name, for the Age column.

    Filtered to DEPLOYED on purpose: the unfiltered listing (:func:`fetch_bot_runs`)
    also returns ARCHIVED runs, each carrying a multi-KB ``final_status`` blob.
    On a remote server that is a multi-MB, multi-minute response that stalls the
    whole page (brigado: 4.5 MB / 274s unfiltered vs 121 KB / 5s filtered),
    leaving every bot without an age.
    """
    runs: dict[str, str] = {}
    try:
        _collect_bot_runs(
            await client.bot_orchestration.get_bot_runs(deployment_status="DEPLOYED"),
            runs,
        )
    except Exception:
        logger.debug("Bot runs not available")

    # Any active bot the filtered listing missed gets a targeted lookup
    # (~1 KB each) rather than falling back to the unfiltered listing.
    missing = [bn for bn in bot_names if bn not in runs]
    if missing:

        async def _get_one_run(bn: str):
            try:
                _collect_bot_runs(
                    await client.bot_orchestration.get_bot_runs(bot_name=bn, limit=1),
                    runs,
                )
            except Exception:
                pass

        await asyncio.gather(*[_get_one_run(bn) for bn in missing])
    return runs


async def _fetch_latest_perf(client) -> dict[str, dict]:
    """Latest controller performance snapshots from the DB, keyed by controller id.

    Read through the shared whole-server cache: this runs on every 30s bots poll
    of every open tab, against the same payload the ``/controller-performance``
    routes and the WS poller ask for. The join is safe under the enrichment
    ``wait_for`` because the shared fetch is shielded — a timeout here abandons
    this caller, never the round-trip the other waiters are on.
    """
    perf_map: dict[str, dict] = {}
    try:
        for snap in await fetch_latest_snapshots(client):
            cid = snap.get("controller_id", "")
            if cid:
                perf_map[cid] = snap
    except Exception:
        logger.debug("Latest controller performance not available")
    return perf_map


async def fetch_bots_enrichment(
    client, bots_list: Optional[list[dict]] = None, **_kw
) -> BotsEnrichment:
    """Fetch the three enrichment maps :func:`build_bots_page` takes.

    Fetched as one unit so both delivery paths can share a single cached answer:
    the REST route and every WS ``bots:<server>`` frame read it through
    ServerDataService, instead of the REST route enriching and the WS path
    shipping a stripped page the client has to repair.

    ``bots_list`` names the bots to enrich. It is optional because the
    ServerDataService fetch is handed only a client: with no list, the active
    bots are looked up first. The three calls run concurrently, each under its
    own :data:`ENRICHMENT_TIMEOUT`, and every failure degrades to an empty map.
    """
    if bots_list is None:
        try:
            bots_list = extract_bots_list(await fetch_bots_status(client))
        except Exception as e:
            logger.debug("Bot status not available for enrichment: %s", e)
            bots_list = []

    bot_names = [bn for b in bots_list if (bn := b.get("bot_name", ""))]

    ctrl_configs, bot_runs, latest_perf = await asyncio.gather(
        _with_enrichment_timeout(
            _fetch_ctrl_configs(client, bot_names), "controller configs", None
        ),
        _with_enrichment_timeout(
            _fetch_deployed_runs(client, bot_names), "bot runs", {}
        ),
        _with_enrichment_timeout(_fetch_latest_perf(client), "latest performance", {}),
    )
    if ctrl_configs is None:
        ctrl_configs = _last_known_ctrl_configs(client, bot_names)
    return BotsEnrichment(ctrl_configs, bot_runs, latest_perf)
