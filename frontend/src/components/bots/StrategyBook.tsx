import { useQuery } from "@tanstack/react-query";

import { api, type BotOrderRow, type ControllerInfo, type VenuePosition } from "@/lib/api";
import { formatCurrency } from "@/lib/formatters";

function num(value: unknown): number | null {
  const n = Number(value);
  return value === undefined || value === null || value === "" || Number.isNaN(n) ? null : n;
}

function qty(value: number): string {
  return Math.abs(value).toLocaleString(undefined, { maximumFractionDigits: 4 });
}

function px(value: number): string {
  return value.toLocaleString(undefined, { maximumFractionDigits: 2 });
}

function orderTime(ts: number): string {
  if (!ts) return "";
  const millis = ts > 1e12 ? ts : ts * 1000;
  try {
    return new Date(millis).toLocaleTimeString("en-US", {
      hour12: false,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return "";
  }
}

function sideLabel(position: VenuePosition): string {
  if (position.amount > 0) return "Long";
  if (position.amount < 0) return "Short";
  const side = position.side.toUpperCase();
  if (side === "BUY" || side === "LONG") return "Long";
  if (side === "SELL" || side === "SHORT") return "Short";
  return side || "Flat";
}

/**
 * Exchange position, margin in use, and liquidation for one live strategy.
 *
 * These sit in the PnL strip. Unrealized already lives there, so it is not
 * repeated. Quote prices stay off the strip: the chart draws them.
 */
export function PositionKpis({
  server,
  controller,
}: {
  server: string;
  controller: ControllerInfo;
}) {
  const venue = useQuery({
    queryKey: ["venue-positions", server, controller.connector],
    queryFn: () => api.getVenuePositions(server, controller.connector),
    refetchInterval: 10_000,
  });
  const position = (venue.data?.positions ?? []).find(
    (row) =>
      row.trading_pair === controller.trading_pair &&
      (!controller.connector || row.connector_name === controller.connector),
  );
  return (
    <PositionTiles
      position={position}
      leverageFallback={num(controller.config?.leverage)}
      pair={controller.trading_pair}
      loading={venue.isLoading && !venue.data}
      failed={venue.isError}
    />
  );
}

/**
 * Resting orders of one live strategy.
 *
 * They belong to the strategy, not to the owner that happens to be running it.
 */
export function StrategyBook({
  server,
  controller,
  sharedPair,
}: {
  server: string;
  controller: ControllerInfo;
  /** Another live controller on this bot trades the same connector and pair. */
  sharedPair: boolean;
}) {
  const orders = useQuery({
    queryKey: ["bot-orders", server, controller.bot_name],
    queryFn: () => api.getBotOrders(server, controller.bot_name),
    refetchInterval: 10_000,
  });

  const rows = (orders.data?.open_orders ?? []).filter(
    (order) =>
      (!controller.connector || order.connector_name === controller.connector) &&
      (!controller.trading_pair || order.trading_pair === controller.trading_pair),
  );

  return (
    <div
      data-strategy-book
      className="mb-3 rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] px-4 py-3"
    >
      <h3 className="mb-2 text-[10px] font-medium uppercase tracking-wider text-[var(--color-text-muted)]">
        Open orders{orders.data ? ` (${rows.length})` : ""}
      </h3>
        {orders.isLoading && !orders.data ? (
          <p className="text-xs text-[var(--color-text-muted)]">Reading this strategy's orders…</p>
        ) : orders.isError ? (
          <p className="text-xs text-[var(--color-red)]">Could not read this strategy's orders</p>
        ) : !orders.data?.database_present ? (
          <p className="text-xs text-[var(--color-text-muted)]">This bot has not written an order database yet</p>
        ) : rows.length === 0 ? (
          <p className="text-xs text-[var(--color-text-muted)]">No open orders</p>
        ) : (
          <>
            {sharedPair && (
              <p className="mb-1.5 text-[10px] text-[var(--color-text-muted)]">
                Shared with another strategy on this pair, so these are every resting order.
              </p>
            )}
            <OrderTable rows={rows} />
          </>
        )}
    </div>
  );
}

function PositionTiles({
  position,
  leverageFallback,
  pair,
  loading,
  failed,
}: {
  position: VenuePosition | undefined;
  leverageFallback: number | null;
  pair: string;
  loading: boolean;
  failed: boolean;
}) {
  const leverage = position?.leverage || leverageFallback;
  const mark = position?.mark_price ?? null;
  const liq = position?.liquidation_price ?? null;
  const notional = position && mark ? Math.abs(position.amount) * mark : null;
  const margin = notional !== null && leverage ? notional / leverage : null;
  const liqAway =
    position && mark && liq
      ? position.amount >= 0
        ? (mark - liq) / mark
        : (liq - mark) / mark
      : null;
  const liqHot = liqAway !== null && liqAway < 0.1;
  const long = !!position && position.amount > 0;
  const mode = position?.margin_type ? position.margin_type : null;

  const positionSub = position
    ? [sideLabel(position), leverage ? `${leverage}×` : null, mode, pair || null].filter(Boolean).join(" · ")
    : loading
      ? "Reading the exchange…"
      : failed
        ? "Could not read the exchange"
        : pair
          ? `Flat · ${pair}`
          : "Flat";

  const liqSub = liqAway !== null
    ? `${(liqAway * 100).toFixed(1)}% away`
    : mode === "cross"
      ? "Cross covers this size"
      : failed
        ? undefined
        : "No price from the exchange";

  return (
    <>
      <Tile
        label="Position"
        value={position ? qty(position.amount) : "—"}
        color={position ? (long ? "var(--color-green)" : "var(--color-red)") : undefined}
        sub={positionSub}
      />
      <Tile
        label="Margin"
        value={margin === null ? "—" : formatCurrency(margin)}
        sub={mode ? `${mode} · in use` : "in use"}
      />
      <Tile
        label="Liquidation"
        value={liq ? px(liq) : "—"}
        color={liqHot ? "var(--color-red)" : undefined}
        sub={liqSub}
        title={
          liq
            ? "Distance from the mark to the exchange liquidation price."
            : mode === "cross"
              ? "The exchange sent no liquidation price. On cross margin the wallet covers this size."
              : "The exchange did not send a liquidation price."
        }
      />
    </>
  );
}

function Tile({
  label,
  value,
  sub,
  color,
  title,
}: {
  label: string;
  value: string;
  sub?: string;
  color?: string;
  title?: string;
}) {
  return (
    <div data-kpi={label} title={title}>
      <div className="mb-0.5 text-[10px] uppercase tracking-wider text-[var(--color-text-muted)]">{label}</div>
      <div className="text-lg font-semibold tabular-nums leading-tight" style={color ? { color } : undefined}>
        {value}
      </div>
      <div className="mt-0.5 h-3.5 truncate text-[10px] tabular-nums text-[var(--color-text-muted)]" title={sub}>
        {sub ?? ""}
      </div>
    </div>
  );
}

function OrderTable({ rows }: { rows: BotOrderRow[] }) {
  return (
    <table className="w-full table-fixed text-left text-[11px]">
      <thead>
        <tr className="border-b border-[var(--color-border)]/60 text-[10px] uppercase tracking-wider text-[var(--color-text-muted)]">
          <th className="py-1.5 pr-3 font-medium">Side</th>
          <th className="py-1.5 px-3 text-right font-medium">Amount</th>
          <th className="py-1.5 px-3 text-right font-medium">Price</th>
          <th className="py-1.5 pl-3 text-right font-medium">Time</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((order) => {
          const sell = order.side === "SELL";
          return (
            <tr key={order.client_order_id} className="border-b border-[var(--color-border)]/30 last:border-0">
              <td className="py-1.5 pr-3">
                <span
                  className="rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase"
                  style={{
                    color: sell ? "var(--color-red)" : "var(--color-green)",
                    background: sell ? "rgba(239,68,68,0.1)" : "rgba(34,197,94,0.1)",
                  }}
                >
                  {order.side || "—"}
                </span>
              </td>
              <td className="py-1.5 px-3 text-right font-mono tabular-nums">{qty(order.amount)}</td>
              <td className="py-1.5 px-3 text-right font-mono tabular-nums">{px(order.price)}</td>
              <td className="py-1.5 pl-3 text-right font-mono tabular-nums text-[var(--color-text-muted)]">
                {orderTime(order.creation_timestamp)}
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
