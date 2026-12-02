from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, Query

from condor.fetchers.market_data import fetch_current_price
from condor.fetchers.positions import fetch_positions
from condor.web.routes._errors import server_client, upstream_error
from condor.server_data_service import ServerDataType, get_server_data_service
from condor.web.auth import require_server_access
from condor.web.models import WebUser
from config_manager import get_config_manager

logger = logging.getLogger(__name__)

router = APIRouter(tags=["positions"])


@router.get("/servers/{name}/venue-positions")
async def get_venue_positions(
    name: str,
    connector: str = Query(""),
    user: WebUser = Depends(require_server_access),
):
    """Open positions as the exchange reports them.

    Distinct from ``/positions``, which reads the controller's own
    ``positions_summary``. That summary can be a zero row while the account
    still holds the fills. Liquidation price and mark travel with this one.
    """
    cm = get_config_manager()
    client = await server_client(cm, name)
    try:
        rows = await fetch_positions(
            client,
            connector_name=connector or None,
            strict=True,
        )
    except Exception as exc:
        raise upstream_error("Failed to fetch venue positions", exc)
    if connector:
        rows = [row for row in rows if row.get("connector_name") == connector]
    return {"positions": rows}


def _normalize_position(pos: dict, source: str, source_name: str) -> dict:
    """Normalize a position dict to a common shape with source info."""
    amount = pos.get("net_amount_base") or pos.get("amount") or 0
    entry_price = pos.get("buy_breakeven_price") or pos.get("entry_price") or 0
    try:
        notional_value = abs(float(amount)) * float(entry_price)
    except (ValueError, TypeError):
        notional_value = 0
    # Which executors this row aggregates. The only attribution the API gives a
    # held position: a position has no pool of its own, but an LP executor
    # records the pool it opened in, so the pool workspace can tell a hold that
    # belongs to the pool on screen from one held in another pool of the same
    # pair on the same chain.
    executor_ids = pos.get("executor_ids") or []
    if not isinstance(executor_ids, list):
        executor_ids = []
    return {
        "connector_name": pos.get("connector_name") or pos.get("connector") or "",
        "trading_pair": pos.get("trading_pair") or "",
        "position_side": pos.get("position_side") or pos.get("side") or "",
        "amount": amount,
        "entry_price": entry_price,
        "notional_value": notional_value,
        "current_price": pos.get("current_price") or 0,
        "unrealized_pnl": pos.get("unrealized_pnl_quote")
        or pos.get("unrealized_pnl")
        or 0,
        "leverage": pos.get("leverage") or 1,
        "controller_id": pos.get("controller_id") or "",
        "realized_pnl": pos.get("realized_pnl_quote") or 0,
        "cum_fees": pos.get("cum_fees_quote") or 0,
        "executor_count": pos.get("executor_count") or 0,
        "executor_ids": [str(i) for i in executor_ids],
        "source": source,
        "source_name": source_name,
    }


@router.get("/servers/{name}/positions")
async def get_consolidated_positions(
    name: str,
    user: WebUser = Depends(require_server_access),
):
    cm = get_config_manager()

    # Fetch executor positions and bot data in parallel
    async def fetch_executor_positions():
        try:
            client = await cm.get_client(name)
            result = await client.executors.get_positions_summary()
            if isinstance(result, dict):
                positions = result.get("positions", [])
                if not isinstance(positions, list):
                    positions = [positions] if positions else []
            elif isinstance(result, list):
                positions = result
            else:
                positions = []
            return positions
        except Exception as e:
            logger.warning("Failed to fetch executor positions from '%s': %s", name, e)
            return []

    async def fetch_bot_positions():
        try:
            result = await get_server_data_service().get_or_fetch(
                name, ServerDataType.BOTS_STATUS
            )
            if result is None:
                return []

            positions = []
            bots_list = []
            if isinstance(result, dict):
                data = result.get("data", {})
                if isinstance(data, dict):
                    bots_list = [
                        {"bot_name": k, **v}
                        for k, v in data.items()
                        if isinstance(v, dict)
                    ]
                elif isinstance(data, list):
                    bots_list = [b for b in data if isinstance(b, dict)]
            elif isinstance(result, list):
                bots_list = [b for b in result if isinstance(b, dict)]

            for bot_data in bots_list:
                bot_name = bot_data.get("bot_name", "")
                performance = bot_data.get("performance", {})
                if not isinstance(performance, dict):
                    continue
                for ctrl_name, ctrl_info in performance.items():
                    if not isinstance(ctrl_info, dict):
                        continue
                    ctrl_perf = ctrl_info.get("performance", {})
                    if not isinstance(ctrl_perf, dict):
                        continue
                    pos_summary = ctrl_perf.get("positions_summary", [])
                    if not isinstance(pos_summary, list):
                        continue
                    for pos in pos_summary:
                        if isinstance(pos, dict):
                            positions.append((pos, f"{bot_name}/{ctrl_name}"))
            return positions
        except Exception as e:
            logger.warning("Failed to fetch bot positions from '%s': %s", name, e)
            return []

    exec_raw, bot_raw = await asyncio.gather(
        fetch_executor_positions(),
        fetch_bot_positions(),
    )

    executor_positions = [
        _normalize_position(pos, "executor", "Executor")
        for pos in exec_raw
        if isinstance(pos, dict)
    ]

    bot_positions = [
        _normalize_position(pos, "bot", source_name) for pos, source_name in bot_raw
    ]

    # Enrich positions missing current_price (the positions_summary endpoint doesn't provide it)
    all_positions = executor_positions + bot_positions
    pairs_needing_price = {}
    for pos in all_positions:
        if pos["current_price"] == 0 and pos["connector_name"] and pos["trading_pair"]:
            key = (pos["connector_name"], pos["trading_pair"])
            pairs_needing_price[key] = None

    if pairs_needing_price:
        try:
            client = await cm.get_client(name)
            price_tasks = [
                fetch_current_price(client, conn, pair)
                for conn, pair in pairs_needing_price
            ]
            results = await asyncio.gather(*price_tasks, return_exceptions=True)
            for (conn, pair), price in zip(pairs_needing_price, results):
                if isinstance(price, (int, float)) and price:
                    pairs_needing_price[(conn, pair)] = float(price)

            for pos in all_positions:
                if pos["current_price"] == 0:
                    key = (pos["connector_name"], pos["trading_pair"])
                    price = pairs_needing_price.get(key)
                    if price:
                        pos["current_price"] = price
        except Exception as e:
            logger.warning("Failed to enrich positions with current prices: %s", e)

    return {
        "executor_positions": executor_positions,
        "bot_positions": bot_positions,
    }
