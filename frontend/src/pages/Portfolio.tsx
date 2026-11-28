import { useQuery, useQueryClient, keepPreviousData } from "@tanstack/react-query";
import {
  AlertCircle,
  ChevronDown,
  ChevronRight,
  Wallet,
  BarChart3,
  Layers,
  ArrowUpRight,
  ArrowDownRight,
} from "lucide-react";
import { useState, useEffect, useMemo, useCallback } from "react";
import { useSearchParams } from "react-router-dom";

import { ChartState } from "@/components/charts/ChartState";
import { NoServerCard } from "@/components/NoServerCard";
import { PositionsTab } from "@/components/portfolio/PositionsTab";
import { useLpPositions } from "@/hooks/useLpPositions";
import { useRates } from "@/hooks/useRates";
import { useServer } from "@/hooks/useServer";
import { useCondorWebSocket } from "@/hooks/useWebSocket";
import {
  api,
  type AgentSummary,
  type BalanceItem,
  type ConnectorBalance,
  type ExecutorPeriodSummary,
  type PortfolioHistoryPoint,
  type PortfolioHistoryResponse,
} from "@/lib/api";
import { formatCurrency, formatCurrencyPnl, formatCurrencyVolume, isExecutorActive } from "@/lib/formatters";
import { agentsQuery, EXECUTORS_REFETCH_MS, executorsQuery } from "@/lib/queryClient";
import { getThemeColors } from "@/lib/theme-colors";

// ── Formatters ──

function formatAmount(val: number) {
  if (val === 0) return "0";
  if (Math.abs(val) >= 1_000_000) return (val / 1_000_000).toFixed(2) + "M";
  if (Math.abs(val) >= 10_000) return (val / 1_000).toFixed(1) + "K";
  if (Math.abs(val) < 0.001) return val.toExponential(2);
  return val.toLocaleString("en-US", { maximumFractionDigits: 4 });
}

function formatTokenPrice(val: number, symbol = "$") {
  if (val === 0) return "-";
  if (val >= 1000) return symbol + val.toLocaleString("en-US", { maximumFractionDigits: 0 });
  if (val >= 1) return symbol + val.toFixed(2);
  if (val >= 0.01) return symbol + val.toFixed(4);
  return symbol + val.toExponential(2);
}

// ── Chart Colors ──

function getChartColors() {
  const tc = getThemeColors();
  return [
    "#d4a845", // gold
    tc.green,   // green (theme-aware)
    "#6366f1", // indigo
    tc.red,     // red (theme-aware)
    "#06b6d4", // cyan
    "#8b5cf6", // violet
    "#ec4899", // pink
    "#14b8a6", // teal
    "#f97316", // orange
    "#a78bfa", // light violet
  ];
}

// ── KPI helpers ──

const TIME_PERIODS = ["1D", "1W", "1M"] as const;

// ── Unified Dashboard Strip ──

/**
 * Whether a tile's query has an answer *for this server*.
 *
 * A tile used to read only `data`, so a failed request folded to `0 bots,
 * +$0.00` — an outage reading as an idle account — and, under
 * `keepPreviousData`, a server switch showed the previous server's counts
 * until the new ones landed (FP-10). A tile with no answer reads "—".
 */
type TileState = "ok" | "loading" | "error";

function tileState(query: { data: unknown; isError: boolean; isPlaceholderData?: boolean }): TileState {
  if (query.isPlaceholderData) return query.isError ? "error" : "loading";
  if (query.data === undefined) return query.isError ? "error" : "loading";
  // A route that reports an unreachable trading server in band (the bots page
  // does) resolves with `server_online: false` and empty lists — a failure
  // that `isError` never sees, and that would read as "0 bots".
  if (isOffline(query.data)) return "error";
  return "ok";
}

/** The in-band "the trading server did not answer" of a 200 response. */
function isOffline(data: unknown): boolean {
  return (
    typeof data === "object" &&
    data !== null &&
    (data as { server_online?: unknown }).server_online === false
  );
}

/** The details line of a tile that has nothing to report. */
const tileGap = (state: TileState, what: string) =>
  state === "error" ? `Could not load ${what}` : `Loading ${what}…`;

function KpiCell({
  label,
  mainValue,
  pnl,
  pnlTitle,
  details,
  currencySymbol,
}: {
  label: string;
  mainValue: string | number;
  pnl?: number;
  /** What the figure beside the headline measures, where "PnL" would mislead. */
  pnlTitle?: string;
  details: string;
  currencySymbol?: string;
}) {
  return (
    <div className="flex-1 bg-[var(--color-surface)] px-4 py-3 min-w-0 sm:px-5">
      <span className="text-[11px] uppercase tracking-wider font-medium text-[var(--color-text-muted)]">{label}</span>
      {/* Wraps instead of overflowing: in a narrow cell the PnL drops below the
          value rather than bleeding into the neighbouring KPI cell. */}
      <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1 mt-1">
        <span className="text-2xl font-bold tabular-nums tracking-tight leading-none whitespace-nowrap">{mainValue}</span>
        {pnl !== undefined && pnl !== null && (
          <span className="inline-flex items-center gap-0.5 text-sm tabular-nums font-semibold whitespace-nowrap"
            title={pnlTitle}
            style={{ color: pnl >= 0 ? "var(--color-green)" : "var(--color-red)" }}>
            {pnl >= 0 ? <ArrowUpRight className="h-3.5 w-3.5" /> : <ArrowDownRight className="h-3.5 w-3.5" />}
            {formatCurrencyPnl(pnl, currencySymbol || "$")}
          </span>
        )}
      </div>
      <div className="text-xs text-[var(--color-text-muted)] mt-1 truncate" title={details}>{details}</div>
    </div>
  );
}

function DashboardStrip({
  totalUsd,
  totalTokens,
  connectorCount,
  portfolioPnl,
  botCount,
  controllerCount,
  botPnl,
  botVolume,
  botConverted,
  botsState,
  activeExecutorCount,
  executorsState,
  execStats,
  execStatsFailed,
  agents,
  agentsState,
  period,
  onPeriodChange,
  convertFromUsd,
  currencySymbol,
}: {
  totalUsd: number;
  totalTokens: number;
  connectorCount: number;
  portfolioPnl: number | null;
  botCount: number;
  controllerCount: number;
  botPnl: number;
  botVolume: number;
  /** False when a controller's quote had no rate: the two sums above then hold
   *  that controller's amounts in its own currency, and the tile says so. */
  botConverted: boolean;
  botsState: TileState;
  activeExecutorCount: number;
  executorsState: TileState;
  execStats: ExecutorPeriodSummary | undefined;
  /** The period summary errored: say so, rather than "Loading…" for ever. */
  execStatsFailed: boolean;
  agents: AgentSummary[];
  agentsState: TileState;
  period: string;
  onPeriodChange: (p: string) => void;
  convertFromUsd: (val: number) => number;
  currencySymbol: string;
}) {
  const activeAgents = agents.filter((a) => a.status === "running" || a.status === "active");
  const agentPnl = agents.reduce((s, a) => s + (a.latest_session_pnl ?? 0), 0);
  const agentSessions = agents.reduce((s, a) => s + (a.session_count ?? 0), 0);

  return (
    <div className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] overflow-hidden">
      {/* Two by two on a phone, where four tiles in a row overprinted each
          other (UX review); one row from sm up. The 1px gap over the border
          colour draws the grid lines that divide-x draws in the row. */}
      <div className="grid grid-cols-2 gap-px bg-[var(--color-border)] sm:flex sm:items-stretch sm:gap-0 sm:divide-x sm:divide-[var(--color-border)]">
        <KpiCell
          label="Portfolio"
          mainValue={formatCurrency(convertFromUsd(totalUsd), currencySymbol)}
          pnl={portfolioPnl != null ? convertFromUsd(portfolioPnl) : undefined}
          // A change in *value*, not a PnL: a deposit moves it as much as a trade.
          pnlTitle={`Change in portfolio value over ${period}, deposits and withdrawals included`}
          details={`${totalTokens} assets · ${connectorCount} connector${connectorCount !== 1 ? "s" : ""}`}
          currencySymbol={currencySymbol}
        />

        <KpiCell
          label="Bots"
          mainValue={botsState === "ok" ? botCount : "—"}
          pnl={botsState === "ok" ? botPnl : undefined}
          details={
            botsState === "ok"
              ? `${controllerCount} controller${controllerCount !== 1 ? "s" : ""} · vol ${formatCurrencyVolume(botVolume, currencySymbol)}${botConverted ? "" : " ⚠"}`
              : tileGap(botsState, "bots")
          }
          currencySymbol={currencySymbol}
        />

        <KpiCell
          label="Executors"
          mainValue={executorsState === "ok" ? `${activeExecutorCount} active` : "—"}
          pnl={execStats ? convertFromUsd(execStats.pnl) : undefined}
          details={
            execStats
              ? `${execStats.count} in ${period} · vol ${formatCurrencyVolume(convertFromUsd(execStats.volume), currencySymbol)}${execStats.converted ? "" : " ⚠"}`
              : execStatsFailed
                ? `Could not load ${period}`
                : `Loading ${period}…`
          }
          currencySymbol={currencySymbol}
        />

        <KpiCell
          label="Agents"
          mainValue={agentsState === "ok" ? activeAgents.length : "—"}
          pnl={agentsState === "ok" ? convertFromUsd(agentPnl) : undefined}
          details={
            agentsState === "ok"
              ? `${agents.length} total · ${agentSessions} session${agentSessions !== 1 ? "s" : ""}`
              : tileGap(agentsState, "agents")
          }
          currencySymbol={currencySymbol}
        />

        {/* ── Period ──
            Keys and Servers used to sit under it: setup links in the middle of
            the numbers, and the top bar now says which server (and whether
            its Gateway is up). Both live in Settings. */}
        <div className="col-span-2 flex flex-col justify-center gap-1 bg-[var(--color-surface)] px-2.5 py-2 shrink-0 sm:w-[100px]">
          <div className="flex gap-0.5 rounded-md border border-[var(--color-border)] p-0.5 bg-[var(--color-bg)] w-full justify-center">
            {TIME_PERIODS.map((p) => (
              <button
                key={p}
                onClick={() => onPeriodChange(p)}
                className={`px-1.5 py-1 text-[10px] rounded font-medium transition-colors flex-1 ${
                  period === p
                    ? "bg-[var(--color-accent)] text-white shadow-sm"
                    : "text-[var(--color-text-muted)] hover:text-[var(--color-text)]"
                }`}
              >
                {p}
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}

// ── Horizontal Bar Chart ──

function TokenBarChart({
  tokens,
  title,
  totalPortfolioValue,
}: {
  tokens: { token: string; usd_value: number; connector: string }[];
  title: string;
  totalPortfolioValue: number;
}) {
  if (tokens.length === 0) return null;
  const maxVal = tokens[0]?.usd_value ?? 0;
  const chartColors = getChartColors();

  return (
    <div className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-4 h-full flex flex-col">
      <h3 className="text-sm font-medium text-[var(--color-text-muted)] mb-3">{title}</h3>
      <div className="flex flex-col gap-2.5 flex-1 justify-center">
        {tokens.map((t, i) => {
          const barPct = maxVal > 0 ? (t.usd_value / maxVal) * 100 : 0;
          const allocPct = totalPortfolioValue > 0 ? (t.usd_value / totalPortfolioValue) * 100 : 0;
          const color = chartColors[i % chartColors.length];
          return (
            <div key={`${t.connector}-${t.token}`} className="flex items-center gap-2">
              <div className="flex items-center gap-1.5 w-16 justify-end shrink-0">
                <div
                  className="h-2.5 w-2.5 rounded-sm shrink-0"
                  style={{ backgroundColor: color }}
                />
                <span className="text-xs font-medium truncate">{t.token}</span>
              </div>
              <div className="flex-1 h-5 rounded bg-[var(--color-bg)] overflow-hidden relative">
                <div
                  className="h-full rounded transition-all duration-500"
                  style={{
                    width: `${Math.max(barPct, 2)}%`,
                    backgroundColor: color,
                    opacity: 0.8,
                  }}
                />
              </div>
              <span className="text-xs tabular-nums text-[var(--color-text-muted)] shrink-0 text-right">
                {allocPct.toFixed(1)}%
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

// ── Allocation Bar ──

function AllocationBar({ pct }: { pct: number }) {
  return (
    <div className="flex items-center gap-2">
      <div className="h-1.5 w-16 overflow-hidden rounded-full bg-[var(--color-border)]">
        <div
          className="h-full rounded-full bg-[var(--color-accent)]"
          style={{ width: `${Math.min(pct, 100)}%` }}
        />
      </div>
      <span className="w-12 text-right text-xs tabular-nums text-[var(--color-text-muted)]">
        {pct < 0.1 ? "<0.1" : pct.toFixed(1)}%
      </span>
    </div>
  );
}

// ── Table Rows ──

function TokenRow({
  b,
  totalPortfolio,
  convertFromUsd,
  currencySymbol,
}: {
  b: BalanceItem;
  totalPortfolio: number;
  convertFromUsd: (val: number) => number;
  currencySymbol: string;
}) {
  const price = b.total > 0 ? b.usd_value / b.total : 0;
  const pct = totalPortfolio > 0 ? (b.usd_value / totalPortfolio) * 100 : 0;

  return (
    <tr className="border-b border-[var(--color-border)]/30 last:border-0 hover:bg-[var(--color-surface-hover)]/50">
      <td className="py-2 pl-11 pr-4">
        <span className="text-sm font-medium">{b.token}</span>
      </td>
      <td className="px-4 py-2 text-right text-sm tabular-nums">{formatAmount(b.total)}</td>
      <td className="px-4 py-2 text-right text-sm tabular-nums text-[var(--color-text-muted)]">
        {formatTokenPrice(convertFromUsd(price), currencySymbol)}
      </td>
      <td className="px-4 py-2 text-right text-sm tabular-nums font-medium">
        {formatCurrency(convertFromUsd(b.usd_value), currencySymbol)}
      </td>
      <td className="px-4 py-2">
        <AllocationBar pct={pct} />
      </td>
    </tr>
  );
}

function ConnectorRow({
  connector,
  totalPortfolio,
  convertFromUsd,
  currencySymbol,
}: {
  connector: ConnectorBalance;
  totalPortfolio: number;
  convertFromUsd: (val: number) => number;
  currencySymbol: string;
}) {
  const [expanded, setExpanded] = useState(true);
  const Chevron = expanded ? ChevronDown : ChevronRight;
  const pct = totalPortfolio > 0 ? (connector.total_usd / totalPortfolio) * 100 : 0;

  return (
    <>
      <tr
        className="cursor-pointer border-b border-[var(--color-border)] bg-[var(--color-surface)] hover:bg-[var(--color-surface-hover)]"
        onClick={() => setExpanded(!expanded)}
      >
        <td className="px-4 py-3">
          <div className="flex items-center gap-2">
            <Chevron className="h-4 w-4 text-[var(--color-text-muted)]" />
            <span className="font-semibold">{connector.connector}</span>
            <span className="text-xs text-[var(--color-text-muted)]">
              {connector.balances.length} token{connector.balances.length !== 1 ? "s" : ""}
            </span>
            {connector.note && (
              <span
                title={connector.note}
                className="rounded bg-[var(--color-surface-hover)] px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide text-[var(--color-text-muted)]"
              >
                unified
              </span>
            )}
          </div>
        </td>
        <td className="px-4 py-3" />
        <td className="px-4 py-3" />
        <td className="px-4 py-3 text-right font-semibold tabular-nums">
          {formatCurrency(convertFromUsd(connector.total_usd), currencySymbol)}
        </td>
        <td className="px-4 py-3">
          <span className="text-sm tabular-nums text-[var(--color-text-muted)]">
            {pct.toFixed(1)}%
          </span>
        </td>
      </tr>
      {expanded && connector.note && (
        <tr className="border-b border-[var(--color-border)] bg-[var(--color-surface)]">
          <td colSpan={5} className="px-4 py-2.5 pl-10 text-xs italic text-[var(--color-text-muted)]">
            {connector.note}
          </td>
        </tr>
      )}
      {expanded &&
        connector.balances.map((b) => (
          <TokenRow key={b.token} b={b} totalPortfolio={totalPortfolio} convertFromUsd={convertFromUsd} currencySymbol={currencySymbol} />
        ))}
    </>
  );
}

// ── Portfolio Evolution Chart ──

function formatAxisTime(ts: number, range: string) {
  const d = new Date(ts * 1000);
  if (range === "1D") return d.toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", hour12: false });
  if (range === "1W") return d.toLocaleDateString("en-US", { weekday: "short" });
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

function formatTooltipDate(ts: number, range: string) {
  const d = new Date(ts * 1000);
  if (range === "1D")
    return d.toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
}

function PortfolioEvolution({ server, range, convertFromUsd, currencySymbol }: { server: string; range: string; convertFromUsd: (val: number) => number; currencySymbol: string }) {
  // What the reader asked for. What is *drawn* stacked is `stacked`, below:
  // the breakdown is its own request, and until it lands the total is drawn.
  const [wantStacked, setStacked] = useState(false);
  const [hover, setHover] = useState<{ x: number; point: PortfolioHistoryPoint } | null>(null);
  const queryClient = useQueryClient();

  useEffect(() => {
    if (!server) return;
    TIME_PERIODS.forEach((r) => {
      queryClient.prefetchQuery({
        queryKey: ["portfolio-history", server, r],
        queryFn: () => api.getPortfolioHistory(server, r),
        staleTime: 60000,
      });
    });
  }, [server, queryClient]);

  const { data, isLoading, isError: historyFailed, refetch } = useQuery({
    queryKey: ["portfolio-history", server, range],
    queryFn: () => api.getPortfolioHistory(server, range),
    enabled: !!server,
    refetchInterval: 60000,
  });

  const {
    data: breakdownAnswer,
    isError: breakdownRejected,
    refetch: refetchBreakdown,
  } = useQuery({
    queryKey: ["portfolio-history-breakdown", server, range],
    queryFn: () => api.getPortfolioHistory(server, range, true),
    enabled: !!server && wantStacked,
    refetchInterval: 60000,
  });
  // The route reports an unreachable server in band (`server_online: false`
  // with no points), which resolves the query: a failure `isError` alone
  // never sees, and which would draw as an account with no history.
  const isError = historyFailed || isOffline(data);
  const breakdownFailed = breakdownRejected || isOffline(breakdownAnswer);
  const breakdownData = isOffline(breakdownAnswer) ? undefined : breakdownAnswer;
  // Stacked only once there is a breakdown to stack. Before that the stacked
  // branch had no token series and the line branch was switched off, so the
  // box was simply blank — while loading, and for good if the request failed.
  const stacked = wantStacked && !!breakdownData;

  const activeData: PortfolioHistoryResponse | undefined = stacked && breakdownData ? breakdownData : data;
  const rawPoints = activeData?.points ?? [];
  const topTokens = activeData?.top_tokens ?? [];

  // Convert all values from USDT to display currency
  const points = useMemo(() =>
    rawPoints.map(p => ({
      ...p,
      total_usd: convertFromUsd(p.total_usd),
      tokens: p.tokens ? Object.fromEntries(
        Object.entries(p.tokens).map(([k, v]) => [k, convertFromUsd(v)])
      ) : undefined,
    })),
    [rawPoints, convertFromUsd]
  );

  const W = 800;
  const H = 250;
  const PAD = { top: 20, right: 16, bottom: 30, left: 64 };
  const plotW = W - PAD.left - PAD.right;
  const plotH = H - PAD.top - PAD.bottom;

  // Memoize chart geometry so hover re-renders only rebuild the crosshair/tooltip,
  // not the scales and SVG path strings (theme-dependent colors stay outside).
  const { minTs, tsRange, toX, toY, stackedAreaPaths, linePath, areaPath, yTicks, xTicks } = useMemo(() => {
    // Compute scales
    const minTs = points.length > 0 ? points[0].timestamp : 0;
    const maxTs = points.length > 0 ? points[points.length - 1].timestamp : 1;
    const values = points.map((p) => p.total_usd);
    const minVal = stacked ? 0 : (values.length > 0 ? Math.min(...values) * 0.98 : 0);
    const maxVal = values.length > 0 ? Math.max(...values) * 1.02 : 1;
    const valRange = maxVal - minVal || 1;
    const tsRange = maxTs - minTs || 1;

    const toX = (ts: number) => PAD.left + ((ts - minTs) / tsRange) * plotW;
    const toY = (val: number) => PAD.top + plotH - ((val - minVal) / valRange) * plotH;

    // Build stacked area paths
    const stackedAreaPaths: { token: string; path: string }[] = [];
    if (stacked && topTokens.length > 0 && points.length > 1) {
      // For each point, compute cumulative bounds per token
      const tokenOrder = topTokens;
      for (let ti = 0; ti < tokenOrder.length; ti++) {
        const token = tokenOrder[ti];

        // Upper line (cumulative up to and including this token)
        const upperPoints = points.map((p) => {
          let cumUpper = 0;
          for (let j = 0; j <= ti; j++) {
            cumUpper += p.tokens?.[tokenOrder[j]] ?? 0;
          }
          return { x: toX(p.timestamp).toFixed(2), y: toY(cumUpper).toFixed(2) };
        });

        // Lower line (cumulative up to but NOT including this token)
        const lowerPoints = points.map((p) => {
          let cumLower = 0;
          for (let j = 0; j < ti; j++) {
            cumLower += p.tokens?.[tokenOrder[j]] ?? 0;
          }
          return { x: toX(p.timestamp).toFixed(2), y: toY(cumLower).toFixed(2) };
        });

        const upperPath = upperPoints.map((pt, i) => `${i === 0 ? "M" : "L"} ${pt.x} ${pt.y}`).join(" ");
        const lowerPath = [...lowerPoints].reverse().map((pt, i) => `${i === 0 ? "L" : "L"} ${pt.x} ${pt.y}`).join(" ");
        const areaPath = `${upperPath} ${lowerPath} Z`;

        stackedAreaPaths.push({ token, path: areaPath });
      }
    }

    // Build line path (normal mode)
    const linePath =
      !stacked && points.length > 1
        ? points.map((p, i) => `${i === 0 ? "M" : "L"} ${toX(p.timestamp).toFixed(2)} ${toY(p.total_usd).toFixed(2)}`).join(" ")
        : "";

    const areaPath =
      !stacked && points.length > 1
        ? linePath +
          ` L ${toX(points[points.length - 1].timestamp).toFixed(2)} ${(PAD.top + plotH).toFixed(2)}` +
          ` L ${toX(points[0].timestamp).toFixed(2)} ${(PAD.top + plotH).toFixed(2)} Z`
        : "";

    // Y-axis gridlines (5 lines)
    const yTicks = Array.from({ length: 5 }, (_, i) => minVal + (valRange * i) / 4);

    // X-axis labels (5 labels)
    const xTicks = Array.from({ length: 5 }, (_, i) => minTs + (tsRange * i) / 4);

    return { minTs, tsRange, toX, toY, stackedAreaPaths, linePath, areaPath, yTicks, xTicks };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [points, stacked, topTokens]);

  const chartColors = getChartColors();
  const stackedAreas = stackedAreaPaths.map((area, ti) => ({ ...area, color: chartColors[ti % chartColors.length] }));

  // Handle mouse move
  const handleMouseMove = (e: React.MouseEvent<SVGSVGElement>) => {
    if (points.length === 0) return;
    const svg = e.currentTarget;
    const rect = svg.getBoundingClientRect();
    const mouseX = ((e.clientX - rect.left) / rect.width) * W;
    const ts = minTs + ((mouseX - PAD.left) / plotW) * tsRange;

    let closest = points[0];
    let closestDist = Math.abs(points[0].timestamp - ts);
    for (const p of points) {
      const dist = Math.abs(p.timestamp - ts);
      if (dist < closestDist) {
        closest = p;
        closestDist = dist;
      }
    }
    setHover({ x: toX(closest.timestamp), point: closest });
  };

  // Tooltip dimensions for stacked mode
  const hoverTokens = hover?.point.tokens ?? {};
  const hoverTokenEntries = stacked && topTokens.length > 0
    ? topTokens.filter((t) => (hoverTokens[t] ?? 0) > 0).map((t) => ({ token: t, value: hoverTokens[t] ?? 0, color: chartColors[topTokens.indexOf(t) % chartColors.length] }))
    : [];
  const tooltipH = stacked && hoverTokenEntries.length > 0 ? 28 + hoverTokenEntries.length * 16 : 40;
  const tooltipW = stacked && hoverTokenEntries.length > 0 ? 150 : 108;

  return (
    <div className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-4 h-full">
      <div className="flex items-center justify-between mb-3">
        <h3 className="text-sm font-medium text-[var(--color-text-muted)]">Portfolio Evolution</h3>
        <div className="flex gap-0.5 rounded border border-[var(--color-border)] p-0.5">
          <button
            onClick={() => setStacked(false)}
            className={`p-1 rounded transition-colors ${!wantStacked ? "bg-[var(--color-accent)] text-white" : "text-[var(--color-text-muted)] hover:text-[var(--color-text)]"}`}
            title="Line chart"
          >
            <BarChart3 className="h-3.5 w-3.5" />
          </button>
          <button
            onClick={() => setStacked(true)}
            className={`p-1 rounded transition-colors ${wantStacked ? "bg-[var(--color-accent)] text-white" : "text-[var(--color-text-muted)] hover:text-[var(--color-text)]"}`}
            title="Stacked area chart"
          >
            <Layers className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {isLoading ? (
        <div className="flex items-center justify-center h-[250px] text-[var(--color-text-muted)] text-sm">
          Loading...
        </div>
      ) : isError && points.length === 0 ? (
        // A failed request is not an account with no history (FP-10).
        <ChartState
          kind="error"
          message="Could not load portfolio history"
          onRetry={() => void refetch()}
          height={250}
        />
      ) : points.length === 0 ? (
        <div className="flex items-center justify-center h-[250px] text-[var(--color-text-muted)] text-sm">
          No history data available
        </div>
      ) : (
        <>
          {wantStacked && !stacked && (
            <p data-breakdown-pending className="mb-1 text-[11px] text-[var(--color-text-muted)]">
              {breakdownFailed ? (
                <>
                  Could not load the per-token breakdown — showing the total.{" "}
                  <button onClick={() => void refetchBreakdown()} className="underline underline-offset-2 hover:no-underline">
                    Retry
                  </button>
                </>
              ) : (
                "Loading the per-token breakdown…"
              )}
            </p>
          )}
          <svg
            viewBox={`0 0 ${W} ${H}`}
            width="100%"
            className="overflow-visible"
            onMouseMove={handleMouseMove}
            onMouseLeave={() => setHover(null)}
          >
            <defs>
              <linearGradient id="areaGrad" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="var(--color-accent)" stopOpacity="0.3" />
                <stop offset="100%" stopColor="var(--color-accent)" stopOpacity="0.02" />
              </linearGradient>
            </defs>

            {/* Y gridlines + labels */}
            {yTicks.map((val, i) => (
              <g key={i}>
                <line
                  x1={PAD.left}
                  x2={W - PAD.right}
                  y1={toY(val)}
                  y2={toY(val)}
                  stroke="var(--color-border)"
                  strokeDasharray="4 4"
                  strokeWidth="0.5"
                />
                <text
                  x={PAD.left - 8}
                  y={toY(val) + 4}
                  textAnchor="end"
                  fill="var(--color-text-muted)"
                  fontSize="10"
                >
                  {formatCurrency(val, currencySymbol)}
                </text>
              </g>
            ))}

            {/* X labels */}
            {xTicks.map((ts, i) => (
              <text
                key={i}
                x={toX(ts)}
                y={H - 4}
                textAnchor="middle"
                fill="var(--color-text-muted)"
                fontSize="10"
              >
                {formatAxisTime(ts, range)}
              </text>
            ))}

            {stacked ? (
              <>
                {/* Stacked area fills (render bottom-to-top, so reverse for correct layering) */}
                {[...stackedAreas].reverse().map((area) => (
                  <path key={area.token} d={area.path} fill={area.color} opacity="0.7" />
                ))}
              </>
            ) : (
              <>
                {/* Area fill */}
                <path d={areaPath} fill="url(#areaGrad)" />
                {/* Line */}
                <path d={linePath} fill="none" stroke="var(--color-accent)" strokeWidth="2" />
              </>
            )}

            {/* Hover elements */}
            {hover && (
              <>
                <line
                  x1={hover.x}
                  x2={hover.x}
                  y1={PAD.top}
                  y2={PAD.top + plotH}
                  stroke="var(--color-text-muted)"
                  strokeDasharray="4 4"
                  strokeWidth="1"
                />
                {!stacked && (
                  <circle
                    cx={hover.x}
                    cy={toY(hover.point.total_usd)}
                    r="4"
                    fill="var(--color-accent)"
                    stroke="var(--color-surface)"
                    strokeWidth="2"
                  />
                )}
                {/* Tooltip */}
                <g transform={`translate(${hover.x < W / 2 ? hover.x + 12 : hover.x - tooltipW - 12}, ${PAD.top + 8})`}>
                  <rect
                    width={tooltipW}
                    height={tooltipH}
                    rx="4"
                    fill="var(--color-surface)"
                    stroke="var(--color-border)"
                  />
                  <text x="8" y="16" fill="var(--color-text-muted)" fontSize="10">
                    {formatTooltipDate(hover.point.timestamp, range)}
                  </text>
                  {stacked && hoverTokenEntries.length > 0 ? (
                    <>
                      {hoverTokenEntries.map((entry, i) => (
                        <g key={entry.token} transform={`translate(0, ${24 + i * 16})`}>
                          <rect x="8" y="0" width="6" height="6" rx="1" fill={entry.color} />
                          <text x="18" y="7" fill="var(--color-text)" fontSize="9">
                            {entry.token}
                          </text>
                          <text x={tooltipW - 8} y="7" fill="var(--color-text-muted)" fontSize="9" textAnchor="end">
                            {formatCurrency(entry.value, currencySymbol)}
                          </text>
                        </g>
                      ))}
                    </>
                  ) : (
                    <text x="8" y="32" fill="var(--color-text)" fontSize="12" fontWeight="bold">
                      {formatCurrency(hover.point.total_usd, currencySymbol)}
                    </text>
                  )}
                </g>
              </>
            )}

            {/* Invisible overlay for mouse events */}
            <rect
              x={PAD.left}
              y={PAD.top}
              width={plotW}
              height={plotH}
              fill="transparent"
            />
          </svg>

          {/* Legend for stacked mode */}
          {stacked && topTokens.length > 0 && (
            <div className="flex flex-wrap gap-3 mt-2 px-1">
              {topTokens.map((token, i) => (
                <div key={token} className="flex items-center gap-1.5">
                  <div
                    className="h-2.5 w-2.5 rounded-sm"
                    style={{ backgroundColor: chartColors[i % chartColors.length] }}
                  />
                  <span className="text-xs text-[var(--color-text-muted)]">{token}</span>
                </div>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}

// ── Main Portfolio Page ──

/** Assets is what you hold; Positions is what you are in. */
type PortfolioTab = "assets" | "positions";

export function Portfolio() {
  const { server } = useServer();
  const queryClient = useQueryClient();
  const [period, setPeriod] = useState<string>("1W");

  // A tab is a real address here (Bots.tsx idiom): the default clears the param
  // rather than writing it, so `/portfolio` stays the canonical URL for Assets.
  const [searchParams, setSearchParams] = useSearchParams();
  const tab: PortfolioTab = searchParams.get("tab") === "positions" ? "positions" : "assets";
  const setTab = (next: PortfolioTab) => {
    if (next === "assets") setSearchParams({}, { replace: true });
    else setSearchParams({ tab: next }, { replace: true });
  };

  const { data, isLoading, error, isPlaceholderData } = useQuery({
    queryKey: ["portfolio", server],
    queryFn: () => api.getPortfolio(server!),
    enabled: !!server,
    refetchInterval: 15000,
    placeholderData: keepPreviousData,
  });

  // One-time background refresh on mount / server change
  useEffect(() => {
    if (!server) return;
    const timer = setTimeout(() => {
      api
        .getPortfolio(server, true)
        .then((fresh) => {
          queryClient.setQueryData(["portfolio", server], fresh);
        })
        .catch(() => {}); // silent fail, cached data still shown
    }, 500);
    return () => clearTimeout(timer);
  }, [server, queryClient]);

  const botsQuery = useQuery({
    queryKey: ["bots", server],
    queryFn: () => api.getBots(server!),
    enabled: !!server,
    refetchInterval: 30000,
    placeholderData: keepPreviousData,
  });
  const bots = botsQuery.data;

  // Subscribe to the executors WS channel so the KPI strip updates live;
  // the query below shares the canonical unfiltered executors cache key
  // (prefetched by usePrefetchData, pushed by useWebSocket) with a relaxed
  // poll as fallback.
  const executorChannels = useMemo(
    () => (server ? [`executors:${server}`] : []),
    [server],
  );
  useCondorWebSocket(executorChannels, server ?? null);

  const executorsListQuery = useQuery({
    queryKey: executorsQuery(server).queryKey,
    queryFn: () => api.getExecutors(server!),
    enabled: !!server,
    refetchInterval: EXECUTORS_REFETCH_MS,
    placeholderData: keepPreviousData,
  });
  const allExecutors = executorsListQuery.data;

  // Period totals are aggregated server-side over the whole executor history:
  // the cache above is bounded to one poll page, so summing it here reported a
  // fraction of the window on any busy server (CORR-129).
  const { data: execStats, isError: execStatsFailed } = useQuery({
    queryKey: ["executors-summary", server, period],
    queryFn: () => api.getExecutorsSummary(server!, period),
    enabled: !!server,
    refetchInterval: 60000,
    // No keepPreviousData: the tile labels its own window ("12 in 1M"), so
    // carrying the previous period's totals across a switch would caption the
    // old numbers with the new period.
  });

  const agentsListQuery = useQuery(agentsQuery());
  const agents = agentsListQuery.data;

  const { data: periodHistory } = useQuery({
    queryKey: ["portfolio-history", server, period],
    queryFn: () => api.getPortfolioHistory(server!, period),
    enabled: !!server,
    refetchInterval: 60000,
  });

  // Holds — the same server-scoped cache entry the trade workspace and the pool
  // pages already invalidate after a mutation, so this observer inherits every
  // existing invalidation and adds no new cache surface. Polled slowly while
  // Assets is showing, since only the tab badge depends on it there.
  const { data: positionsData, isLoading: isLoadingHolds } = useQuery({
    queryKey: ["consolidated-positions", server],
    queryFn: () => api.getConsolidatedPositions(server!),
    enabled: !!server,
    refetchInterval: tab === "positions" ? 15_000 : 60_000,
    placeholderData: keepPreviousData,
  });
  const holds = useMemo(
    () => [
      ...(positionsData?.executor_positions ?? []),
      ...(positionsData?.bot_positions ?? []),
    ],
    [positionsData],
  );

  // Liquidity — shared with the /dex strip, and deliberately not derived from
  // the unfiltered executors cache below (see the hook).
  const { positions: lpPositions, label: lpLabel, isLoading: isLoadingLp } =
    useLpPositions(server ?? null);

  // Currency conversion for bots + executors (must be before early returns)
  const controllers = bots?.controllers ?? [];
  const executorsList = allExecutors ?? [];
  const quoteCurrencies = useMemo(() => {
    const quotes = new Set<string>(["USDT"]);
    for (const c of controllers) {
      quotes.add(c.trading_pair?.split("-")[1] || "USDT");
    }
    for (const e of executorsList) {
      quotes.add(e.trading_pair?.split("-")[1] || "USDT");
    }
    // Without these a hold on a non-USDT pair renders unconverted under the
    // display currency's symbol — the number and its label disagreeing.
    for (const pos of holds) {
      quotes.add(pos.trading_pair?.split("-")[1] || "USDT");
    }
    // The liquidity table's money is quote-denominated too (SOL on an X-SOL
    // range); without its quote here the row falls back to the quote's symbol.
    for (const pos of lpPositions) {
      quotes.add(pos.quote);
    }
    return Array.from(quotes);
  }, [controllers, executorsList, holds, lpPositions]);
  const {
    convert,
    formatValueDetailed,
    formatFeeValue,
    formatPnlValue,
    resolvedSymbol: currencySymbol,
  } = useRates(quoteCurrencies);

  // Convert a USDT-denominated value to the display currency
  const convertFromUsd = useCallback(
    (val: number) => convert(val, "USDT").value,
    [convert]
  );

  if (!server) {
    return <NoServerCard message="Select a server from the sidebar to view your portfolio." />;
  }

  if (isLoading && !data) {
    return (
      <div className="space-y-6">
        {/* Skeleton dashboard strip */}
        <div className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] px-5 py-4 flex gap-8">
          {Array.from({ length: 3 }).map((_, i) => (
            <div key={i} className="flex-1">
              <div className="h-3 w-16 rounded bg-[var(--color-border)] animate-pulse mb-2" />
              <div className="h-7 w-24 rounded bg-[var(--color-border)] animate-pulse mb-1.5" />
              <div className="h-3 w-32 rounded bg-[var(--color-border)] animate-pulse" />
            </div>
          ))}
        </div>
        {/* Skeleton chart */}
        <div className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-4">
          <div className="h-[250px] rounded bg-[var(--color-border)]/30 animate-pulse" />
        </div>
        {/* Skeleton table */}
        <div className="rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-4 space-y-3">
          {Array.from({ length: 5 }).map((_, i) => (
            <div key={i} className="h-4 rounded bg-[var(--color-border)] animate-pulse" style={{ width: `${85 - i * 10}%` }} />
          ))}
        </div>
      </div>
    );
  }

  if (error && !data) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <div className="rounded-lg border border-red-500/30 bg-[var(--color-surface)] p-8 text-center max-w-sm">
          <AlertCircle className="h-10 w-10 mx-auto mb-3 text-[var(--color-red)]" />
          <h2 className="text-lg font-semibold mb-1">Failed to Load Portfolio</h2>
          <p className="text-sm text-[var(--color-text-muted)]">
            {error instanceof Error ? error.message : "An unexpected error occurred."}
          </p>
        </div>
      </div>
    );
  }

  const totalUsd = data?.total_usd ?? 0;
  const connectors = data?.connectors ?? [];

  // The period's change in value (follows the period selector), measured
  // between the history's own two ends. NOT the live total minus the first
  // point (FP-15 tried that): the live total is deduped for unified accounts
  // (`dedupe_unified_accounts`) and history points are not, so the two are not
  // the same quantity and a Hyperliquid unified account showed a permanent
  // false loss. Both ends from one series can lag the headline by a sampling
  // interval, but they cannot disagree about what is being counted.
  const historyPoints = periodHistory?.points ?? [];
  const portfolioPnl =
    historyPoints.length >= 2
      ? historyPoints[historyPoints.length - 1].total_usd - historyPoints[0].total_usd
      : null;

  // Compute aggregate stats
  const totalTokens = connectors.reduce((s, c) => s + c.balances.length, 0);
  const botsList = bots?.bots ?? [];
  const controllerCount = controllers.length;
  const activeExecutorCount = executorsList.filter((e) => isExecutorActive(e.status)).length;

  // Convert bot PnL and volume per-controller
  // `convert` hands a value back in quote units when it has no rate (while the
  // rates load, or for a quote the server has no path for). The sum still
  // takes it — dropping a controller would be a different wrong number — and
  // the tile carries the ⚠ the Executors tile already uses (FP-01).
  let botPnl = 0;
  let botVolume = 0;
  let botConverted = true;
  for (const ctrl of controllers) {
    const quote = ctrl.trading_pair?.split("-")[1] || "USDT";
    const pnl = convert(ctrl.global_pnl_quote, quote);
    const volume = convert(ctrl.volume_traded, quote);
    botPnl += pnl.value;
    botVolume += volume.value;
    if ((!pnl.converted && ctrl.global_pnl_quote !== 0) || (!volume.converted && ctrl.volume_traded !== 0)) {
      botConverted = false;
    }
  }

  // Flatten all tokens for top holdings
  const allTokens = connectors.flatMap((c) =>
    c.balances.map((b) => ({ token: b.token, usd_value: b.usd_value, connector: c.connector })),
  );
  allTokens.sort((a, b) => b.usd_value - a.usd_value);
  const topTokens = allTokens.slice(0, 8);

  return (
    <div className={`space-y-6 transition-opacity duration-300 ${isPlaceholderData ? "opacity-60" : "opacity-100"}`}>
      {/* Dashboard Strip */}
      <DashboardStrip
        totalUsd={totalUsd}
        totalTokens={totalTokens}
        connectorCount={connectors.length}
        portfolioPnl={portfolioPnl}
        botCount={botsList.length}
        controllerCount={controllerCount}
        botPnl={botPnl}
        botVolume={botVolume}
        botConverted={botConverted}
        botsState={tileState(botsQuery)}
        activeExecutorCount={activeExecutorCount}
        executorsState={tileState(executorsListQuery)}
        execStats={execStats}
        execStatsFailed={execStatsFailed}
        agents={agents ?? []}
        agentsState={tileState(agentsListQuery)}
        period={period}
        onPeriodChange={setPeriod}
        convertFromUsd={convertFromUsd}
        currencySymbol={currencySymbol}
      />

      {/* Portfolio Evolution + Top Holdings side by side */}
      <div className="flex flex-col lg:flex-row gap-4">
        <div className={connectors.length > 0 && topTokens.length > 0 ? "lg:flex-[2] min-w-0" : "w-full"}>
          <PortfolioEvolution server={server!} range={period} convertFromUsd={convertFromUsd} currencySymbol={currencySymbol} />
        </div>
        {connectors.length > 0 && topTokens.length > 0 && (
          <div className="lg:flex-1 min-w-0">
            <TokenBarChart tokens={topTokens} title="Top Holdings" totalPortfolioValue={totalUsd} />
          </div>
        )}
      </div>

      {/* Assets | Positions — the header above describes the whole portfolio,
          so it stays above the split. */}
      <div className="flex items-center gap-1 rounded-lg border border-[var(--color-border)] bg-[var(--color-surface)] p-1 w-fit">
        {([
          { key: "assets" as const, label: "Assets", icon: Wallet, count: null },
          {
            key: "positions" as const,
            label: "Positions",
            icon: Layers,
            // A flash of `(0)` on a portfolio that has seven positions is worse
            // than a beat of no badge, so it waits for both queries.
            count: isLoadingHolds || isLoadingLp ? null : holds.length + lpPositions.length,
          },
        ]).map(({ key, label, icon: Icon, count }) => (
          <button
            key={key}
            onClick={() => setTab(key)}
            className={`flex items-center gap-2 rounded-md px-3 py-1.5 text-sm font-medium transition-colors ${
              tab === key
                ? "bg-[var(--color-bg)] text-[var(--color-text)] shadow-sm"
                : "text-[var(--color-text-muted)] hover:text-[var(--color-text)]"
            }`}
          >
            <Icon className="h-3.5 w-3.5" />
            {label}
            {count !== null && (
              <span className="text-xs text-[var(--color-text-muted)]">({count})</span>
            )}
          </button>
        ))}
      </div>

      {/* Both tabs stay mounted and the inactive one is hidden: this is a
          toggle, not a route change, and the balance table is expensive to
          rebuild. Deferring the mount buys nothing — the queries behind
          Positions run at page level anyway, for the tab badge. */}
      <div style={{ display: tab === "assets" ? undefined : "none" }}>
        {connectors.length === 0 ? (
          <div className="flex flex-col items-center gap-2 py-16 text-[var(--color-text-muted)]">
            <Wallet className="h-10 w-10" />
            <p>No balances found</p>
          </div>
        ) : (
          <div className="overflow-hidden rounded-lg border border-[var(--color-border)]">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-[var(--color-border)] bg-[var(--color-surface)]">
                  <th className="px-4 py-3 text-left text-xs font-medium uppercase tracking-wider text-[var(--color-text-muted)]">
                    Token
                  </th>
                  <th className="px-4 py-3 text-right text-xs font-medium uppercase tracking-wider text-[var(--color-text-muted)]">
                    Amount
                  </th>
                  <th className="px-4 py-3 text-right text-xs font-medium uppercase tracking-wider text-[var(--color-text-muted)]">
                    Price
                  </th>
                  <th className="px-4 py-3 text-right text-xs font-medium uppercase tracking-wider text-[var(--color-text-muted)]">
                    Value
                  </th>
                  <th className="px-4 py-3 text-xs font-medium uppercase tracking-wider text-[var(--color-text-muted)]">
                    Allocation
                  </th>
                </tr>
              </thead>
              <tbody>
                {connectors.map((c) => (
                  <ConnectorRow key={c.connector} connector={c} totalPortfolio={totalUsd} convertFromUsd={convertFromUsd} currencySymbol={currencySymbol} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div style={{ display: tab === "positions" ? undefined : "none" }}>
        <PositionsTab
          holds={holds}
          lpPositions={lpPositions}
          lpLabel={lpLabel}
          isLoading={isLoadingHolds || isLoadingLp}
          convert={convert}
          formatValue={formatValueDetailed}
          formatPnlValue={formatPnlValue}
          formatFeeValue={formatFeeValue}
        />
      </div>
    </div>
  );
}
