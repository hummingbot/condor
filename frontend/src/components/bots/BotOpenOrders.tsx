import { useQuery } from "@tanstack/react-query";

import { api, type BotOrderRow } from "@/lib/api";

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

function qty(value: number): string {
  return value.toLocaleString(undefined, { maximumFractionDigits: 6 });
}

function px(value: number): string {
  return value.toLocaleString(undefined, { maximumFractionDigits: 4 });
}

function OrderTable({ rows }: { rows: BotOrderRow[] }) {
  return (
    <table className="w-full text-left text-xs">
      <thead>
        <tr className="text-[10px] uppercase tracking-wider text-[var(--color-text-muted)]">
          <th className="py-1 pr-3 font-medium">Side</th>
          <th className="py-1 pr-3 font-medium">Amount</th>
          <th className="py-1 pr-3 font-medium">Price</th>
          <th className="py-1 pr-3 font-medium">Pair</th>
          <th className="py-1 pr-3 font-medium">Exchange id</th>
          <th className="py-1 font-medium">Time</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((order) => (
          <tr key={order.client_order_id} className="border-t border-[var(--color-border)]/40">
            <td
              className={`py-1.5 pr-3 font-medium ${
                order.side === "SELL" ? "text-[var(--color-red)]" : "text-[var(--color-green)]"
              }`}
            >
              {order.side || "—"}
            </td>
            <td className="py-1.5 pr-3 font-mono tabular-nums">{qty(order.amount)}</td>
            <td className="py-1.5 pr-3 font-mono tabular-nums">{px(order.price)}</td>
            <td className="py-1.5 pr-3 text-[var(--color-text-muted)]">{order.trading_pair}</td>
            <td className="py-1.5 pr-3 font-mono text-[var(--color-text-muted)]">
              {order.exchange_order_id || "—"}
            </td>
            <td className="py-1.5 font-mono text-[var(--color-text-muted)]">
              {orderTime(order.creation_timestamp)}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/**
 * Resting orders of one live bot, read from the container's sqlite.
 *
 * The executor band and the trading-order endpoints stay empty for these:
 * the bot process never writes them into the API's order book.
 */
export function BotOpenOrders({ server, botName }: { server: string; botName: string }) {
  const { data, isLoading, isError } = useQuery({
    queryKey: ["bot-orders", server, botName],
    queryFn: () => api.getBotOrders(server, botName),
    refetchInterval: 10_000,
  });

  return (
    <div
      data-bot-orders
      className="mb-3 rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] px-4 py-3"
    >
      <h3 className="mb-2 text-[10px] font-medium uppercase tracking-wider text-[var(--color-text-muted)]">
        Open orders
        {data ? ` (${data.open_orders.length})` : ""}
      </h3>
      {isLoading && !data ? (
        <p className="text-xs text-[var(--color-text-muted)]">Reading this bot's orders…</p>
      ) : isError ? (
        <p className="text-xs text-[var(--color-red)]">Could not read this bot's orders</p>
      ) : !data?.database_present ? (
        <p className="text-xs text-[var(--color-text-muted)]">This bot has not written an order database yet</p>
      ) : data.open_orders.length === 0 ? (
        <p className="text-xs text-[var(--color-text-muted)]">No open orders</p>
      ) : (
        <OrderTable rows={data.open_orders} />
      )}
    </div>
  );
}
