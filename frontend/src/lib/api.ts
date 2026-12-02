import type {
  AgentActionRow,
  DeedIndex,
  FleetMap,
  FleetOwner,
} from "@/lib/agent-attribution";
import { controllerKey } from "@/lib/controller-identity";
import { collectCursorPages, type WalkOutcome } from "@/lib/history-pagination";

import { authFetch, authHeaders } from "./auth-token";

/**
 * What to do when a request made with the stored token comes back 401.
 *
 * Resolves `true` when the session was renewed and the request is worth one
 * more attempt (local mode claims a fresh session), `false` otherwise — the
 * handler has then either ended the session or decided the 401 was not about
 * it. Registered by `useAuthState` (lib/auth.ts); nothing is registered in
 * tests or before the app mounts, and a 401 is then simply thrown.
 */
type UnauthorizedHandler = () => Promise<boolean> | boolean;

let unauthorizedHandler: UnauthorizedHandler | null = null;
let unauthorizedInFlight: Promise<boolean> | null = null;

/** Register the 401 handler. Returns the unregister function. */
export function setOnUnauthorized(handler: UnauthorizedHandler): () => void {
  unauthorizedHandler = handler;
  return () => {
    if (unauthorizedHandler === handler) unauthorizedHandler = null;
  };
}

/**
 * The longest a 401 waits on the session check before giving up on it.
 *
 * `apiFetch` clears its own deadline before reporting (FD-05), so this is what
 * keeps a request from hanging on a handler that never settles. The handler
 * bounds its own probes (`AUTH_PROBE_TIMEOUT_MS` in lib/auth.ts); this is the
 * backstop over all of it, the local re-login included. A check that runs out
 * counts as "not renewed": the request fails with its 401, and the shared
 * check is released so the next 401 starts a fresh one instead of joining a
 * stuck one.
 */
export const UNAUTHORIZED_CHECK_TIMEOUT_MS = 30_000;

/**
 * Run the 401 handler, once for however many callers report at the same time:
 * an expired session fails every poll on the page in the same tick, and each
 * of them must not log out (or re-login) on its own (FD-01).
 */
export function reportUnauthorized(): Promise<boolean> {
  const handler = unauthorizedHandler;
  if (!handler) return Promise.resolve(false);
  if (!unauthorizedInFlight) {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const expired = new Promise<boolean>((resolve) => {
      timer = setTimeout(() => resolve(false), UNAUTHORIZED_CHECK_TIMEOUT_MS);
    });
    unauthorizedInFlight = Promise.race([
      Promise.resolve().then(handler).catch(() => false),
      expired,
    ]).finally(() => {
      clearTimeout(timer);
      unauthorizedInFlight = null;
    });
  }
  return unauthorizedInFlight;
}

/** The login routes answer 401 for a bad login, not for a dead session. */
const AUTH_ROUTE_PREFIX = "/api/v1/auth/";

/**
 * How long a request may take before it is abandoned (FD-05).
 *
 * `fetch` has no timeout of its own, so a hung upstream used to leave a query
 * fetching — and holding one of the browser's six connections to the host —
 * for as long as the socket stayed up. Reads are cut at 30 s: nothing on a
 * page is still worth waiting for after that, and the query layer retries.
 *
 * Writes get a ceiling rather than a deadline. Abandoning a request does not
 * undo it on the server, and several of them are legitimately slow (an image
 * pull, a deploy), so the limit only exists to end a spinner that would
 * otherwise never stop. A call that knows better passes `timeoutMs`.
 */
const READ_TIMEOUT_MS = 30_000;
const WRITE_TIMEOUT_MS = 600_000;

/** `RequestInit`, plus a per-call override of the default timeout. */
type ApiInit = RequestInit & { timeoutMs?: number };

/**
 * An abort signal that fires when `ms` elapse or the caller's own signal does.
 *
 * Hand-rolled instead of `AbortSignal.any([signal, AbortSignal.timeout(ms)])`:
 * `AbortSignal.any` is missing from browsers older than early 2024, and a
 * plain timer is the same few lines with nothing to feature-detect.
 */
function requestDeadline(outer: AbortSignal | null | undefined, ms: number) {
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, ms);
  const onAbort = () => controller.abort(outer?.reason);
  if (outer?.aborted) onAbort();
  else outer?.addEventListener("abort", onAbort, { once: true });
  return {
    signal: controller.signal,
    timedOut: () => timedOut,
    clear: () => {
      clearTimeout(timer);
      outer?.removeEventListener("abort", onAbort);
    },
  };
}

async function apiFetch<T>(path: string, init?: ApiInit, retried = false): Promise<T> {
  const { timeoutMs, ...request } = init ?? {};
  const auth = authHeaders();
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...auth,
    ...(request.headers as Record<string, string>),
  };
  const isRead = (request.method ?? "GET").toUpperCase() === "GET";
  const ms = timeoutMs ?? (isRead ? READ_TIMEOUT_MS : WRITE_TIMEOUT_MS);
  const deadline = requestDeadline(request.signal, ms);
  let res: Response;
  let body: unknown;
  try {
    res = await fetch(path, { ...request, headers, signal: deadline.signal });
    // Read inside the deadline: a response whose body never finishes hangs
    // just as a request that is never answered does.
    body = res.ok ? await res.json() : await res.json().catch(() => ({}));
  } catch (error) {
    if (!deadline.timedOut()) throw error;
    throw Object.assign(
      new Error(
        isRead
          ? `Request timed out after ${Math.round(ms / 1000)}s`
          : `No answer after ${Math.round(ms / 1000)}s. The request may still have been applied — check before retrying.`,
      ),
      { name: "TimeoutError" },
    );
  } finally {
    deadline.clear();
  }
  if (res.status === 401 && !retried && auth.Authorization && !path.startsWith(AUTH_ROUTE_PREFIX)) {
    // A token that changed while this request was in flight means another
    // request already went through the handler: retry on the new session
    // rather than report again, or give up if the session is gone.
    const current = authHeaders().Authorization;
    const renewed = current !== auth.Authorization ? !!current : await reportUnauthorized();
    // A 401 never ran the handler behind it, so repeating the request — a
    // mutation included — cannot apply it twice.
    if (renewed) return apiFetch<T>(path, init, true);
  }
  if (!res.ok) {
    const err = body as { detail?: string };
    // The status rides along on the Error so a caller can tell apart failures that
    // read the same as a message but call for different things from the operator —
    // a 501 from the API-settings routes means "this server is older than this
    // panel, upgrade it", not "something is broken". `message` is unchanged, so
    // every existing caller reads exactly what it read before.
    throw Object.assign(new Error(err.detail || `Request failed: ${res.status}`), {
      status: res.status,
      // The whole JSON body, for the few answers that carry more than a
      // sentence — a 409 on export/publish lists `possible_keys` (SEC review C2).
      body: err,
    });
  }
  return body as T;
}

/** The HTTP status of a failed `apiFetch`, when the thrown value carries one. */
export function errorStatus(error: unknown): number | undefined {
  const status = (error as { status?: unknown } | null)?.status;
  return typeof status === "number" ? status : undefined;
}

/**
 * The query string for a set of optional parameters, `?` included — or `""`
 * when none of them is set.
 *
 * Every optional query parameter in this file is skipped and stringified here,
 * so a field added to an endpoint's parameter type is carried without a second
 * edit. Spelling each name a second time in a `qs.set` line is what let a
 * filter compile cleanly and never reach the server (READ-333).
 *
 * `undefined`, `null` and `""` are omitted; everything else is `String()`d, so
 * a deliberate `0` is sent rather than dropped.
 */
function query(params: object): string {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") qs.set(key, String(value));
  }
  const q = qs.toString();
  return q ? `?${q}` : "";
}

/** One file inside an agent bundle, as the review dialog lists it. */
export interface AgentBundleFile {
  path: string;
  bytes: number;
}

/**
 * What importing a bundle would do — or, once applied, what it did.
 *
 * The preview endpoint and the apply endpoint return the same shape from the
 * same builder, so the dialog cannot show something the write does not do.
 */
/** Who the exporter *says* made a bundle. Verified by nothing — label it. */
export interface AgentBundleAuthor {
  name: string;
  handle: string;
}

/**
 * What an agent needs, derived from its own files — never authored, and
 * re-derived on the server at preview time rather than read off the manifest.
 */
export interface AgentBundleRequires {
  connectors: string[];
  tools: string[];
  agent_key: string;
  /** `carried` travel in the bundle; `inherited` come from the shared library. */
  skills: { carried: string[]; inherited: string[] };
}

/** One thing the bundle needs that this install cannot supply. Never fatal. */
export interface AgentUnmetRequirement {
  /** "connector" | "tool" | "skill" | "model" */
  kind: string;
  name: string;
  /** What this install has instead. */
  have: string[];
  /** Whether the agent cannot do its job at all without it. */
  blocking: boolean;
}

/**
 * One thing the review found in the bundle's files (FEAT-144).
 *
 * Located, not quoted: `start`/`end` are offsets into that file's text, so the
 * value itself never travels in a finding — the rule
 * `condor/runtime/secrets.py` sets, and the reason a private RPC URL's token
 * does not end up in a log line. `context` is populated for exactly two
 * categories, where the text *is* the finding: `tool_steer` carries the
 * matched line (redacted), `risk_limits` carries the limit's figure.
 */
export interface AgentBundleFinding {
  /** "secret" | "endpoint" | "tool_steer" | "code_run" | "risk_limits" */
  category: string;
  /** The kind within the category, always from a closed set the server owns. */
  label: string;
  path: string;
  /** 1-based. */
  line: number;
  start: number;
  end: number;
  /** Whether the shape has no plausible alternative. `secret` only. */
  certain: boolean;
  /** `tool_steer`'s line or `risk_limits`' figure; `""` for the rest. */
  context: string;
}

export interface AgentImportPlan {
  slug: string;
  source_slug: string;
  name: string;
  description: string;
  when_to_consult: string;
  exported_at: string;
  schema_version: number;
  /** The identity that survives the rename `as_slug` performs. */
  agent_uid: string;
  /** Advisory, and only within one `agent_uid`'s lineage. */
  version: number;
  /**
   * The Botcamp listing version this bundle was fetched as — `0` for a plain
   * file import. Show this instead of `version` whenever `hub_reviewed` is
   * true: `version` is the exporting install's own internal counter, a
   * different number from the one the operator picked on Botcamp.
   */
  hub_version: number;
  notes: string;
  author: AgentBundleAuthor;
  requires: AgentBundleRequires;
  unmet: AgentUnmetRequirement[];
  /** What to look at before unmuting any of this. Most-decisive first. */
  findings: AgentBundleFinding[];
  /** Everything that is not a `.py`. */
  files: AgentBundleFile[];
  /** The executable files, listed apart because reviewing them is the gate. */
  executables: AgentBundleFile[];
  total_bytes: number;
  stamps: Record<string, string>;
  mutes: { routines: string[]; skills: string[] };
  /**
   * Whether this is a hub install: the hub's own review stands in for the
   * operator's per-file `code_trust` allow, so every routine above lands
   * with execution consent already granted for these exact bytes. `false`
   * for a plain file import, which keeps the ordinary per-file gate.
   */
  hub_reviewed: boolean;
  agent_key: string;
  agent_key_inherited: boolean;
  /** The taken slug, when the bundle cannot land under the name it asked for. */
  collision: string;
  suggested_slug: string;
  /** The `agent_uid` of the agent already installed under `collision`. */
  collision_agent_uid: string;
  /**
   * Whether the collision is the *same agent*, newer — in which case the
   * answer is the update verb and not a rename (FEAT-145). The server states
   * it rather than leaving a client to compare two uids, so the dialog and the
   * chat cannot disagree about which verb applies.
   */
  is_update: boolean;
  refusals: string[];
  imported?: boolean;
  next_step?: string;
}

/** One path, and what updating this agent from a bundle would do to it. */
export interface AgentUpdateFile {
  path: string;
  /**
   * `added` | `changed` | `unchanged` | `local_only` | `conflict` | `removed`
   * | `conflict_removed`. The last three keep what is on disk.
   */
  verdict: string;
  /** The bundle's copy, in bytes. `0` when the bundle carries none. */
  bytes: number;
  /** A `.py`: consent is keyed by content, so a replaced one is pending again. */
  executable: boolean;
  /** The bundle's copy, carried only for a `conflict` — the local bytes win,
   *  so this is what the screen can offer instead. Empty otherwise. */
  incoming: string;
}

/** Something that refuses the update outright. */
export interface AgentUpdateBlocker {
  code: string;
  message: string;
}

/** A consequence worth knowing about. Never a reason to refuse. */
export type AgentUpdateWarning = AgentUpdateBlocker;

/**
 * What updating an installed agent from a newer bundle would do — or did.
 *
 * Same contract as the import pair: the preview endpoint and the apply
 * endpoint return this from one builder on the server, so the diff on screen
 * is the diff the write performs.
 */
export interface AgentUpdatePlan {
  slug: string;
  /** The identity the bundle claims. */
  agent_uid: string;
  /** The identity installed here. Equal is what makes this an update. */
  installed_agent_uid: string;
  version: number;
  installed_version: number;
  /**
   * `version`/`installed_version`'s Botcamp listing numbers, for a hub
   * update only — `0` for a plain file update. See
   * `AgentImportPlan.hub_version`; show these instead whenever
   * `hub_reviewed` is true.
   */
  hub_version: number;
  installed_hub_version: number;
  exported_at: string;
  notes: string;
  author: AgentBundleAuthor;
  requires: AgentBundleRequires;
  unmet: AgentUnmetRequirement[];
  findings: AgentBundleFinding[];
  /** One entry per path. A file neither side installed is not listed at all. */
  files: AgentUpdateFile[];
  /** `{verdict: count}` for the verdicts present. */
  counts: Record<string, number>;
  /** What arrives switched off — only what is genuinely new. */
  mutes: { routines: string[]; skills: string[] };
  /** `AgentImportPlan.hub_reviewed`'s twin: a hub update's added or changed
   *  routines land with execution consent already granted, same reason. */
  hub_reviewed: boolean;
  blockers: AgentUpdateBlocker[];
  warnings: AgentUpdateWarning[];
  updated?: boolean;
  /** Where the replaced and deleted bytes were kept. */
  backup?: string;
  next_step?: string;
}

/**
 * One approved version of a Botcamp agent (PR #111's own shape,
 * `GET /api/agents/{slug}`'s `versions[]`).
 *
 * `sha256` is shown for the version picker; it is **not** what the download
 * is verified against — that is the `X-Agent-Sha256` header the download's
 * own response carries, checked server-side before anything parses it.
 */
export interface HubAgentVersion {
  version: number;
  sha256: string;
  size: number;
  file_count: number;
  source_ref: string;
  created_at: string;
  manifest: Record<string, unknown>;
}

/**
 * One Botcamp agent, as `GET /api/agents/{slug}` describes it (FEAT-146).
 *
 * PR #111 carries no listing id, no badge and no author claim on this read
 * path — there is no browse/search either, only this lookup by a slug the
 * operator must already have. `versions` lists only `APPROVED` revisions,
 * newest first; `latest` is Botcamp's own pick among them.
 */
export interface HubListing {
  slug: string;
  name: string;
  description: string;
  latest: number;
  versions: HubAgentVersion[];
}

/** The one sentence `HUB_TRUST` states server-side about what this is. */
export interface HubCatalogue {
  listing: HubListing;
  trust: string;
  /** Whether *this* viewer's own hub token is non-empty (CORR-980). Only the
   *  catalogue read is anonymous — a per-agent listing or bundle 401s with
   *  no token, free agent or not — so `false` means Review/Install on this
   *  listing is certain to fail and should not be offered. */
  can_install: boolean;
}

/** One published agent in Botcamp's catalogue, in Botcamp's own words.
 *  `free: false` means a membership or unlock is needed to pull it (402). */
export interface HubCatalogueEntry {
  listing_id: string;
  slug: string;
  name: string;
  description: string;
  version: number;
  author: { name: string; handle: string };
  badge: string;
  digest: string;
  bytes: number;
  published_at: string;
  free: boolean;
  /** The agent's page on Botcamp — built by Condor from its configured hub,
   *  never taken from the catalogue's reply, so it is safe to open. */
  page_url: string;
}

/** One page of the catalogue, newest first; a short or empty page is the last. */
export interface HubCataloguePage {
  listings: HubCatalogueEntry[];
  page: number;
  trust: string;
  /** Botcamp's own list of agents, built the same way as `page_url`. */
  botcamp_url: string;
  /** Whether *this* viewer's own hub token is non-empty (CORR-980). The
   *  catalogue itself is anonymous, but a per-agent listing or bundle is
   *  not, so `false` means every row's Review/Install would 401. */
  can_install: boolean;
}

/** Botcamp pages its catalogue this many at a time. */
export const HUB_CATALOGUE_PAGE_SIZE = 20;

/**
 * This install's Botcamp connection state, as `condor.hub.connection_state`
 * reports it — never the credential, which no route ever answers with
 * (botcamp-site PR #137's connect-code flow, replacing PR #111's device
 * flow).
 *
 * `"linked"` carries `profile_handle` and `scope`. `connect_url` is always
 * set, linked or not — it is Botcamp's `/connect` page, built by the backend
 * from this install's configured hub base, never echoed from a hub reply
 * (SEC-819) — so the "Sign in to Botcamp" link renders with no extra round
 * trip.
 */
export interface HubDeviceState {
  status: "none" | "linked";
  profile_handle: string;
  scope: string[];
  connect_url: string;
}

/**
 * Who this install's Botcamp token identifies, as `GET /api/condor/me`
 * (PR #111) answers it live — the account surface for Settings, distinct
 * from `HubDeviceState.profile_handle`/`.scope`, which are a snapshot taken
 * once at link time and never re-checked against the hub on their own.
 */
export interface HubMe {
  user: { id: string; name: string; slug: string };
  scopes: string[];
}

/** Why a submission is `"rejected"` — never a secret value (FEAT-150). */
export interface HubSubmissionReason {
  rule: string;
  detail: string;
}

/**
 * What the hub said about one publish attempt (FEAT-150, contract §5).
 *
 * A submission is not a listing: `status` is `"pending"`, `"rejected"` or
 * `"published"`, and nothing may read a successful upload as a claim of
 * `"published"` on its own — that claim is this field. `listing_id` and
 * `badge` exist only once a human verdict publishes it; `reasons` only on
 * `"rejected"`.
 */
/** A value that may be a private key (64 hex, long base58), stopping an
 *  export or publish until a person confirms it is not (SEC review C2).
 *  Located and fingerprinted — never the value itself. */
export interface PossibleKey {
  path: string;
  line: number;
  label: string;
  fingerprint: string;
}

/** The possible keys an export/publish error carries, or `[]`. */
export function possibleKeysOf(error: unknown): PossibleKey[] {
  const e = error as { possibleKeys?: PossibleKey[]; body?: { possible_keys?: PossibleKey[] } };
  return e?.possibleKeys ?? e?.body?.possible_keys ?? [];
}

export interface HubReceipt {
  submission_id: string;
  status: "pending" | "rejected" | "published";
  agent_uid: string;
  slug: string;
  version: number;
  digest: string;
  bytes: number;
  submitted_at: string;
  decided_at: string;
  reasons: HubSubmissionReason[];
  listing_id: string;
  badge: string;
  published_at: string;
}

/**
 * What installing a listing would do — or did.
 *
 * `verb` is the server's answer and not a client's comparison of two uids: a
 * listing of an agent this install already has is an update (FEAT-145), and
 * the plan carried is that verb's own shape.
 */
export interface HubInstallResponse {
  verb: "install" | "update";
  listing: HubListing;
  plan: AgentImportPlan | AgentUpdatePlan;
  /** The version and digest the server actually reviewed (BUG-2) — pin
   *  install to this rather than re-resolving "latest" a second time. */
  fetched: { version: number; sha256: string };
  /** Whether this account already consented to this exact version
   *  (botcamp-site PR #137) — so the dialog can pre-tick step 2's box
   *  instead of re-asking. */
  consent: { accepted: boolean; terms_version: string };
}

/**
 * What this install knows right now about an installed agent's Botcamp
 * provenance (CORR-812) — whether the hub stopped serving that version.
 *
 * `tracked: false` means the agent was never installed or updated from a
 * Botcamp agent, so there is nothing here to warn about. `status` is `"ok"`
 * or `"delisted"` — the server's own last *confirmed* answer, never invented
 * from a failed check; there is no `"badge_changed"`, since PR #111 carries
 * no badge on this read path at all. `live_check_failed` means this one read
 * could not reach the hub; `checked_at` still names the last time it could,
 * which is the time to show, not the time of this request.
 */
export type HubAgentStatus =
  | { tracked: false }
  | {
      tracked: true;
      slug: string;
      version: number;
      status: "ok" | "delisted";
      checked_at: string;
      live_check_failed: boolean;
    };

/** `authFetch` because the body is `FormData` — see `uploadAttachment`. */
async function postAgentBundle(
  path: string,
  file: File,
  asSlug: string,
): Promise<AgentImportPlan> {
  const body = new FormData();
  body.append("file", file);
  body.append("as_slug", asSlug);
  const res = await authFetch(path, { method: "POST", body });
  if (!res.ok) {
    const detail = await res.json().catch(() => ({}));
    throw Object.assign(
      new Error(detail.detail || `Import failed: ${res.status}`),
      { status: res.status },
    );
  }
  return res.json();
}

/** The update pair's door. One bundle, no rename — the slug is in the path. */
async function postAgentUpdate(
  path: string,
  file: File,
): Promise<AgentUpdatePlan> {
  const body = new FormData();
  body.append("file", file);
  const res = await authFetch(path, { method: "POST", body });
  if (!res.ok) {
    const detail = await res.json().catch(() => ({}));
    throw Object.assign(new Error(detail.detail || `Update failed: ${res.status}`), {
      status: res.status,
    });
  }
  return res.json();
}

/** A finished background task, addressed to the user rather than to a chat. */
export interface AppNotification {
  id: string;
  user_id: number;
  ts: number;
  /** "delegation" | "routine" | "agent" | "system" */
  kind: string;
  text: string;
  title?: string | null;
  /** A dashboard route to open, e.g. "/routines?tab=reports". */
  link?: string | null;
  read: boolean;
}

/** One browser on one device, as Settings lists it (FEAT-083).
 *
 * No key material: the store holds the browser's public key and auth secret so
 * it can encrypt *to* it, and there is no reader for them out here. */
export interface PushSubscriptionRow {
  /** The push service URL. Also the identity of the row. */
  endpoint: string;
  /** "Chrome on macOS" — best-effort, so a user can tell devices apart. */
  label: string;
  created: number;
}

export interface NotificationsResponse {
  items: AppNotification[];
  unread: number;
}

// ── Types ──

/** Someone a server is shared with, named rather than numbered. */
export interface ServerMember {
  user_id: number;
  display_name: string;
}

export interface ServerInfo {
  name: string;
  host: string;
  port: number;
  online: boolean;
  permission: string;
  /** The server commands fall back to when none is named — shared with Telegram. */
  is_default: boolean;
  /**
   * Who else reaches this server (FEAT-088). The backend populates it only for
   * the owner and for an admin, so an empty list on a server you merely trade
   * on means "not your business" rather than "nobody" — which is why only the
   * owner's card renders the line.
   */
  shared_with?: ServerMember[];
}

export interface BalanceItem {
  token: string;
  total: number;
  available: number;
  usd_value: number;
}

export interface ConnectorBalance {
  connector: string;
  balances: BalanceItem[];
  total_usd: number;
  note?: string | null;
}

export interface PortfolioResponse {
  server: string;
  connectors: ConnectorBalance[];
  total_usd: number;
}

export interface PortfolioHistoryPoint {
  timestamp: number;
  total_usd: number;
  tokens?: Record<string, number>;
}

export interface PortfolioHistoryResponse {
  server: string;
  points: PortfolioHistoryPoint[];
  interval: string;
  top_tokens?: string[];
  /** False when the server could not be read: `points` is then empty, not "no history". */
  server_online?: boolean;
  error_hint?: string | null;
}

export interface BotInfo {
  id: string;
  name: string;
  status: string;
  connector: string;
  trading_pair: string;
  pnl: number;
  uptime: number;
  controller_type: string;
}

export interface BotDetail {
  bot: BotInfo;
  config: Record<string, unknown>;
  performance: Record<string, unknown>;
}

/** One order from a bot container's own database. Amount and price are real units. */
export interface BotOrderRow {
  client_order_id: string;
  connector_name: string;
  trading_pair: string;
  order_type: string;
  side: string;
  amount: number;
  price: number;
  leverage: number;
  status: string;
  exchange_order_id: string | null;
  position: string | null;
  creation_timestamp: number;
  open: boolean;
}

export interface BotOrdersResponse {
  bot_name: string;
  database_present: boolean;
  open_orders: BotOrderRow[];
}

/** One open position as the exchange reports it, not as a controller summarized it. */
export interface VenuePosition {
  account_name: string;
  connector_name: string;
  trading_pair: string;
  side: string;
  amount: number;
  entry_price: number | null;
  unrealized_pnl: number | null;
  leverage: number | null;
  liquidation_price?: number | null;
  mark_price?: number | null;
  margin_type?: string | null;
}

export interface ControllerInfo {
  controller_name: string;
  /** The coarse bucket upstream sorts every controller into, when the specific
   *  class (`controller_name`) could not be recovered — see `controllerClassOf`. */
  controller_type: string;
  controller_id: string;
  bot_name: string;
  status: string;
  connector: string;
  trading_pair: string;
  realized_pnl_quote: number;
  unrealized_pnl_quote: number;
  global_pnl_quote: number;
  global_pnl_pct: number;
  volume_traded: number;
  close_type_counts: Record<string, number>;
  positions_summary: Record<string, unknown>[];
  deployed_at: string | null;
  config: Record<string, unknown>;
  /** Controller-published state: reference price, inventory fraction, skew. */
  custom_info?: Record<string, unknown>;
}

export interface BotLogEntry {
  timestamp?: number;
  msg?: string;
  log_category?: string;
  [key: string]: unknown;
}

export interface BotSummary {
  bot_name: string;
  status: string;
  num_controllers: number;
  /** `status: "running"` with no controller to run: the container is up and
   *  nothing is trading (CORR-725). Rendered by FEAT-141. */
  running_without_controllers?: boolean;
  error_count: number;
  deployed_at: string | null;
  error_logs: BotLogEntry[];
  general_logs: BotLogEntry[];
}

/**
 * A RUNNING executor whose owning session is gone (CORR-726).
 *
 * The race's single most expensive defect: one such LP executor polled every
 * second for 13.5h and ate a host's whole RPC budget, and nothing on any
 * screen said it existed. The session number is part of the identity — the
 * lineage is alive, that *session* is not.
 */
export interface OrphanedExecutor {
  executor_id: string;
  controller_id: string;
  agent_slug: string;
  strategy_slug: string;
  session_num: number;
  pair: string;
  kind: string;
}

/**
 * One host's executor hygiene (FEAT-141).
 *
 * Folded from the rows the poller already cached, so the bots payload pays no
 * extra call for it. `available: false` means nothing was cached and nothing
 * was fetched — drawn as *unknown*, never as a clean host. `truncated` says
 * the counts are a floor: the cache holds the newest page, and nothing
 * upstream prunes a terminal row (PERF-733).
 */
export interface ExecutorHygiene {
  available: boolean;
  counted: number;
  running: number;
  terminated: number;
  truncated: boolean;
  orphaned_running: OrphanedExecutor[];
}

export interface BotsPageResponse {
  controllers: ControllerInfo[];
  bots: BotSummary[];
  total_pnl: number;
  total_volume: number;
  server_online?: boolean;
  error_hint?: string;
  /** This host's executor hygiene (FEAT-141); absent on an older backend. */
  executor_hygiene?: ExecutorHygiene;
}

export interface BotRunInfo {
  bot_name: string;
  bot_run_id: number | null;
  account_name: string;
  strategy_type: string;
  strategy_name: string;
  run_status: string;
  deployment_status: string;
  created_at: string | null;
  stopped_at: string | null;
  realized_pnl_quote: number;
  unrealized_pnl_quote: number;
  global_pnl_quote: number;
  volume_traded: number;
  num_controllers: number;
  /** This run's archived sqlite path, or null when no database survived it. */
  archive_db_path: string | null;
  /**
   * The controller config ids this run was deployed with, from its own
   * `deployment_config` — the authoritative run → controller mapping, and the
   * only one that exists for a run with no snapshots left (FEAT-089).
   */
  controller_ids: string[];
  /**
   * Whether this run is still the live fleet. Derived server-side: upstream
   * never writes `run_status: "RUNNING"`, so reading that string files every
   * bot trading right now under history.
   */
  is_live: boolean;
}

export interface BotRunsResponse {
  runs: BotRunInfo[];
  total: number;
}

/** One finished run's sampled PnL curve, per controller (FEAT-089). */
export interface RunHistoryResponse {
  /** `controller_id -> [[t_ms, realized, unrealized, net, volume, pct], ...]` */
  controllers: Record<string, number[][]>;
  /** `controller_id -> { connector, trading_pair }` — what the fold converts through. */
  identities: Record<string, { connector: string; trading_pair: string }>;
  interval: string;
  /**
   * Which source answered: sampled snapshots, the archived database, or
   * nothing. `"none"` is an answer — a run older than the server's snapshot
   * retention was never recorded — and the chart's notice says which it was
   * rather than asserting one.
   */
  source: "snapshots" | "archive" | "none";
  points: number;
  /** True when it came off Condor's disk rather than off the wire. */
  cached: boolean;
  detail?: string | null;
}

/**
 * Every controller of every run that has finished (FEAT-089).
 *
 * `ControllerInfo`, the same shape the live fleet arrives in, so one tree, one
 * fold and one set of panes describe both populations. Not
 * `ControllerPerformanceSnapshot`: that drops `close_type_counts` on purpose
 * (PERF-261) and the close-type strip leads the scope header.
 */
export interface TerminatedControllersResponse {
  controllers: ControllerInfo[];
  /** How many finished runs contributed a controller — the tree's denominator. */
  runs_seen: number;
  server_online?: boolean;
  error_hint?: string;
}

export interface ControllerPerformanceSnapshot {
  timestamp: string;
  bot_name: string;
  controller_id: string;
  controller_name: string;
  connector: string;
  trading_pair: string;
  realized_pnl_quote: number;
  unrealized_pnl_quote: number;
  global_pnl_quote: number;
  global_pnl_pct: number;
  volume_traded: number;
  positions_summary: Record<string, unknown>[];
}

export interface ControllerPerformanceHistoryResponse {
  snapshots: ControllerPerformanceSnapshot[];
  next_cursor: string | null;
  interval: string;
  server_online?: boolean;
  error_hint?: string;
}

/** Which population a performance query is about. */
export type PerfSubject = "controller" | "executor";

/**
 * One point of a performance series, for either population (FEAT-087).
 *
 * Distinct from `ControllerPerformanceSnapshot`, which is the wire shape of the
 * older controller-only route: the numbers here are flat rather than nested
 * under `performance`, and volume is spelled `volume_quote`. The two stay
 * separate so neither grows a branch for the other's payload.
 */
export interface PerformanceSnapshot {
  timestamp: string;
  subject: PerfSubject | "";
  /** `controller_id` for controllers, `executor_id` for executors. */
  scope_id: string;
  status: string;
  /**
   * True only on a completed executor's final row. It is what makes a closed
   * executor's series a single query — the terminal row *is* the last point,
   * so nothing appends a final value after it.
   */
  is_terminal: boolean;
  realized_pnl_quote: number;
  unrealized_pnl_quote: number;
  global_pnl_quote: number;
  global_pnl_pct: number;
  /** Volume *generated*, in quote — on every executor type, LP included. */
  volume_quote: number;
  /**
   * `null` for controllers, whose `PerformanceReport` has no fees field.
   * Unknown is not zero: a fees figure must render the two differently.
   */
  cum_fees_quote: number | null;
  bot_name: string | null;
  controller_id: string | null;
  executor_id: string | null;
  executor_type: string | null;
  account_name: string | null;
  connector_name: string | null;
  trading_pair: string | null;
  /** Set on an executor's terminal row. `POSITION_HOLD` stays *unrealized*. */
  close_type: string | null;
}

export interface PerformanceHistoryResponse {
  snapshots: PerformanceSnapshot[];
  next_cursor: string | null;
  interval: string;
  subject: PerfSubject | "";
  /**
   * False when this server has no `/performance/history` at all — an older
   * API, which is the ordinary case rather than a failure. The client falls
   * back to its derived series and the chart says why.
   */
  supported: boolean;
  server_online?: boolean;
  error_hint?: string;
}

/**
 * Whether one server serves the shared performance surface.
 *
 * `unknown` separates "asked, and it is not there" from "could not ask": a
 * server that was merely down must not have a fallback pinned to it for the
 * whole cache TTL after it comes back.
 */
export interface PerformanceCapabilityResponse {
  supported: boolean;
  unknown: boolean;
  detail?: string | null;
}

export interface ExecutorInfo {
  id: string;
  type: string;
  connector: string;
  trading_pair: string;
  side: string;
  status: string;
  close_type: string;
  pnl: number;
  volume: number;
  timestamp: number;
  controller_id: string;
  cum_fees_quote: number;
  net_pnl_pct: number;
  entry_price: number;
  current_price: number;
  close_timestamp: number;
  custom_info: Record<string, unknown>;
  config: Record<string, unknown>;
}

/**
 * An executor row from an *archived* run (backend `NormalizedExecutor`).
 *
 * Only the archived reader resolves a USD rate per row, so only the archived
 * type carries one. Declaring `usd_rate` on the shared `ExecutorInfo` promised
 * a field the live `/executors` route and the WS frames never send (backend
 * `ExecutorInfo` has no such field), which invited a live surface to write
 * `ex.usd_rate ?? 1` and report a BRL or EUR figure behind a `$`.
 *
 * Required, not optional: the backend defaults it to 1.0 and
 * `QuoteRates.for_pair` falls back to 1.0 for an unresolvable quote, so an
 * archived row always arrives with a number.
 */
export interface ArchivedExecutor extends ExecutorInfo {
  /** USD value of one unit of this market's quote. `pnl`, `volume` and
   *  `cum_fees_quote` are quote-denominated; multiply by this to show USD. */
  usd_rate: number;
}

/** Executor totals for a period, aggregated server-side over the full history.
 *  `pnl` and `volume` are USD-denominated; `converted` is false when some quote
 *  asset had no path to USD and its rows were counted in their own quote. */
export interface ExecutorPeriodSummary {
  period: string;
  pnl: number;
  volume: number;
  count: number;
  converted: boolean;
}

export interface PositionHeld {
  connector_name: string;
  trading_pair: string;
  position_side?: string;
  side?: string;
  net_amount_base?: number;
  amount?: number;
  buy_breakeven_price?: number;
  entry_price?: number;
  current_price?: number;
  unrealized_pnl_quote?: number;
  unrealized_pnl?: number;
  leverage?: number;
  controller_id?: string;
}

export interface PositionsResponse {
  positions: PositionHeld[];
  summary: Record<string, unknown>;
}

export interface ConsolidatedPosition {
  connector_name: string;
  trading_pair: string;
  position_side: string;
  amount: number;
  entry_price: number;
  notional_value: number;
  current_price: number;
  unrealized_pnl: number;
  realized_pnl: number;
  cum_fees: number;
  executor_count: number;
  /** The executors this row aggregates — how a hold is traced back to a pool. */
  executor_ids?: string[];
  leverage: number;
  controller_id: string;
  source: "executor" | "bot";
  source_name: string;
  /**
   * Set only on a pool workspace: whether this hold is known to be *this* pool's.
   *
   * `true` when a contributing LP executor records the pool on screen, `false`
   * when nothing ties it to any pool — a swap is routed by the aggregator, so
   * the position it leaves behind is a fact about the pair, not about a pool.
   * Undefined off a pool page, where the question does not arise.
   */
  pool_scoped?: boolean;
}

export interface ConsolidatedPositionsResponse {
  executor_positions: ConsolidatedPosition[];
  bot_positions: ConsolidatedPosition[];
}

export interface CandleData {
  timestamp: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface MarketPrice {
  connector: string;
  trading_pair: string;
  mid_price: number;
  best_bid: number;
  best_ask: number;
}

/**
 * The pool a DEX pair trades in — the same one the chart's candles come from.
 *
 * `lp_supported` is false, with a null `lp_provider`, whenever the deepest pool is
 * not one an `lp_executor` can add liquidity to (a router, a plain AMM, Uniswap
 * v4). That is a normal answer, not an error: the LP panel responds by asking for
 * a pool address by hand. `current_price` is the base priced in quote — the scale
 * every LP bound is expressed in — and is null when GeckoTerminal reports no price.
 */
/** Wire shape of `GET /market/venues`; mapped to `VenueTraits` on the way in. */
interface WireVenue {
  name: string;
  hummingbot_market_data: boolean;
  clmm_lp: boolean;
  /** Optional: an older backend does not report it, which reads as false. */
  gecko_candles?: boolean;
  /**
   * Optional only so a frontend that gets ahead of its backend degrades the safe
   * way: a server that predates ARCH-271 omits the key, and an absent trait must
   * read as *credentialed* (the pre-ARCH-272 status quo, where every venue the
   * endpoint reported was one the account held keys on). Reading it as `false`
   * would put the whole panel behind the view-only overlay.
   */
  credentialed?: boolean;
}

/**
 * One pool as the DEX browser and workspace see it: the market numbers from the
 * upstream, plus the venue facts the server decides (`lp_supported`, `tradable`,
 * `trading_pair`) because they depend on which connectors Condor drives, not on
 * anything the browser can know.
 */
export interface PoolSummary {
  address: string;
  name: string;
  source: "gecko" | "gateway";
  dex_id: string;
  /** Chain as the caller named it, and the Gateway network its rows link to. */
  network: string;
  gecko_network: string;
  gateway_network: string;
  base_symbol: string;
  quote_symbol: string;
  base_token_symbol: string;
  quote_token_symbol: string;
  base_token_address: string;
  quote_token_address: string;
  /** `<base_mint>-<quote_symbol>`, the form LP and DEX order executors carry. */
  trading_pair: string;
  /** An `lp_executor` provider (`meteora/clmm`), or null when the pool is not CLMM. */
  lp_provider: string | null;
  lp_supported: boolean;
  /** False when GeckoTerminal indexes this chain but Gateway does not reach it. */
  tradable: boolean;
  has_bins: boolean;
  reserve_usd: number | null;
  volume_24h: number | null;
  price_change_24h: number | null;
  current_price?: number | null;
  base_token_price_usd?: number | null;
  quote_token_price_usd?: number | null;
  /** Gateway CLMM only: Meteora reports `apr` as 24h fee/TVL, `apy` annualized. */
  apr?: number | null;
  apy?: number | null;
  /** True when `apr`/`apy` were derived from volume x fee tier, not reported. */
  apr_estimated?: boolean;
  fees_24h?: number | null;
  bin_step?: number | null;
  base_fee_percentage?: number | null;
  pool_created_at?: string | null;
}

/** One CLMM bin: the liquidity sitting at one price step of a pool. */
export interface LiquidityBin {
  price: number;
  base_amount: number;
  quote_amount: number;
  /** Null when the pool's token prices are unknown; size bars by amount then. */
  liquidity_usd: number | null;
}

export interface PoolBins {
  bins: LiquidityBin[];
  active_price: number | null;
  bin_step: number | null;
  /** False is a state to render (with `reason`), never an error to surface. */
  available: boolean;
  reason: string | null;
}

export interface PoolQuery {
  source: "gecko" | "gateway" | "orca";
  /** source=gecko: the chain, as a Gateway network id or a gecko chain id. */
  network?: string;
  /** source=gecko: trending | top | new | token. */
  view?: string;
  /** source=gateway: the CLMM connector. */
  connector?: string;
  /** source=gecko+view=token: a token address. source=gateway|orca: free text. */
  query?: string;
  /** source=gecko: GeckoTerminal dex ids to keep. Empty means every venue. */
  dexes?: string[];
  limit?: number;
  /** 1-based. Every upstream pages; only orca knows whether a next page exists. */
  page?: number;
}

/**
 * How much of the shared GeckoTerminal budget is left, and whether it just ran out.
 *
 * Every DEX view reads the same per-IP budget, and every failure behind it
 * degrades to an empty list — so without this a throttled fetch and a chain with
 * no pools look identical in the table.
 */
export interface DexUpstream {
  /** The breaker is open: gecko answered 429 and Condor has stopped calling. */
  rate_limited: boolean;
  /** *This* response was short because the request was refused. Can be true while
   *  `rate_limited` is false: a spent per-minute budget refuses without tripping. */
  throttled_request: boolean;
  /** Seconds left on the cooldown, at the time the response was produced. */
  retry_in: number;
  requests_last_minute: number;
  budget: number;
  /** Monotonic counters, so a poller can spot a refusal it did not witness. */
  throttled_calls: number;
  count_429: number;
  seconds_since_429: number | null;
}

/**
 * What became of one token Condor tried to register with Gateway.
 *
 * `symbol_taken` is the one worth surfacing: another token on the list already
 * holds this ticker, so Gateway refused to save this one and its balance will
 * keep reading 0 until a human decides which token owns the symbol.
 */
export type DexTokenVerdict = "listed" | "added" | "symbol_taken" | "failed";

/** The token that already holds a ticker a new token wanted. */
export interface DexTokenConflict {
  symbol: string;
  address: string;
  name?: string | null;
}

/** A page of pools. `has_more`, not a count — no upstream reports a total. */
export interface PoolPage {
  pools: PoolSummary[];
  has_more: boolean;
  /** Absent on the Gateway/Orca tabs, which do not read GeckoTerminal. */
  upstream?: DexUpstream;
}

/** One venue GeckoTerminal indexes on a chain, for the browser's dex filter. */
export interface DexVenue {
  id: string;
  name: string;
}

/** A chain the pool browser can browse, as Gateway names it. */
export interface DexChain {
  network_id: string;
  chain: string;
  label: string;
}

export interface DexPoolInfo {
  pool_address: string | null;
  dex_id: string | null;
  lp_provider: string | null;
  lp_supported: boolean;
  current_price: number | null;
  base_symbol: string | null;
  quote_symbol: string | null;
}

export interface OrderBookLevel {
  price: number;
  amount: number;
}

export interface OrderBookResponse {
  connector: string;
  trading_pair: string;
  bids: OrderBookLevel[];
  asks: OrderBookLevel[];
}

export interface TradingRule {
  trading_pair: string;
  min_order_size: number;
  min_notional_size: number;
  min_price_increment: number;
  min_base_amount_increment: number;
}

export interface TradingRulesResponse {
  connector: string;
  rules: TradingRule[];
}

export interface Ticker {
  trading_pair: string;
  price: number;
  base_volume: number;
  quote_volume: number;
  /** 24h volume in USD; null when the quote asset couldn't be priced. */
  usd_volume: number | null;
  /**
   * Price change in percent against the snapshot closest to 24h ago; null until
   * the backend has a reference, and for a pair listed after it was taken.
   */
  change_pct: number | null;
  /**
   * The window `change_pct` was actually measured over, in seconds — never
   * assume 24h, label the column from this.
   */
  change_window_s: number | null;
}

export interface TickersResponse {
  connector: string;
  tickers: Ticker[];
  updated_at: number | null;
}

// ── Deploy Bot ──

export interface ControllerConfigSummary {
  id: string;
  controller_name: string;
  controller_type: string;
  connector_name: string;
  trading_pair: string;
}

export interface AvailableControllersResponse {
  configs: ControllerConfigSummary[];
  controller_types: Record<string, string[]>;
}

export interface ControllerConfigDetail {
  id: string;
  controller_name: string;
  controller_type: string;
  config: Record<string, unknown>;
}

export interface ControllerSourceResponse {
  controller_name: string;
  controller_type: string;
  source: string;
}

export interface DeployBotRequest {
  bot_name: string;
  controllers_config: string[];
  account_name?: string;
  image?: string;
  max_global_drawdown_quote?: number | null;
  max_controller_drawdown_quote?: number | null;
}

// ── Agents ──

/** One drifted config field: what the process holds, and what the file says now. */
export interface ConfigDrift {
  running: unknown;
  file: unknown;
}

export interface RunningInstance {
  agent_id: string;
  session_num: number;
  status: string;
  agent_key: string;
  tick_count: number;
  realized_pnl: number;
  unrealized_pnl: number;
  total_pnl: number;
  volume: number;
  fees: number;
  open_count: number;
  closed_count: number;
  /** null = no closed executors to derive it from (bot-mode sessions), not 0%. */
  win_rate: number | null;
  server_name: string;
  total_amount_quote: number;
  trading_context: string;
  frequency_sec: number;
  /** Wall-clock budget for one tick's agent session, in seconds. */
  tick_timeout_sec: number;
  execution_mode: "dry_run" | "run_once" | "loop";
  risk_limits: Record<string, unknown>;
  /**
   * The model the *adapter* says this session is on — not the `agent_key` pin
   * above (FEAT-136). A bridge that could not match the pin keeps its own
   * default, and the two then differ, which is what a pin audit looks for.
   * `""` for a backend with no adapter to ask, and before the first tick.
   * Optional so an older backend reads as "not reported".
   */
  active_model_id?: string;
  /**
   * Which pins/limits this process holds that `config.yml` no longer says
   * (FEAT-136). Keyed by field — `risk_limits` is reported per sub-key, dotted
   * — with both values, so the reader sees what a restart would change rather
   * than only that something would. Absent/empty = the two agree.
   */
  config_drift?: Record<string, ConfigDrift>;
  // ── The loop's pulse ──
  // The engine has always computed these; the wire model dropped them, so a
  // strategy view could say "running" and nothing about when it last ran.
  /** Unix seconds the current tick started. 0 before the first one. */
  last_tick_at: number;
  /**
   * Quiet or dead (FEAT-137). `last_tick_at` is stamped at tick *start*, so it
   * advances on a tick whose every call failed; these two advance only on an
   * outcome — a reading that said something, and a mutating call that worked.
   * 0 = never. Optional so an older backend reads as "never".
   */
  last_reading_at?: number;
  last_successful_action_at?: number;
  /** 0 = unbounded; otherwise the tick this session stops at. */
  max_ticks: number;
  /** What the loop last *said* — the journal's `Last action:` line. */
  last_action: string;
  /** What the loop last *did* — one mutating tool call, or null. */
  last_did: AgentActionRow | null;
  last_error: string;
  /**
   * The venues that refused *this* session (FEAT-138) — a venue/connector
   * condition, deliberately not folded into `last_error`. The agent did
   * nothing wrong, and reading a throttled venue as an agent failure is what
   * made it look like a strategy bug. Absent on an older backend; `[]` means
   * checked and nothing refused.
   */
  throttled_venues?: VenueCondition[];
}

/**
 * One (host, venue) pair's call accounting (`FEAT-138`).
 *
 * `condition` is `"throttled"` while the venue has refused recently, else
 * `"ok"`. The counts are cumulative, so `attempts === successes + refusals +
 * errors` always holds — which is what makes "8 attempts, 0 successes, 8
 * refusals" readable off the counters instead of sampled out of the logs.
 */
export interface VenueCondition {
  host: string;
  venue: string;
  condition: "throttled" | "ok";
  attempts: number;
  successes: number;
  refusals: number;
  errors: number;
  last_refusal_at: number;
  last_reason: string;
}

/**
 * What one (agent, session, host) spent — who consumed whose budget.
 *
 * The question CORR-726's incident could not answer: nothing showed that one
 * 1.0s poller was the sole consumer starving a host. `agent` empty means a
 * seat with no agent label made the calls.
 */
export interface CallerVolume {
  agent: string;
  agent_id: string;
  host: string;
  attempts: number;
  successes: number;
  refusals: number;
  errors: number;
  last_refusal_at: number;
  last_reason: string;
}

/** `GET /agents/venue-conditions` — two folds of the same counters. */
export interface VenueConditions {
  venues: VenueCondition[];
  callers: CallerVolume[];
}

/**
 * Why a strategy's figures could not be read, or `""` when they could
 * (CORR-706). Without it, all three render as a session that traded nothing:
 * - `no_server` — its config names no server
 * - `no_access` — the caller may not use the server it names (SEC-334)
 * - `unreachable` — the server is offline or its credentials failed
 * Optional on the wire so an older backend reads as `""`.
 */
export type StrategyUnavailable = "" | "no_server" | "no_access" | "unreachable";

export interface StrategySummary {
  slug: string;
  name: string;
  description: string;
  status: string;
  agent_id: string;
  session_count: number;
  experiment_count: number;
  tick_count: number;
  /** PnL of the newest session only; `total_pnl` is the rollup across all sessions. */
  latest_session_pnl: number;
  total_pnl: number;
  total_volume: number;
  open_positions: number;
  /**
   * Where this strategy's records live — its own config's server, `""` when it
   * declared none (ARCH-324).
   *
   * The rollup above was computed *from* this server, so a reader that wants to
   * fold the same records has to fetch them from here. Optional on the wire so
   * an older backend reads as "no server" and the caller shows a dash rather
   * than folding the wrong fleet.
   */
  server_name?: string;
  /** Why the figures above are zero when it is not "nothing traded". */
  unavailable?: StrategyUnavailable;
  instances: RunningInstance[];
}

/**
 * The coordinator's slug — the Agent you get by binding none.
 *
 * Condor lives in the same registry as every specialist (FEAT-033), so it
 * comes back from `/agents` like the rest. But a chat is *with* Condor
 * precisely when `agent_slug` is empty, so any list of specialists to bind has
 * to lift it out or offer the same identity twice.
 */
export const CHAT_SLUG = "condor";

/**
 * The fleet map's wire shape (`GET /agents/fleet-map`, FEAT-096).
 *
 * Snake-cased, like every other payload in this file. `getFleetMap` is the one
 * call that maps rather than returning the wire type: the rule it feeds
 * (`lib/agent-attribution`) is pure domain logic with no HTTP in it, so it
 * speaks the app's casing and the translation happens once, here.
 */
interface FleetOwnerWire {
  run_key: string;
  agent_slug: string;
  agent_name: string;
  strategy_slug: string;
  strategy_name: string;
  namespace: string;
  declared_bots: string[];
  agent_ids: string[];
  live: {
    agent_id: string;
    session_num: number;
    status: string;
    tick_count: number;
    last_tick_at: number;
    frequency_sec: number;
    /** Outcomes rather than attempts (FEAT-137); see `RunningInstance`. */
    last_reading_at?: number;
    last_successful_action_at?: number;
    /** Seconds the last completed tick took (FEAT-141); 0 = none yet. */
    last_tick_duration?: number;
    last_action: string;
    last_did: AgentActionRow | null;
    last_error: string;
  } | null;
}

/**
 * Condor's own host: 1-minute load average against its vCPU count (FEAT-141).
 *
 * `available: false` where the platform has no load average, or will not say
 * how many CPUs it has — rendered as *unknown* and never as *ok*. The bare
 * load number is not a reading: 3.0 is idle on 32 vCPUs and on fire on 2.
 */
export interface HostLoad {
  available: boolean;
  load_1m: number;
  vcpus: number;
  load_per_vcpu: number;
}

/**
 * One server's measured round-trip, as the order-placement lag it bounds.
 *
 * Read off the poll counters the data service already keeps, so it is the one
 * placement-lag reading available without issuing an order. A *floor*: an
 * order cannot be placed faster than the API answers.
 */
export interface ApiLag {
  host: string;
  status: string;
  last_latency_ms: number;
  consecutive_failures: number;
}

/**
 * The diagnostics block that rides along on the fleet map (FEAT-141).
 *
 * On the map rather than on a route of its own, and that is the feature's
 * defining constraint: the view must add no polling cost to a dashboard that
 * already polls per server, and the map is the one agent payload `/bots`
 * already polls while making no Hummingbot call at all.
 */
export interface FleetDiagnostics {
  host: HostLoad;
  api_lag: ApiLag[];
  venues: VenueCondition[];
  callers: CallerVolume[];
}

interface FleetDiagnosticsWire {
  host?: Partial<HostLoad>;
  api_lag?: ApiLag[];
  venues?: VenueCondition[];
  callers?: CallerVolume[];
}

/**
 * `GET /agents/fleet-map` as this client reads it.
 *
 * The attribution join (`FleetMap`, which `lib/agent-attribution` owns and
 * which imports nothing) plus the diagnostics block that rides along on the
 * same response (FEAT-141).
 */
export interface FleetMapResult extends FleetMap {
  diagnostics: FleetDiagnostics;
}

/**
 * The deed index's wire shape (FEAT-106), snake-cased like everything else here.
 *
 * Absent from an older backend, and the mapper below reads that as an empty
 * index — which attributes nothing and judges nothing, exactly as the page
 * behaved before this field existed.
 */
interface DeedIndexWire {
  bots?: Record<string, { run_key: string; run_id?: string; at?: number }>;
  since?: number;
}

export interface AgentSummary {
  slug: string;
  name: string;
  description: string;
  /** Routing hint only — every Agent is delegable and loopable. */
  when_to_consult: string;
  agent_key: string;
  strategy_count: number;
  strategies: StrategySummary[];
  // Rolled-up aggregates across the agent's strategies (FEAT-004) for summary cards.
  status: string;
  agent_id?: string;
  session_count: number;
  experiment_count: number;
  tick_count: number;
  /** PnL of the newest session only; `total_pnl` is the rollup across all sessions. */
  latest_session_pnl: number;
  total_pnl: number;
  total_volume: number;
  open_positions: number;
  /**
   * The agent's server *pin*, `""` when it follows the ambient one (ARCH-324).
   *
   * A strategy's own `server_name` overrides it — the rule `declaredServerOf`
   * (workspace/fleet.ts) owns, and both the home and the workspace call.
   */
  server_name?: string;
  instances: RunningInstance[];
  /** True for a Botcamp clone not yet opened once — the rail's "New" badge. */
  is_new?: boolean;
}

export interface AgentExecutorRow {
  id: string;
  type: string;
  connector: string;
  pair: string;
  side: string;
  status: string;
  close_type: string;
  pnl: number;
  volume: number;
  fees: number;
  entry_price: number;
  current_price: number;
  amount: number;
  timestamp: number;
  close_timestamp: number;
  controller_id: string;
  custom_info?: Record<string, unknown>;
  config?: Record<string, unknown>;
}

export interface AgentPerformance {
  agent_id: string;
  session_num: number;
  kind: "session" | "experiment";
  /** For an experiment: `dry_run` or `run_once`. Empty for a session. */
  execution_mode?: string;
  /** An experiment whose snapshot recorded an error. */
  error?: boolean;
  status: string;
  /** When the session started, unix seconds (its config.yml mtime). 0 or
   *  absent = unknown; always 0 for an experiment. */
  started_at?: number;
  realized_pnl: number;
  unrealized_pnl: number;
  total_pnl: number;
  volume: number;
  fees: number;
  trade_count: number;
  /** null = no closed executors to derive it from (bot-mode sessions), not 0%. */
  win_rate: number | null;
  open_count: number;
  closed_count: number;
  executors: AgentExecutorRow[];
  // ── Bot-mode attribution ──
  // A session trading through bots has no rows in the agent_id-keyed executor
  // table: its executors live inside the bot instance's own database, and the
  // only ones Condor can reconstruct are the positions open right now. These say
  // what the session actually operated when `executors` is empty.
  /** Instance names alive now, one per owned base. */
  bot_names?: string[];
  /** Every instance ever deployed under an owned base, oldest first — a name in
   *  here but not in `bot_names` is one this session already stopped. */
  bot_instances?: string[];
  /** Owned bases with no live and no archived instance: their PnL is unknown,
   *  not zero, so the totals are a floor. */
  unresolved_bases?: string[];
  controllers?: AgentControllerRow[];
  /** Raw `CloseType.X -> n` across the operated bots. `trade_count` counts only
   *  round-trip closes and reads a directional controller's risk stop as churn,
   *  so this is what explains "0 trades" on non-zero volume. */
  close_type_counts?: Record<string, number>;
  /** False when `fees` is a floor: the backend reports no cumulative fee column,
   *  so 0 means unknown rather than free. */
  fees_known?: boolean;
  // ── Scope labelling (FEAT-135) ──
  // `realized_pnl` and `volume` above are one number folded from both scopes,
  // and nothing in them says which: that is how a session summary came to report
  // $200 for a session that earned $120, $80 of it belonging to a stopped
  // earlier generation of the same bot name (#262), while the race leaderboard
  // needed exactly that $200. Both are reported here, each naming the instances
  // it covers. `null`/absent = the scope is unavailable — render it as such,
  // never as the other scope's total.
  //
  // There is no lifetime twin for `unrealized_pnl`, the open book or exposure:
  // per #234 those come only from instances the active-bot inventory confirms
  // and are never summed across generations.
  /** Realized PnL sliced to this session's ownership window. */
  session_realized_pnl?: number | null;
  /** Volume sliced to this session's ownership window. */
  session_volume?: number | null;
  /** The instances the session-scoped figures were summed over. */
  session_instances?: string[];
  /** Realized PnL over every generation ever deployed under the owned bases. */
  lifetime_realized_pnl?: number | null;
  /** Volume over every generation ever deployed under the owned bases. */
  lifetime_volume?: number | null;
  /** The instances the lifetime-scoped figures were summed over. */
  lifetime_instances?: string[];
  /**
   * Whether these figures are a reading at all (FEAT-137, on CORR-725's
   * tri-state): `ok` is a controller that reported, `empty` one that answered
   * and said nothing, `missing` no performance object at all. All three print
   * 0.0 for every number above, so this is the only thing that tells a flat bot
   * from a dead one. Absent from an older backend, which reads as `ok`.
   */
  reading?: "ok" | "empty" | "missing";
}

/** One controller of one bot instance a session operated. */
export interface AgentControllerRow {
  /** The deploy this controller ran under. */
  bot_name: string;
  controller_id: string;
  controller_name: string;
  connector: string;
  trading_pair: string;
  /** From the performance snapshot, which reports "running" even for archived
   *  instances — never render this as live truth. Derive liveness from whether
   *  `bot_name` appears in `AgentPerformance.bot_names`. */
  status: string;
  realized_pnl_quote: number;
  unrealized_pnl_quote: number;
  volume_traded: number;
  cum_fees_quote: number;
  closed_trades: number;
  close_type_counts: Record<string, number>;
}

/**
 * One thing a run put into the world (FEAT-100).
 *
 * The wire shape of `condor.web.routes.agents.DeploymentRow`, mapped straight
 * through. A bot the run deployed, a controller one of those bots ran, or a
 * standalone executor it created — the three kinds together answer "what did
 * this run actually do out there", which used to require leaving the agent for
 * the fleet browser and reading the strategy's whole lifetime instead.
 */
export interface DeploymentRow {
  kind: "bot" | "controller" | "executor";
  /** The base name, the controller id, or `"grid SOL-USDC"`. */
  label: string;
  /** Origin for a bot, connector·pair for a controller, connector otherwise. */
  detail: string;
  /**
   * The tick whose creating call most likely produced this, or `null`.
   *
   * The actions log records a call's arguments and never its result, so there
   * is no id to join on and the tick is matched on time. `null` is the honest
   * answer — no log, a stale window, or a bot adopted rather than deployed —
   * and is rendered as `—`, never as a guess.
   */
  created_tick: number | null;
  started_at: number;
  /** When the run stopped owning it; `null` while it still does. */
  ended_at: number | null;
  /** Read off ownership, never off a performance snapshot's `status`. */
  live: boolean;
  pnl: number;
  volume: number;
  /** The fleet address this row links to: `bot:` / `ctrl:` / `exec:`. */
  scope: string;
  /**
   * `false` when `pnl`/`volume` are not USD: a controller whose quote had no
   * USD rate is left at face value (CORR-707). Rendered as `—`, never as `$`.
   */
  usd_converted: boolean;
}

export interface SessionCanvas {
  sections: Record<string, string>;
  section_titles: Record<string, string>;
  section_order: string[];
  last_revised_tick: number;
  revisions: { tick: number; section: string; text: string }[];
}

export interface AgentPerformanceResponse {
  slug: string;
  sessions: AgentPerformance[];
  totals: Record<string, number>;
}

export interface SessionInfo {
  number: number;
  snapshot_count: number;
  created_at: string;
}

export interface ExperimentInfo {
  number: number;
  execution_mode: string;
  agent_key: string;
  snapshot_count: number;
  created_at: string;
  error?: boolean;
}

// Agent = identity + brain (AGENT.md, tools) that owns strategies.
export interface AgentDetail {
  slug: string;
  name: string;
  description: string;
  agent_md: string;
  agent_key: string;
  tools: string[];
  when_to_consult: string;
  server_required: boolean;
  server_name: string;
  strategies: StrategySummary[];
}

/**
 * The Agent's brain, read back for a human.
 *
 * The four libraries the model is handed at the top of every turn — its
 * playbooks, what it remembers about you, the scripts it can run and the
 * strategies it owns — plus its identity and tool allowlist. Metadata only:
 * a skill's or memory's body costs a deliberate fetch (`getAgentSkill` /
 * `getAgentMemory`), so opening the panel never pulls the whole library.
 */
/**
 * One tool of this agent's seat's ring (FEAT-091).
 *
 * Two things keep it from being mounted, on every backend alike: `muted`, and —
 * when the agent names an allowlist (`tools_unrestricted` false) — `allowlisted`
 * being false. Either way the next session does not register it at all.
 */
export interface ToolCard {
  name: string;
  /** Which subprocess registers it: `condor` or `hummingbot`. */
  server: string;
  description: string;
  /** Switched off by the operator — the next session never mounts it. */
  muted: boolean;
  /** The AGENT.md allowlist names it. Under an allowlist, a row it omits is never mounted. */
  allowlisted: boolean;
}

export interface AgentBrain {
  slug: string;
  name: string;
  description: string;
  agent_md: string;
  agent_key: string;
  when_to_consult: string;
  server_required: boolean;
  server_name: string;
  /** Every tool this agent's seat mounts, each with its switch. */
  tools: ToolCard[];
  /** Empty AGENT.md allowlist = every mounted tool, which is not "no tools". */
  tools_unrestricted: boolean;
  skills: SkillCard[];
  /** The one playbook this agent has offered and nobody has ruled on yet. */
  skill_proposal: SkillProposal | null;
  memories: MemoryCard[];
  routines: RoutineCard[];
  strategies: StrategyCard[];
  /**
   * Controllers it owns or inherits from `_shared` (FEAT-127) — disk only.
   * Optional because a server running code from before FEAT-127 leaves it out.
   */
  controllers?: ControllerCard[];
}

/**
 * A playbook the agent proposed from a conversation (FEAT-074).
 *
 * It is not in the library and reaches no prompt until somebody accepts it, so
 * unlike a `SkillCard` it carries its body: the whole point of the card is
 * reading what you are about to put in every future turn before saying yes.
 */
export interface SkillProposal {
  name: string;
  description: string;
  when_to_use: string;
  body: string;
  source: string;
  /** The conversation it was worked out in. */
  from_conversation: string;
  created: string;
}

/**
 * One opener this Agent learned the caller keeps asking it for (FEAT-073).
 *
 * Learned rows only: the server never sends the static defaults, because the
 * client has always owned its own cold-start copy. An empty list is therefore
 * the correct answer for a new user, not a missing one.
 */
export interface StarterRow {
  title: string;
  hint: string;
  /** Sent verbatim on click. */
  prompt: string;
  /** A keyword from the icon vocabulary, or "" — see `Starters.tsx`. */
  icon: string;
  /** The playbook this intent maps to, when it maps to one. */
  skill: string;
}

export interface SkillCard {
  slug: string;
  name: string;
  description: string;
  when_to_use: string;
  /** From `agents/_shared/skills` rather than this Agent's own library. */
  shared: boolean;
  /** Shared *and* not writable from here — read-only for this Agent. */
  inherited: boolean;
  /** Switched off for this Agent: listed here, and nowhere the agent looks. */
  muted: boolean;
  references_routine: string;
  routine_ok: boolean;
}

export interface MemoryCard {
  name: string;
  description: string;
  type: string;
  created: string;
  source: string;
}

export interface RoutineCard {
  name: string;
  description: string;
  continuous: boolean;
  /** `"global"` for the shared library, `"agent:<slug>"` for its own. */
  source: string;
  category: string;
  /** Switched off for this Agent. `/routines` still lists and runs it. */
  muted: boolean;
  /**
   * Came from an imported bundle and has not been allowed to execute on this
   * install (FEAT-147). Its name and description were read from the file
   * without importing it, so it has no configuration form until it is
   * allowed.
   */
  pending?: boolean;
  /** `"pending"` (never allowed) or `"changed"` (allowed, then edited). */
  pending_reason?: string;
}

/** One controller an agent can sync to a server (FEAT-127). */
export interface ControllerCard {
  name: string;
  /** `null` when the type cannot be resolved — `type_error` says why. */
  controller_type: string | null;
  description: string;
  /** Sample config stems. */
  styles: string[];
  /** Inherited from the `_shared` library. */
  shared: boolean;
  stock: boolean;
  type_error: string;
}

export type ControllerVerdict = "in_sync" | "missing" | "drift" | "unreachable";

/** One row of `GET /agents/{slug}/controllers?server_name=`. */
export interface ControllerStatusRow {
  name: string;
  controller_type: string | null;
  styles: string[];
  shared: boolean;
  digest: string;
  type_error?: string;
  server?: {
    verdict: ControllerVerdict;
    server_digest?: string;
    server_type?: string;
    detail?: string;
  };
}

/**
 * What a sync or a config upload answers. A refusal (drift, missing,
 * unreachable, a validation error) is a 200 with `refused: true` and the
 * `reason` — plus the `diff` or `error` to read before deciding.
 */
export interface ControllerActionResult {
  name: string;
  verdict?: ControllerVerdict;
  changed?: boolean;
  refused?: boolean;
  reason?: string;
  diff?: string;
  error?: string;
  message?: string;
  warning?: string;
  config_name?: string;
  overwritten?: boolean;
  backup?: string;
  /** Who a push affects (FEAT-129): drift refusals and completed pushes. */
  impact?: ControllerImpact;
  /** The same impact as prose — the words the agent and the approver read. */
  impact_text?: string;
  /** An overwrite refused for want of a fresh preview (this refusal is one). */
  preview_required?: boolean;
}

/** Who a controller push affects, as `ControllerImpact.to_dict` sends it. */
export interface ControllerImpact {
  controller: string;
  server_name: string;
  shared_owners: { agent: string; same_code: boolean }[];
  /** `null` = could not check — never read as "no bots". */
  live_bots: { bot_name: string; config_ids: string[] }[] | null;
  live_bots_error: string;
  server_had_copy: boolean;
}

export interface StrategyCard {
  slug: string;
  name: string;
  description: string;
  status: string;
}

export interface SkillBody extends SkillCard {
  body: string;
  files: string[];
}

// How a delegation ended. `running`…`stopped` come from the live registry;
// `interrupted` is a task whose process died mid-flight, and `unknown` a
// transcript too old to say — both only ever arrive from history. `timeout` is
// a code run cut off by its budget (FEAT-061): the store records it apart from
// `error`, so the wire keeps it apart rather than flattening the distinction.
export type DelegationStatus =
  | "running"
  | "done"
  | "error"
  | "stopped"
  | "interrupted"
  | "timeout"
  | "unknown";

/**
 * Which channel a run came through (FEAT-058).
 *
 * `delegate` — a fire-and-forget background task handed to a detached Agent
 * instance. `consult` — the blocking ask one agent makes of another
 * (`delegate(action="ask")`), which records a ledger entry and no transcript.
 * `code` — a snippet the agent ran (FEAT-061); it comes from its own store and
 * the history route merges it in, so a row is a row whichever store answered.
 *
 * The name on the wire (and the route, and the directory) stays "delegation"
 * for both: it is where these records already lived, and splitting the store
 * would cost every reader a merge for a rename nobody would see.
 */
export type DelegationKind = "delegate" | "consult" | "code";

// Delegation = one agent run. The registry is in-process, but the record
// outlives it on disk — so this shape also comes back from history (FEAT-035),
// where `ended_at`/`tool_count` are known and the live registry has nothing to
// say. Fields a given kind does not have are absent rather than zeroed: a
// consult has no tool count, a delegation records no caller.
export interface Delegation {
  task_id: string;
  agent: string;
  user_id: number;
  chat_id: number;
  server_name: string | null;
  task: string;
  status: DelegationStatus;
  result: string;
  error: string;
  /** Absent on records written before kinds existed — those were delegations. */
  kind?: DelegationKind;
  /** Consults only: the slug of the agent that asked. "" is a person asking. */
  caller?: string;
  /** The conversation that started this task; "" when there was none. */
  conversation_id: string;
  /** Wall-clock start (epoch seconds) — drives the elapsed time. */
  started_at: number;
  ended_at?: number;
  tool_count?: number;
}

/** A history row: the record minus the bodies, which the sheet fetches on open. */
export type DelegationSummary = Omit<Delegation, "result" | "error">;

/**
 * One recorded snippet, in full (FEAT-061).
 *
 * A code row in the Activity feed is a `DelegationSummary` like any other; this
 * is what opening it fetches, and it is a different shape on purpose — a
 * delegation has one body, a code run has four (what ran, what it printed, what
 * it returned, how it broke).
 */
export interface CodeRun {
  id: string;
  created: number;
  agent: string;
  user_id: number;
  label: string;
  server: string;
  /** The store's own word: what `_CODE_STATUS` maps into a feed row's status. */
  status: "ok" | "error" | "timeout";
  duration_ms: number;
  code: string;
  stdout: string;
  /** The snippet's `result` global, rendered; "" when it set none. */
  result: string;
  error: string;
  traceback: string;
  report_id: string;
  session_key: string;
}

// One entry of a delegation's session transcript. Mirrors the three shapes the
// runner's event sink folds into `DelegateTask.events`; tool entries are patched
// in place server-side, so `id` is stable across a status flip.
export type DelegationEvent =
  | { type: "thought"; text: string }
  | { type: "text"; text: string }
  | {
      type: "tool";
      id: string;
      name: string;
      status: string;
      kind: string;
      input: Record<string, unknown> | null;
      /** Clipped at 2000 chars, the same boundary the on-disk transcript uses. */
      output: string | null;
    };

// Strategy = a playbook that loops under an Agent. Holds the operational
// history: sessions, experiments, live instances, config and learnings.
export interface StrategyDetail {
  slug: string;
  agent_slug: string;
  name: string;
  description: string;
  strategy_md: string;
  config: Record<string, unknown>;
  default_trading_context: string;
  learnings: string;
  status: string;
  agent_id: string;
  sessions: SessionInfo[];
  experiments: ExperimentInfo[];
  instances: RunningInstance[];
  /** Same meaning as `StrategySummary.unavailable`. */
  unavailable?: StrategyUnavailable;
}

export interface SnapshotSummary {
  tick: number;
  timestamp: string;
  file: string;
}

/**
 * One run of one strategy — a session or a dry run (FEAT-099).
 *
 * The unit the Lab is keyed on. Snake-cased like every other payload here, and
 * deliberately carrying **no money**: pricing a run is a per-session backend
 * fan-out, and putting it on a rail that polls every five seconds would either
 * make the rail slow or make it lie. A run's PnL is read in the run overview,
 * from the strategy's `/performance` query.
 */
export interface AgentRunRow {
  /**
   * `s:3` | `e:1` | `d:abc123` | `c:7f3a` — the `?run=` value, unique across
   * every kind. The pre-FEAT-111 form (`s3`) is still parsed, never written.
   */
  run_id: string;
  /**
   * The two kinds that live under a strategy, and the two that do not: a
   * delegation's own record and a conversation (FEAT-111).
   */
  kind: "session" | "experiment" | "delegation" | "conversation";
  /** The opaque half of `run_id`: `"3"` for a loop run, an id for the rest. */
  id: string;
  /** The ordinal, for the two kinds that have one. `0` otherwise. */
  number: number;
  agent_id: string;
  /** `running|paused|stopped|interrupted|idle|error`. */
  status: string;
  /** `dry_run` | `run_once` for an experiment; empty for a session. */
  execution_mode: string;
  tick_count: number;
  snapshot_count: number;
  /** Epoch **seconds** — `journal.md`'s ctime, not the first tick's time. */
  started_at: number | null;
  /** Epoch **seconds**, or null while the run is still live. */
  ended_at: number | null;
  error: boolean;
  /**
   * Whether `actions.jsonl` exists for this run at all.
   *
   * A run written before FEAT-097 has none, and nothing is backfilled — so its
   * ticks must read as *unrecorded*, never as ticks that did nothing.
   */
  has_actions_log: boolean;
  /** Empty for a delegation and a conversation: a strategy is a loop concept. */
  strategy_slug: string;
  strategy_name: string;
  /**
   * What this run was about, for the kinds with no strategy to name — a
   * conversation's title, a delegation's ask. Empty for a loop run.
   */
  title: string;
}

// ── Routines ──

export interface RoutineFieldInfo {
  type: string;
  default: unknown;
  description: string;
  widget?: "select";
  options_from?: string;
  /** A fixed set of values (a `Literal` or a `choices` hint): drawn as a segmented control. */
  choices?: (string | number)[];
}

export interface RoutineInfo {
  name: string;
  description: string;
  is_continuous: boolean;
  category: string;
  source: string;
  fields: Record<string, RoutineFieldInfo>;
  /** Source-file modification time (epoch seconds), or null if unavailable. */
  last_modified: number | null;
  report_count: number;
  /**
   * Imported code the operator has not allowed to execute here (FEAT-147).
   * Such a row is listed and its source is readable, but `fields` is empty —
   * a pydantic model's fields only exist once the module has been imported,
   * which is exactly what has not happened.
   *
   * An *allowed* agent routine also lists with `fields: {}` here, because
   * `GET /routines` never imports one either — call `getRoutineFields` for
   * those once the operator opens the Config form.
   */
  pending?: boolean;
  /** `"pending"` (never allowed) or `"changed"` (allowed, then edited). */
  pending_reason?: string;
}

export interface RoutineInstance {
  instance_id: string;
  routine_name: string;
  config: Record<string, unknown>;
  status: string;
  source: string;
  /** The server the run was launched against. */
  server_name?: string;
  /**
   * The conversation that asked for this run, "" for the scheduler, the
   * dashboard and Telegram. Set since ARCH-089, and what scopes a run to a
   * chat — the routine's own name cannot, since an agent runs shared-library
   * routines under their bare name.
   */
  conversation_id?: string;
  schedule?: Record<string, unknown>;
  created_at: number;
  last_run_at: number | null;
  last_result: string | null;
  last_duration: number | null;
  /** The report the last run rendered, if it rendered one. */
  report_id?: string | null;
  run_count: number;
  has_result?: boolean;
  result_text?: string;
  has_chart?: boolean;
  table_data?: Record<string, unknown>[] | null;
  table_columns?: string[] | null;
  sections?: Record<string, unknown>[] | null;
  error?: string | null;
}

export interface RoutineHooks {
  telegram: { enabled: boolean; chat_ids: string[] };
  trigger: "success" | "always" | "failure";
}

// ── Archived Bots ──

export interface ArchivedBotSummary {
  bot_name: string;
  db_path: string;
  total_trades: number;
  total_orders: number;
  trading_pairs: string[];
  exchanges: string[];
  start_time: number | null;
  end_time: number | null;
}

export interface PnlPoint {
  timestamp: number;
  pnl: number;
}

export interface ArchivedControllerRollup {
  /** "" for the executors that ran under no controller — an LP or manual leg. */
  controller_id: string;
  pnl_usd: number;
  volume_usd: number;
  fees_usd: number;
  executor_count: number;
  first_ts: number;
  last_ts: number;
  trading_pairs: string[];
  connectors: string[];
}

/**
 * The stored report for a run, or one controller of it.
 *
 * `report_id` is null for the ordinary case: nobody has charted this subject
 * yet, or the report that did has since been pruned from the index.
 */
export interface ArchivedRunReport {
  report_id: string | null;
  created_at: string | null;
  title: string;
}

export interface ArchivedBotPerformance {
  bot_name: string;
  db_path: string;
  total_pnl: number;
  total_fees: number;
  total_volume: number;
  trade_count: number;
  buy_count: number;
  sell_count: number;
  pnl_by_pair: Record<string, number>;
  cumulative_pnl: PnlPoint[];
  trading_pairs: string[];
  exchanges: string[];
  executors: ArchivedExecutor[];
  primary_connector: string;
  primary_trading_pair: string;
  executor_count: number;
  /** Quote currency of the primary market, e.g. "BRL". */
  quote_currency: string;
  /** USD rate per quote currency seen in the run. */
  usd_rates: Record<string, number>;
  /** False when a quote had no path to USD; its figures stay in that currency. */
  converted: boolean;
  /** "trades" or "executors" — which source the headline stats came from. */
  stats_source: string;
}

export interface PaginatedExecutors {
  executors: ArchivedExecutor[];
  total: number;
  offset: number;
  limit: number;
}

// ── Reports ──

export interface ReportSummary {
  id: string;
  title: string;
  filename: string;
  created_at: string;
  source_type: string;
  source_name: string;
  tags: string[];
  /** Producing assistant — "" on reports written before attribution existed. */
  agent?: string;
}

export interface ReportsListResponse {
  reports: ReportSummary[];
  total: number;
}

export interface ReportGroup {
  source_name: string;
  source_type: string;
  latest_report: ReportSummary;
  total_count: number;
  all_tags: string[];
}

// ── Settings ──

export interface GatewayStatus {
  running: boolean;
  info: Record<string, unknown> | null;
  image?: string;
  created_at?: string;
  container_status?: string;
}

export interface GatewayNetworkInfo {
  network_id: string;
  chain: string;
  network: string;
}

export interface GatewayNetworkConfig {
  network_id: string;
  config: Record<string, unknown>;
  /** True when the server masked credential-bearing URL values (non-owner read, SEC-197). */
  redacted?: boolean;
}

export interface GatewayWalletGroup {
  chain: string;
  walletAddresses: string[];
  default_address?: string;
}

/**
 * What a hummingbot-api server runs and how it was deployed (FEAT-121).
 *
 * Every field below the versions degrades on its own: a server with no docker.sock,
 * an unreachable daemon, or a process that cannot find its own container still
 * reports both versions and the tunables, with `container` null and `pinned` null —
 * null, not false, because "we could not tell" is not "it is the published image".
 */
export interface ApiServerContainer {
  id: string | null;
  name: string | null;
  image: string | null;
  image_id: string | null;
  /** Registry digest, null for an image that was built on the box. */
  digest: string | null;
  compose_project: string | null;
  compose_working_dir: string | null;
  compose_config_files: string | null;
}

export interface ApiServerInfo {
  api_version: string;
  hummingbot_version: string | null;
  /** The MARKET_DATA_* knobs as the API process resolved them. Read-only. */
  market_data: Record<string, number>;
  docker_available: boolean;
  container: ApiServerContainer | null;
  pinned: boolean | null;
  pinned_reason: string | null;
  override_file: string | null;
}

/** The client defaults a deploy copies into every new bot. */
export interface ApiClientConfig {
  account_name: string;
  rate_oracle_source: { name: string };
  global_token: { global_token_name: string; global_token_symbol: string };
  rate_limits_share_pct: number;
  /** Which sources this server's bundled hummingbot knows about. */
  available_sources: string[];
}

export interface ApiClientConfigUpdate {
  rate_oracle_source?: string;
  global_token_name?: string;
  global_token_symbol?: string;
  rate_limits_share_pct?: number;
}

/**
 * Whether a server can replace its own hummingbot-api container, and what that costs.
 *
 * `can_upgrade` is the server's verdict and the only one that matters: it re-runs this
 * same preflight before it starts, so a second judgement here could only disagree with
 * the one that actually runs. When it is false, `blocked_reason` says why in the
 * operator's terms and is meant to be shown verbatim.
 */
export interface ApiUpgradePreflight {
  image_ref: string | null;
  current_digest: string | null;
  available_digest: string | null;
  up_to_date: boolean | null;
  pinned: boolean | null;
  pinned_reason: string | null;
  override_file: string | null;
  compose: { project: string; working_dir: string; config_files: string[] } | null;
  /** Closed as SYSTEM_CLEANUP by the restart, and not restored. */
  running_executors: number | null;
  /** Separate containers; they keep running. */
  running_bots: number | null;
  can_upgrade: boolean;
  blocked_reason: string | null;
}

/**
 * An upgrade run. `restarting` is Condor's own: the server stopped answering, which
 * during this operation is what success looks like half-way through.
 */
export interface ApiUpgradeStatus {
  run_id: string | null;
  phase: "idle" | "pulling" | "recreating" | "restarting" | "done" | "failed";
  detail: string | null;
  previous_digest?: string | null;
  new_digest?: string | null;
  exit_code?: number | null;
  log_tail: string[];
}

export interface CredentialInfo {
  connector_name: string;
  connector_type: string;
}

export interface ConnectorInfo {
  name: string;
  type: string;
  [key: string]: unknown;
}

// ── Voice Settings ──

export interface VoicePrefs {
  whisper_model: string;
  language: string | null;
  auto_send: boolean;
}

export interface VoiceSettingsResponse {
  voice: VoicePrefs;
  available_models: Record<string, string>;
  available_languages: Record<string, string>;
}

// ── Telemetry (FEAT-023) ──

/** The two grantable levels offered in Settings → Privacy. */
export type TelemetryLevel = "ping" | "usage";

/**
 * What the level can actually be. `off` is not a level an admin grants — it is
 * a refusal, recorded explicitly ("Turn off", Settings → Privacy) or pinned by
 * the operator's `CONDOR_TELEMETRY` — which is why it is a separate type from
 * the two options the disclosure offers.
 */
export type TelemetryEffectiveLevel = TelemetryLevel | "off";

export interface TelemetryOption {
  level: TelemetryLevel;
  label: string;
}

/**
 * What the install is told, served by the backend so this copy and the
 * Telegram notice's cannot drift (`condor/telemetry/prompt.py`).
 */
export interface TelemetryDisclosure {
  headline: string;
  summary: string;
  opt_out: string;
  never: string[];
  doc: string;
  acknowledge: string;
  turn_off: string;
  options: TelemetryOption[];
}

export type TelemetryConsentState = "unknown" | "granted" | "denied";

export interface TelemetrySettingsResponse {
  /** `unknown` until someone answers — the notice strip shows until then.
   * `denied` is a recorded refusal: the level is `off` and stays off. */
  consent: TelemetryConsentState;
  level: TelemetryEffectiveLevel;
  /** `CONDOR_TELEMETRY` is pinned in the environment; nothing here can change it. */
  env_overridden: boolean;
  endpoint_configured: boolean;
  pending_events: number;
  privacy_doc: string;
  /** Consent is install-wide, so only the admin may answer. */
  can_change: boolean;
  /** The admin has been shown the notice. An unanswered install sends usage
   * summaries only once this is true; before, only the install count. */
  notice_shown: boolean;
  disclosure: TelemetryDisclosure;
}

// ── Chat ──

export interface ChatAgentOption {
  key: string;
  label: string;
  /** True for sentinels that open a model list ("openrouter:", "custom:")
   *  rather than naming a startable model. Sent explicitly because the key's
   *  shape doesn't tell you — "ollama:" also ends in a colon but IS startable. */
  picker?: boolean;
  /** Whether this machine can actually run it: no Ollama server and no
   *  installed CLI bridge are both false. Absent when the backend could not
   *  probe, which reads as "offer it" — never as "unavailable". */
  ready?: boolean;
  /** The sentence behind `ready`, naming the fix ("not installed — npm
   *  install -g @github/copilot"). Shown on the row that cannot be picked. */
  detail?: string;
}

/** A saved OpenAI-compatible endpoint (Venice AI, Together, local vLLM, ...). */
export interface CustomProvider {
  name: string;
  base_url: string;
  has_key: boolean;
}

export interface ChatOptionsResponse {
  agents: ChatAgentOption[];
  custom_providers: CustomProvider[];
  default_agent: string;
}

export interface OpenRouterModelOption {
  slug: string;
  name: string;
  context_length: number;
  prompt_price: number;
  completion_price: number;
}

/** A domain Agent a session can be bound to. Every Agent is chattable. */
export interface AgentBindingOption {
  slug: string;
  name: string;
  description: string;
  when_to_consult: string;
  /** The model it answers on unless the user overrides one — its own default. */
  agent_key: string;
}

export interface SessionOptionsResponse extends ChatOptionsResponse {
  servers: string[];
  agent_bindings: AgentBindingOption[];
}

/** Mirrors condor/runtime/models.py SessionInfo. */
export interface SessionInfo {
  key: string;
  agent_key: string;
  user_id: number | null;
  /** Originating frontend: "tg" | "web" | "mcp". */
  surface: string;
  slot: string;
  server_name: string | null;
  /** The bound Agent pinned this server; the chat cannot change it. */
  server_pinned: boolean;
  is_busy: boolean;
  alive: boolean;
  created_at: string;
  last_prompt_at: string | null;
  /** Bound domain Agent, or "" for the plain assistant. */
  agent_slug: string;
  /** Display name of whoever is answering. */
  label: string;
  /** Durable conversation behind this session. Outlives it. */
  conversation_id: string;
}

// ── Conversations ──
//
// A session is the live subprocess; a conversation is what was said. The
// second outlives the first, so this — not localStorage — is the source of
// truth for a transcript.

export interface ConversationMeta {
  id: string;
  user_id: number;
  /** Where it was born: "tg" | "web" | "mcp". */
  surface: string;
  title: string;
  agent_key: string;
  agent_slug: string;
  server_name: string | null;
  created_at: string;
  updated_at: string;
  turn_count: number;
  last_snippet: string;
  /** Put away by its owner; listed under "Archived". Absent on older servers. */
  archived?: boolean;
  /** Set once this conversation has been shared (FEAT-054); "" if never. The
   *  delete token that revokes the share is deliberately not here — it never
   *  crosses the API boundary. */
  share_id?: string;
  share_revision?: number;
  shared_at?: string | null;
  /** Running token total (FEAT-120). `{}` or absent on a conversation older
   *  than the measurement, which reads as "not measured", not as zero. */
  usage?: Partial<TokenUsage>;
}

/**
 * What a model read and wrote — the backend's `TokenUsage.to_dict()`.
 *
 * `input_tokens` is inclusive of cache on every backend, so `total_tokens` is
 * everything read and written; the two `cache_*` counters are subsets of it.
 * `cost_usd` is an estimate at API prices, never a spend — a Claude
 * subscription is not billed per token — and `unpriced_turns` counts the runs
 * no price was known for (a local model), which makes the cost a lower bound.
 * The `context_*` pair is the latest reading, not a sum.
 */
export interface TokenUsage {
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  cost_usd: number;
  unpriced_turns: number;
  context_used: number | null;
  context_size: number | null;
  total_tokens: number;
}

export interface ConversationTurn {
  /** "user" | "assistant" | "system". */
  role: string;
  text: string;
  thought: string;
  tool_calls: { id?: string; title?: string; status?: string }[];
  /** System entries only: "switch" | "error" | "delegation" | "resume" |
   *  "notification". Same union as the backend's `TurnEntry.kind`. */
  kind: string;
  ts: number;
  /**
   * Who produced this turn — the backend's `TurnEntry` attribution, mirrored
   * here rather than dropped.
   *
   * It lives on the turn because the conversation's meta is last-write-wins: a
   * chat that hands over mid-way would otherwise credit its whole history to
   * whoever answered last, which is exactly what the transcript used to do.
   * `agent_key` is the model, `agent_slug` the bound Agent with `""` meaning
   * the default one, Condor. Both empty is a turn written before attribution
   * existed — unattributed, not "Condor". Optional because a stored line older
   * than the field parses without it.
   */
  agent_key?: string;
  agent_slug?: string;
  /** Assistant turns: how the stream ended; "" or absent = never reported. */
  stop_reason?: string;
  /**
   * User turns: what was handed over with the words (FEAT-098).
   *
   * The reference and never the payload — an id under this conversation's own
   * `attachments/` directory, its type and its size. The bytes come from the
   * bearer-guarded GET beside it, which is why they are fetched into an object
   * URL rather than pointed at by an `<img src>`. Absent on every turn recorded
   * before this existed, and on every turn that carried nothing.
   */
  attachments?: ConversationAttachment[];
  /**
   * The order the run happened in, as the recorder kept it (ARCH-330).
   *
   * A step is either a stretch of reasoning or a call, and a call step *names*
   * an entry of `tool_calls` rather than repeating it — so the detail has one
   * home and the two can never disagree. Absent or empty on every turn
   * recorded before this existed, which means "the order was not kept", not
   * "the agent did nothing": the flat fields are the fallback then.
   */
  events?: ConversationRunStep[];
}

/**
 * One step of a turn's run: reasoning, or a call named by its id.
 *
 * Deliberately not a discriminated union. This is wire data whose `type` a
 * newer backend is free to extend, and a union would let the compiler promise
 * a narrowing the JSON cannot honour; the reader tests the tag itself and
 * ignores a step it does not recognise.
 */
export interface ConversationRunStep {
  type: string;
  text?: string;
  id?: string;
}

/** One stored image on a turn. No filename: none is ever recorded. */
export interface ConversationAttachment {
  id: string;
  mime: string;
  bytes: number;
}

export interface ConversationDetail {
  meta: ConversationMeta;
  turns: ConversationTurn[];
}

/**
 * What one conversation created, and whether it could have recorded it
 * (FEAT-110).
 *
 * `predates_ledger` separates two answers that look identical on screen and are
 * not: *this conversation deployed nothing*, and *this conversation ran before
 * Condor wrote down what it did*. Every conversation older than FEAT-105 is the
 * second one, and telling a reader the first about it would be a confident lie.
 */
export interface ConversationDeployments {
  deployments: DeploymentRow[];
  predates_ledger: boolean;
}

// ── Sharing a conversation (FEAT-054) ──
//
// A separate surface from telemetry on purpose. Telemetry is anonymous counts
// the admin consents to once, install-wide; this is content, and only the
// person who said it can hand it over — every time, after seeing exactly what
// would be sent.

/** How many values each tier of the scrubber replaced. Every category is
 *  present, zeros included: an all-zero share is how a broken scrubber shows up,
 *  and that only reads as a signal if the zeros are reported. */
export type RedactionCounts = Record<string, number>;

export interface SharePreview {
  conversation_id: string;
  title: string;
  surface: string;
  agent_slug: string;
  agent_key: string;
  /** The scrubbed transcript, exactly as it would be sent. */
  turns: ConversationTurn[];
  counts: RedactionCounts;
  truncated: boolean;
  turns_omitted: number;
  revision: number;
  shared: boolean;
  share_id: string;
  shared_at: string | null;
}

export interface ShareReceipt {
  conversation_id: string;
  share_id: string;
  revision: number;
  shared_at: string;
  queued: boolean;
}

export interface SharedConversation {
  conversation_id: string;
  title: string;
  share_id: string;
  revision: number;
  shared_at: string | null;
  turn_count: number;
}

export interface SharingSettingsResponse {
  enabled: boolean;
  env_overridden: boolean;
  can_change: boolean;
  endpoint_configured: boolean;
  pending: number;
}

// ── Sharing every conversation, opt-in (FEAT-055) ──

/** Off = nothing leaves. Ask = the share button only, which is what everyone
 *  has by default. Always = finished conversations go on their own. */
export type SharingState = "off" | "explicit" | "always";

export interface SharingPreferenceResponse {
  state: SharingState;
  /** When Always was chosen, as a Unix timestamp. Conversations older than it
   *  are never swept — consent to a policy, not a licence over the archive. */
  opted_in_at: number;
  /** The install still permits sharing at all (no admin veto, no kill switch). */
  allowed: boolean;
  /** Always is on *and* the install permits it — the two can disagree. */
  sweeping: boolean;
}

export interface ConversationSharingStatus {
  conversation_id: string;
  excluded: boolean;
  /** The sweep would take this one, once it goes idle. What the chip renders. */
  covered: boolean;
  shared: boolean;
  shared_at: string | null;
}

export interface SwitchSessionRequest {
  agent_slug?: string;
  agent_key?: string;
  /** Move the conversation to this server. Also a respawn — the server is
   *  baked into the MCP subprocess at spawn. */
  server_name?: string;
  /** Short recap carried into the new session — the subprocess is replaced. */
  handoff?: string;
}

/** Agent key for a model served by a saved custom endpoint. Mirrors
 *  build_custom_agent_key() in condor/preferences.py. */
export function customAgentKey(provider: string, model: string): string {
  return `custom@${provider}:${model}`;
}

/** Inverse of customAgentKey; returns null for non-custom keys. */
export function parseCustomAgentKey(
  agentKey: string,
): { provider: string; model: string } | null {
  const colon = agentKey.indexOf(":");
  if (colon < 0) return null;
  const prefix = agentKey.slice(0, colon);
  if (!prefix.startsWith("custom@")) return null;
  return {
    provider: prefix.slice("custom@".length),
    model: agentKey.slice(colon + 1),
  };
}

// ── The running build ──

export interface AppEnvResponse {
  version: string;
  branch: string;
  python: string;
  os: string;
  arch: string;
  in_docker: boolean;
  /**
   * Which *process*, not just which code (FEAT-136). Unix seconds this backend
   * started, and the id it stamps its status files with — together they say
   * whether it has been restarted since a config was edited. Optional so an
   * older backend reads as "not reported".
   */
  process_started_at?: number;
  boot_id?: string;
}

/**
 * Whether the running process is older than the code on disk.
 *
 * A Condor update lands the new commit and rebuilds this bundle but does not
 * exec the server (`condor/updates/run.py`), so until someone relaunches it the
 * browser is new and the backend is old. Everything but `required` is absent
 * when nothing is owed.
 */
export interface RelaunchResponse {
  required: boolean;
  branch?: string;
  /** Short sha the process is still running. */
  from_commit?: string;
  /** Short sha on disk, waiting for the relaunch. */
  target_commit?: string;
  at?: number | null;
}

// ── Controller performance history ──

/** Everything the history route accepts except the two the walk owns. */
export interface ControllerPerformanceHistoryQuery {
  bot_name?: string;
  controller_id?: string;
  start_time?: string;
  end_time?: string;
  interval?: string;
}

/** A whole history, assembled from however many pages it took. */
export interface ControllerPerformanceHistoryAllResponse extends ControllerPerformanceHistoryResponse {
  /** How many requests were issued. */
  pages: number;
  /** True when a cap or a failure ended the walk before the history ran out. */
  truncated: boolean;
  /** Why it stopped — `"complete"` is the only one that means "this is all of it". */
  outcome: WalkOutcome;
}

function fetchControllerPerformanceHistoryPage(
  server: string,
  params: ControllerPerformanceHistoryQuery & {
    limit?: number;
    cursor?: string;
  } = {},
  init?: RequestInit,
) {
  return apiFetch<ControllerPerformanceHistoryResponse>(
    `/api/v1/servers/${encodeURIComponent(server)}/controller-performance/history${query(params)}`,
    init,
  );
}

/**
 * The whole history a query describes, walked page by page.
 *
 * One request answers with at most `limit` ROWS, and the route caps `limit` at
 * 1000 (CORR-260) — but the sampler writes one row per controller per dump, so
 * for a fleet of N controllers those 1000 rows are only 1000/N instants. Both
 * charts used to issue that single request and never look at `next_cursor`, so
 * the visible window silently collapsed as controllers were added: ten
 * controllers at five-minute dumps drew eight hours however far back the bots
 * actually went (CORR-237). The cursor is the only way to ask for more, and
 * since CORR-259 the route actually forwards it.
 *
 * **The interval is bound once, here, and every page carries that same value.**
 * It is not a detail: `pickSamplingInterval` chooses a resolution from how long
 * the fleet has been running (PERF-238), and a follow-up page fetched at a
 * different resolution would splice two resolutions into one series — a line
 * whose left half is hourly and whose right half is five-minutely, with no
 * visible seam. `params` is spread into every request unchanged and only
 * `limit`/`cursor` vary between pages, which is what makes that true by
 * construction rather than by discipline.
 *
 * The result is shape-compatible with a single page — same `snapshots`, same
 * `interval` — because the shared socket merges live frames into whatever these
 * queries cached (`mergeIntoMatchingQueries`) by spreading it. It adds only
 * `pages`/`truncated`/`outcome`, and `next_cursor` becomes "where a resumed
 * walk would continue", which is null exactly when the history ran out.
 */
async function fetchControllerPerformanceHistoryAll(
  server: string,
  params: ControllerPerformanceHistoryQuery = {},
  opts: {
    pageSize?: number;
    maxRows?: number;
    maxPages?: number;
    signal?: AbortSignal;
  } = {},
): Promise<ControllerPerformanceHistoryAllResponse> {
  let first: ControllerPerformanceHistoryResponse | undefined;

  const walk = await collectCursorPages<ControllerPerformanceSnapshot>(
    async ({ limit, cursor }) => {
      const page = await fetchControllerPerformanceHistoryPage(
        server,
        { ...params, limit, cursor },
        { signal: opts.signal },
      );
      first ??= page;
      return {
        rows: page.snapshots ?? [],
        nextCursor: page.next_cursor ?? null,
      };
    },
    {
      pageSize: opts.pageSize,
      maxRows: opts.maxRows,
      maxPages: opts.maxPages,
      signal: opts.signal,
      // Pages overlap when the newest one is being appended to as it is read.
      // Keyed on bot + controller + timestamp, because a bare controller id is
      // a config id two bots can share (CORR-241) and their rows land on one
      // shared dump timestamp.
      dedupeKey: (snap) => `${controllerKey(snap)}:${snap.timestamp}`,
    },
  );

  return {
    snapshots: walk.rows,
    next_cursor: walk.nextCursor,
    interval: first?.interval ?? params.interval ?? "5m",
    server_online: first?.server_online,
    error_hint: first?.error_hint,
    pages: walk.pages,
    truncated: walk.truncated,
    outcome: walk.outcome,
  };
}

/**
 * The fleet's history, fetched **one controller at a time** (FEAT-089).
 *
 * The route this wraps looks like it takes a fleet and returns a fleet's
 * history, and it does not: upstream's downsampler buckets by *time only*, so a
 * request that spans several controllers keeps one row per bucket and silently
 * drops the rest. Measured against a real 12-controller fleet over one window,
 * the same query answers with 12 of 12 controllers at `5m` and 11 of 12 at
 * `1h` — and `samplingIntervalSince` picks `15m` or coarser for any fleet older
 * than ~3.5 days (PERF-238). So the fleet chart has been quietly missing
 * controllers on every long-lived fleet, forward-filling whatever it happened
 * to receive.
 *
 * Binding `controller_id` fixes it at the source: each bucket then holds only
 * that controller's rows, so nothing is dropped at any interval. The same 12
 * controllers at `1h` come back complete in 912 rows and 1.28 MB — against
 * ~104k rows for the same span at `5m`, which is what asking for the finest
 * interval instead would cost.
 *
 * `bot_name` is bound too, because a controller id is a *config* id two bots
 * can share (CORR-241).
 *
 * The result is shape-compatible with the single-query walk it replaces —
 * same `snapshots`, same `interval` — because the shared socket merges live
 * frames into whatever these queries cached by spreading it. `truncated` is
 * true if *any* controller's walk was cut short: a fleet series missing one
 * controller's oldest end is a partial fleet series.
 */
export async function fetchControllerPerformanceHistoryByController(
  server: string,
  controllers: readonly { bot_name: string; controller_id: string }[],
  params: ControllerPerformanceHistoryQuery = {},
  opts: {
    pageSize?: number;
    /** Rows per controller. One page covers `HISTORY_POINT_BUDGET` instants. */
    maxRows?: number;
    maxPages?: number;
    signal?: AbortSignal;
    concurrency?: number;
  } = {},
): Promise<ControllerPerformanceHistoryAllResponse> {
  const { concurrency: requested, ...walkOpts } = opts;
  const targets = controllers.filter((c) => c.controller_id);
  if (targets.length === 0) {
    return {
      snapshots: [], next_cursor: null, interval: params.interval ?? "5m",
      pages: 0, truncated: false, outcome: "complete",
    };
  }

  const results: ControllerPerformanceHistoryAllResponse[] = [];
  // Bounded rather than all at once: these are sequential page walks against
  // one API that is also serving the live fleet, and a 30-controller fleet
  // opening 30 simultaneous walks is a self-inflicted outage.
  const concurrency = Math.max(1, requested ?? 4);
  for (let i = 0; i < targets.length; i += concurrency) {
    results.push(
      ...(await Promise.all(
        targets.slice(i, i + concurrency).map((c) =>
          fetchControllerPerformanceHistoryAll(
            server,
            { ...params, bot_name: c.bot_name, controller_id: c.controller_id },
            walkOpts,
          ),
        ),
      )),
    );
  }

  return {
    snapshots: results.flatMap((r) => r.snapshots),
    // Per-controller cursors cannot be merged into one, and nothing resumes
    // this walk: `refreshControllerHistory` tails by `start_time`, not by
    // cursor. Saying null would claim the history ran out, so `truncated`
    // carries that fact instead.
    next_cursor: null,
    interval: results[0]?.interval ?? params.interval ?? "5m",
    server_online: results.find((r) => r.server_online === false)?.server_online,
    error_hint: results.find((r) => r.error_hint)?.error_hint,
    pages: results.reduce((sum, r) => sum + r.pages, 0),
    truncated: results.some((r) => r.truncated),
    outcome:
      results.find((r) => r.outcome === "error")?.outcome ??
      results.find((r) => r.outcome !== "complete")?.outcome ??
      "complete",
  };
}

// ── The shared performance surface (FEAT-087) ──

/** Everything `/performance/history` accepts except the two the walk owns. */
export interface PerformanceHistoryQuery {
  subject: PerfSubject;
  bot_name?: string;
  controller_id?: string;
  executor_id?: string;
  executor_type?: string;
  account_name?: string;
  connector_name?: string;
  trading_pair?: string;
  start_time?: string;
  end_time?: string;
  interval?: string;
}

/** A whole performance history, assembled from however many pages it took. */
export interface PerformanceHistoryAllResponse extends PerformanceHistoryResponse {
  pages: number;
  truncated: boolean;
  outcome: WalkOutcome;
}

function fetchPerformanceHistoryPage(
  server: string,
  params: PerformanceHistoryQuery & { limit?: number; cursor?: string },
  init?: RequestInit,
) {
  return apiFetch<PerformanceHistoryResponse>(
    `/api/v1/servers/${encodeURIComponent(server)}/performance/history${query(params)}`,
    init,
  );
}

/**
 * The whole history a performance query describes, walked page by page.
 *
 * The same bounded walk the controller history uses, for the same reasons: one
 * request answers with at most `limit` rows, the route caps `limit` at 1000,
 * and dropping `next_cursor` silently collapses the visible window (CORR-237).
 * The interval is bound once here and every page carries it, so a follow-up
 * page cannot splice a second resolution into one line.
 *
 * **A server without the route ends the walk on the first page**, with
 * `supported: false` and no rows. That is not an error and not a short page to
 * retry: the route does not exist, and the caller draws its derived series.
 */
export async function fetchPerformanceHistoryAll(
  server: string,
  params: PerformanceHistoryQuery,
  opts: { pageSize?: number; maxRows?: number; maxPages?: number; signal?: AbortSignal } = {},
): Promise<PerformanceHistoryAllResponse> {
  let first: PerformanceHistoryResponse | undefined;

  const walk = await collectCursorPages<PerformanceSnapshot>(
    async ({ limit, cursor }) => {
      const page = await fetchPerformanceHistoryPage(
        server,
        { ...params, limit, cursor },
        { signal: opts.signal },
      );
      first ??= page;
      // An unsupported route has no next page and never will. Reporting no
      // cursor ends the walk on this one request rather than on the row cap.
      return {
        rows: page.supported === false ? [] : (page.snapshots ?? []),
        nextCursor: page.supported === false ? null : (page.next_cursor ?? null),
      };
    },
    {
      pageSize: opts.pageSize,
      maxRows: opts.maxRows,
      maxPages: opts.maxPages,
      signal: opts.signal,
      // Pages overlap when the newest one is being appended to as it is read.
      // Keyed on the scope joined to the instant — one row per scope per dump.
      dedupeKey: (row) => `${row.bot_name ?? ""}:${row.scope_id}:${row.timestamp}`,
    },
  );

  return {
    snapshots: walk.rows,
    next_cursor: walk.nextCursor,
    interval: first?.interval ?? params.interval ?? "5m",
    subject: params.subject,
    supported: first?.supported ?? true,
    server_online: first?.server_online,
    error_hint: first?.error_hint,
    pages: walk.pages,
    truncated: walk.truncated,
    outcome: walk.outcome,
  };
}

// ── API functions ──

/** One approval still waiting on this user, as `GET /api/v1/confirmations` lists it. */
export interface PendingConfirmation {
  id: string;
  /** The conversation that asked, so the prompt renders where the click belongs. */
  slot_id: string;
  summary: string;
  origin: string;
  /** What the call leaves behind (a controller overwrite's impact), or "". */
  detail?: string;
  expires_at: number;
  /** Seconds until the runtime denies it, measured on the server's clock. */
  expires_in?: number;
  /** The bare tool name the gate judged. */
  tool?: string;
  /** Its arguments, or null when they could not be read. */
  input?: Record<string, unknown> | null;
}

export const api = {
  getServers: () => apiFetch<ServerInfo[]>("/api/v1/servers"),

  /** Build identity — shown to the user when they file an issue. */
  getEnv: () => apiFetch<AppEnvResponse>("/api/v1/meta/env"),

  /** Whether an update has landed that this process is not running yet. */
  getRelaunch: () => apiFetch<RelaunchResponse>("/api/v1/meta/relaunch"),

  getPortfolio: (server: string, refresh = false) =>
    apiFetch<PortfolioResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/portfolio${refresh ? "?refresh=true" : ""}`,
    ),

  getPortfolioHistory: (server: string, range = "1D", breakdown = false) =>
    apiFetch<PortfolioHistoryResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/portfolio/history?range=${encodeURIComponent(range)}${breakdown ? "&breakdown=true" : ""}`,
    ),

  getBots: (server: string) =>
    apiFetch<BotsPageResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/bots`,
    ),

  getBot: (server: string, botId: string) =>
    apiFetch<BotDetail>(
      `/api/v1/servers/${encodeURIComponent(server)}/bots/${encodeURIComponent(botId)}`,
    ),

  getBotOrders: (server: string, botId: string) =>
    apiFetch<BotOrdersResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/bots/${encodeURIComponent(botId)}/orders`,
    ),

  getVenuePositions: (server: string, connector = "") =>
    apiFetch<{ positions: VenuePosition[] }>(
      `/api/v1/servers/${encodeURIComponent(server)}/venue-positions${
        connector ? `?connector=${encodeURIComponent(connector)}` : ""
      }`,
    ),

  getAvailableConfigs: (server: string) =>
    apiFetch<AvailableControllersResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/configs`,
    ),

  getConfigDetail: (server: string, configId: string) =>
    apiFetch<ControllerConfigDetail>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/configs/${encodeURIComponent(configId)}`,
    ),

  updateConfig: (
    server: string,
    configId: string,
    data: Record<string, unknown>,
  ) =>
    apiFetch<{ updated: boolean }>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/configs/${encodeURIComponent(configId)}`,
      {
        method: "PUT",
        body: JSON.stringify(data),
      },
    ),

  updateBotControllerConfig: (
    server: string,
    botName: string,
    configId: string,
    data: Record<string, unknown>,
  ) =>
    apiFetch<{ updated: boolean }>(
      `/api/v1/servers/${encodeURIComponent(server)}/bots/${encodeURIComponent(botName)}/controllers/${encodeURIComponent(configId)}/config`,
      {
        method: "PUT",
        body: JSON.stringify(data),
      },
    ),

  updateConfigYaml: (server: string, configId: string, yamlContent: string) =>
    apiFetch<{ updated: boolean }>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/configs/${encodeURIComponent(configId)}`,
      {
        method: "PUT",
        body: JSON.stringify({ yaml_content: yamlContent }),
      },
    ),

  getControllerConfigTemplate: (
    server: string,
    controllerType: string,
    controllerName: string,
  ) =>
    apiFetch<Record<string, unknown>>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/${encodeURIComponent(controllerType)}/${encodeURIComponent(controllerName)}/template`,
    ),

  createControllerConfig: (
    server: string,
    configId: string,
    data: Record<string, unknown>,
  ) =>
    apiFetch<{ created: boolean; config_id: string }>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/configs`,
      {
        method: "POST",
        body: JSON.stringify({ ...data, id: configId }),
      },
    ),

  deleteControllerConfig: (server: string, configId: string) =>
    apiFetch<{ deleted: boolean }>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/configs/${encodeURIComponent(configId)}`,
      {
        method: "DELETE",
      },
    ),

  deleteController: (
    server: string,
    controllerType: string,
    controllerName: string,
  ) =>
    apiFetch<{ deleted: boolean }>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/${encodeURIComponent(controllerType)}/${encodeURIComponent(controllerName)}`,
      { method: "DELETE" },
    ),

  getControllerSource: (
    server: string,
    controllerType: string,
    controllerName: string,
  ) =>
    apiFetch<ControllerSourceResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/${encodeURIComponent(controllerType)}/${encodeURIComponent(controllerName)}/source`,
    ),

  updateControllerSource: (
    server: string,
    controllerType: string,
    controllerName: string,
    source: string,
  ) =>
    apiFetch<{ updated: boolean }>(
      `/api/v1/servers/${encodeURIComponent(server)}/controllers/${encodeURIComponent(controllerType)}/${encodeURIComponent(controllerName)}/source`,
      { method: "PUT", body: JSON.stringify({ source }) },
    ),

  deployBot: (server: string, data: DeployBotRequest) =>
    apiFetch<Record<string, unknown>>(
      `/api/v1/servers/${encodeURIComponent(server)}/bots/deploy`,
      {
        method: "POST",
        body: JSON.stringify(data),
      },
    ),

  stopBot: (server: string, botName: string) =>
    apiFetch<Record<string, unknown>>(
      `/api/v1/servers/${encodeURIComponent(server)}/bots/${encodeURIComponent(botName)}/stop`,
      { method: "POST" },
    ),

  stopControllers: (
    server: string,
    botName: string,
    controllerNames: string[],
  ) =>
    apiFetch<Record<string, unknown>>(
      `/api/v1/servers/${encodeURIComponent(server)}/bots/${encodeURIComponent(botName)}/controllers/stop`,
      {
        method: "POST",
        body: JSON.stringify({ controller_names: controllerNames }),
      },
    ),

  startControllers: (
    server: string,
    botName: string,
    controllerNames: string[],
  ) =>
    apiFetch<Record<string, unknown>>(
      `/api/v1/servers/${encodeURIComponent(server)}/bots/${encodeURIComponent(botName)}/controllers/start`,
      {
        method: "POST",
        body: JSON.stringify({ controller_names: controllerNames }),
      },
    ),

  /** One page of controller performance history. Charts want the whole thing — see below. */
  getControllerPerformanceHistory: fetchControllerPerformanceHistoryPage,

  /**
   * Every page of controller performance history, at one constant interval.
   *
   * What the charts call: a single page is at most 1000 rows, and rows are per
   * controller, so one request is a window that shrinks as the fleet grows
   * (CORR-237).
   */
  getControllerPerformanceHistoryAll: fetchControllerPerformanceHistoryAll,

  /**
   * The fleet's history, one controller at a time — the only way to get all of
   * them at an interval coarser than `5m` (FEAT-089).
   */
  getControllerPerformanceHistoryByController:
    fetchControllerPerformanceHistoryByController,

  /**
   * Whether this server serves `/performance/history` (FEAT-087).
   *
   * One request per server, cached server-side with the other per-server data,
   * so every chart on the page shares one answer and a tree click costs
   * nothing.
   */
  getPerformanceCapability: (server: string) =>
    apiFetch<PerformanceCapabilityResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/performance/capability`,
    ),

  /** One scope's sampled performance series, for either population (FEAT-087). */
  getPerformanceHistory: fetchPerformanceHistoryAll,

  getBotRuns: (
    server: string,
    params: {
      bot_name?: string;
      run_status?: string;
      deployment_status?: string;
      limit?: number;
      offset?: number;
    } = {},
  ) => {
    return apiFetch<BotRunsResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/bot-runs${query(params)}`,
    );
  },

  /**
   * The controllers of every finished run.
   *
   * One upstream call for the whole terminated population — the latest
   * snapshot of every controller of every bot the API has ever orchestrated —
   * joined to the runs and cached warm server-side, so walking the Terminated
   * tree costs nothing.
   */
  getTerminatedControllers: (server: string) =>
    apiFetch<TerminatedControllersResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/terminated/controllers`,
    ),

  /**
   * One finished run's curve, walked once by Condor and cached for ever.
   *
   * Immutable by construction — the bot has stopped — so the caller should tell
   * react-query so: `staleTime: Infinity`. The first open pays one walk behind
   * a spinner; every one after it is a file open.
   */
  getRunHistory: (
    server: string,
    botName: string,
    deployedAt: string,
    /** The run's archived database, for a run older than the snapshot table. */
    dbPath?: string | null,
  ) => {
    const qs = new URLSearchParams({ bot_name: botName, deployed_at: deployedAt });
    if (dbPath) qs.set("db_path", dbPath);
    return apiFetch<RunHistoryResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/terminated/history?${qs}`,
    );
  },

  deleteBotRun: (server: string, botRunId: number) =>
    apiFetch<{ deleted: boolean }>(
      `/api/v1/servers/${encodeURIComponent(server)}/bot-runs/${botRunId}`,
      {
        method: "DELETE",
      },
    ),

  getExecutors: (
    server: string,
    params?: {
      executor_type?: string;
      trading_pair?: string;
      status?: string;
      controller_id?: string;
      limit?: number;
    },
  ) => {
    return apiFetch<ExecutorInfo[]>(
      `/api/v1/servers/${encodeURIComponent(server)}/executors${query(params ?? {})}`,
    );
  },

  getExecutorsSummary: (server: string, period: string) =>
    apiFetch<ExecutorPeriodSummary>(
      `/api/v1/servers/${encodeURIComponent(server)}/executors/summary?period=${encodeURIComponent(period)}`,
    ),

  getExecutorsPage: (
    server: string,
    params: {
      cursor?: string;
      limit?: number;
      executor_type?: string;
      trading_pair?: string;
      status?: string;
      controller_id?: string;
    } = {},
  ) => {
    return apiFetch<{ executors: ExecutorInfo[]; next_cursor: string | null }>(
      `/api/v1/servers/${encodeURIComponent(server)}/executors/page${query({ ...params, limit: params.limit ?? 50 })}`,
    );
  },

  // No `controller_id`: the create route reads only these three fields, so an
  // id sent here would be dropped and the executor would come back under the
  // trading API's `main` default anyway. See `run-attribution.ts`.
  createExecutor: (
    server: string,
    data: {
      executor_type: string;
      config: Record<string, unknown>;
      account_name?: string;
    },
  ) =>
    apiFetch<{ status: string; executor_id: string }>(
      `/api/v1/servers/${encodeURIComponent(server)}/executors`,
      { method: "POST", body: JSON.stringify(data) },
    ),

  stopExecutor: (server: string, executorId: string, keepPosition = false) =>
    apiFetch<{ status: string; result: unknown }>(
      `/api/v1/servers/${encodeURIComponent(server)}/executors/${encodeURIComponent(executorId)}/stop?keep_position=${keepPosition}`,
      { method: "POST" },
    ),

  getPositionsHeld: (server: string) =>
    apiFetch<PositionsResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/executors/positions`,
    ),

  clearPositionHeld: (
    server: string,
    connector: string,
    pair: string,
    controllerId?: string,
  ) => {
    const params = controllerId
      ? `?controller_id=${encodeURIComponent(controllerId)}`
      : "";
    return apiFetch<{ status: string }>(
      `/api/v1/servers/${encodeURIComponent(server)}/executors/positions/${encodeURIComponent(connector)}/${encodeURIComponent(pair)}${params}`,
      { method: "DELETE" },
    );
  },

  getConsolidatedPositions: (server: string) =>
    apiFetch<ConsolidatedPositionsResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/positions`,
    ),

  getConnectedExchanges: (server: string) =>
    apiFetch<string[]>(
      `/api/v1/servers/${encodeURIComponent(server)}/market/connected-exchanges`,
    ),

  /** Venues the trade panel can offer, with the traits each UI decision rests on. */
  getVenues: (server: string) =>
    apiFetch<{ venues: WireVenue[] }>(
      `/api/v1/servers/${encodeURIComponent(server)}/market/venues`,
    ).then((r) =>
      (r.venues ?? []).map((v) => ({
        name: v.name,
        hummingbotMarketData: !!v.hummingbot_market_data,
        clmmLp: !!v.clmm_lp,
        geckoCandles: !!v.gecko_candles,
        credentialed: v.credentialed ?? true,
      })),
    ),

  getDexPool: (server: string, connector: string, pair: string) =>
    apiFetch<DexPoolInfo>(
      `/api/v1/servers/${encodeURIComponent(server)}/market/dex-pool?connector=${encodeURIComponent(connector)}&trading_pair=${encodeURIComponent(pair)}`,
    ),

  /** Pools to browse, from GeckoTerminal (by chain) or Gateway CLMM (by connector). */
  getDexPools: (server: string, q: PoolQuery): Promise<PoolPage> => {
    const params = new URLSearchParams({ source: q.source });
    if (q.network) params.set("network", q.network);
    if (q.view) params.set("view", q.view);
    if (q.connector) params.set("connector", q.connector);
    if (q.query) params.set("query", q.query);
    if (q.dexes?.length) params.set("dexes", q.dexes.join(","));
    params.set("limit", String(q.limit ?? 20));
    params.set("page", String(q.page ?? 1));
    return apiFetch<{
      pools: PoolSummary[];
      has_more?: boolean;
      upstream?: DexUpstream;
    }>(
      `/api/v1/servers/${encodeURIComponent(server)}/dex/pools?${params}`,
    ).then((r) => ({
      pools: r.pools ?? [],
      has_more: !!r.has_more,
      upstream: r.upstream,
    }));
  },

  /**
   * The chains the pool browser can offer: the intersection of what this Gateway
   * is configured for and what GeckoTerminal indexes. Asked of the server rather
   * than hardcoded, so a chain the operator adds to Gateway shows up on its own.
   */
  getDexChains: (server: string) =>
    apiFetch<{ chains: DexChain[] }>(
      `/api/v1/servers/${encodeURIComponent(server)}/dex/chains`,
    ).then((r) => r.chains ?? []),

  /** The venues a chain has, so the dex filter offers what exists, not a guess. */
  getDexVenues: (server: string, network: string) =>
    apiFetch<{ dexes: DexVenue[] }>(
      `/api/v1/servers/${encodeURIComponent(server)}/dex/dexes?network=${encodeURIComponent(network)}`,
    ).then((r) => r.dexes ?? []),

  /**
   * Several pools by address, for the favourites view. A favourite is a saved
   * address, so its TVL and volume are re-read rather than replayed from
   * whenever it was starred.
   */
  getDexPoolsByAddress: (
    server: string,
    network: string,
    addresses: string[],
  ): Promise<PoolPage> =>
    apiFetch<{ pools: PoolSummary[]; upstream?: DexUpstream }>(
      `/api/v1/servers/${encodeURIComponent(server)}/dex/pools-by-address?network=${encodeURIComponent(network)}&addresses=${encodeURIComponent(addresses.join(","))}`,
    ).then((r) => ({
      pools: r.pools ?? [],
      has_more: false,
      upstream: r.upstream,
    })),

  /**
   * Whether GeckoTerminal is currently throttling Condor.
   *
   * Reads process-local counters only, so polling it while a cooldown banner
   * counts down costs nothing of the budget the banner is waiting on.
   */
  getDexUpstream: (server: string) =>
    apiFetch<DexUpstream>(
      `/api/v1/servers/${encodeURIComponent(server)}/dex/upstream`,
    ),

  /**
   * Make sure Gateway's token list holds a pool's two tokens.
   *
   * Gateway resolves a swap by mint address on its own, but not a *balance*: it
   * skips token accounts whose mint is not on the list, so an unregistered token
   * reads as 0 and the panel greys out its percentage presets. Called when a pool
   * opens rather than when an order is sent, and idempotent server-side, so
   * re-opening the same pool costs nothing.
   */
  ensureDexTokens: (server: string, network: string, addresses: string[]) =>
    apiFetch<{ tokens: Record<string, DexTokenVerdict> }>(
      `/api/v1/servers/${encodeURIComponent(server)}/dex/tokens`,
      { method: "POST", body: JSON.stringify({ network, addresses }) },
    ),

  /**
   * Register one token because the user asked to, where the automatic ensure
   * only reported. Retries a `failed` verdict outright; on `symbol_taken` the
   * answer names the ticker's current holder, and a second call with
   * `replace: true` deletes that holder and registers this token in its place.
   */
  addDexToken: (
    server: string,
    network: string,
    address: string,
    symbol?: string,
    replace?: boolean,
  ) =>
    apiFetch<{ verdict: DexTokenVerdict; conflict: DexTokenConflict | null }>(
      `/api/v1/servers/${encodeURIComponent(server)}/dex/tokens/add`,
      {
        method: "POST",
        body: JSON.stringify({ network, address, symbol, replace }),
      },
    ),

  /** One pool by address, so /dex/{network}/{address} renders from the URL alone. */
  getDexPoolByAddress: (server: string, address: string, network: string) =>
    apiFetch<PoolSummary>(
      `/api/v1/servers/${encodeURIComponent(server)}/dex/pools/${encodeURIComponent(address)}?network=${encodeURIComponent(network)}`,
    ),

  /**
   * A pool's liquidity bins, for the depth column beside its chart. Answers
   * `available: false` with a reason rather than failing: a venue Condor cannot
   * read bins from is something to say, not an error to raise.
   */
  getPoolBins: (
    server: string,
    address: string,
    network: string,
    connector: string,
  ) =>
    apiFetch<PoolBins>(
      `/api/v1/servers/${encodeURIComponent(server)}/dex/pools/${encodeURIComponent(address)}/bins?network=${encodeURIComponent(network)}&connector=${encodeURIComponent(connector)}`,
    ),

  getPrice: (server: string, connector: string, pair: string) =>
    apiFetch<MarketPrice>(
      `/api/v1/servers/${encodeURIComponent(server)}/market/prices?connector=${encodeURIComponent(connector)}&trading_pair=${encodeURIComponent(pair)}`,
    ),

  getRates: (server: string, tradingPairs: string[], connector?: string) =>
    apiFetch<{ rates: Record<string, number | null> }>(
      `/api/v1/servers/${encodeURIComponent(server)}/market/rates`,
      {
        method: "POST",
        body: JSON.stringify({ trading_pairs: tradingPairs, connector }),
      },
    ),

  getTradingRules: (server: string, connector: string) =>
    apiFetch<TradingRulesResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/market/trading-rules?connector=${encodeURIComponent(connector)}`,
    ),

  getTickers: (server: string, connector: string) =>
    apiFetch<TickersResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/market/tickers?connector=${encodeURIComponent(connector)}`,
    ),

  getOrderBook: (server: string, connector: string, pair: string, depth = 20) =>
    apiFetch<OrderBookResponse>(
      `/api/v1/servers/${encodeURIComponent(server)}/market/order-book?connector=${encodeURIComponent(connector)}&trading_pair=${encodeURIComponent(pair)}&depth=${depth}`,
    ),

  getCandles: (
    server: string,
    connector: string,
    pair: string,
    interval = "1m",
    limit = 1000,
    startTime?: number,
    endTime?: number,
    poolAddress?: string,
  ) => {
    let url = `/api/v1/servers/${encodeURIComponent(server)}/market/candles?connector=${encodeURIComponent(connector)}&trading_pair=${encodeURIComponent(pair)}&interval=${encodeURIComponent(interval)}&limit=${limit}`;
    if (startTime) url += `&start_time=${startTime}`;
    if (endTime) url += `&end_time=${endTime}`;
    // DEX/LP executors: the pool address routes the backend to GeckoTerminal,
    // since these connectors have no CEX candle feed.
    if (poolAddress) url += `&pool_address=${encodeURIComponent(poolAddress)}`;
    return apiFetch<CandleData[]>(url);
  },

  // Resolve a token address → ticker (GeckoTerminal). Not server-scoped; used to
  // render LP/DEX pairs, which are stored as `<address>-<quote>`.
  getTokenSymbol: (mint: string, network?: string) =>
    apiFetch<{ mint: string; symbol: string }>(
      `/api/v1/market/token-symbol?mint=${encodeURIComponent(mint)}${network ? `&network=${encodeURIComponent(network)}` : ""}`,
    ),

  // ── Agents (identity + brain) ──

  getAgents: () => apiFetch<AgentSummary[]>("/api/v1/agents"),

  /**
   * Who owns which trading, and what their loop is doing (FEAT-096).
   *
   * Deliberately not `getAgents`, which fans out a performance fetch per
   * session of every strategy and is the most expensive read in the app. This
   * one makes no Hummingbot call at all, which is what lets `/bots` poll it.
   */
  getFleetMap: async (): Promise<FleetMapResult> => {
    const data = await apiFetch<{
      owners: FleetOwnerWire[];
      deeds?: DeedIndexWire;
      diagnostics?: FleetDiagnosticsWire;
    }>("/api/v1/agents/fleet-map");
    const owners: FleetOwner[] = (data.owners ?? []).map((owner) => ({
      runKey: owner.run_key,
      agentSlug: owner.agent_slug,
      agentName: owner.agent_name,
      strategySlug: owner.strategy_slug,
      strategyName: owner.strategy_name,
      namespace: owner.namespace,
      declaredBots: owner.declared_bots ?? [],
      agentIds: owner.agent_ids ?? [],
      live: owner.live
        ? {
            agentId: owner.live.agent_id,
            sessionNum: owner.live.session_num,
            status: owner.live.status,
            tickCount: owner.live.tick_count,
            lastTickAt: owner.live.last_tick_at,
            frequencySec: owner.live.frequency_sec,
            lastReadingAt: owner.live.last_reading_at ?? 0,
            lastSuccessfulActionAt: owner.live.last_successful_action_at ?? 0,
            lastTickDuration: owner.live.last_tick_duration ?? 0,
            lastAction: owner.live.last_action,
            lastDid: owner.live.last_did ?? null,
            lastError: owner.live.last_error,
          }
        : null,
    }));
    const deeds: DeedIndex = { bots: {}, since: data.deeds?.since ?? 0 };
    for (const [name, ref] of Object.entries(data.deeds?.bots ?? {})) {
      deeds.bots[name] = { runKey: ref.run_key, runId: ref.run_id ?? "", at: ref.at ?? 0 };
    }
    // Snake-cased through, like `VenueCondition` beside it: every field is one
    // word or an already-wire-shaped row, so there is no casing pass to get
    // wrong. An older backend sends no block at all and reads as the
    // unavailable host with no rows — which the view draws as *unknown*.
    const wire = data.diagnostics;
    const diagnostics: FleetDiagnostics = {
      host: {
        available: false,
        load_1m: 0,
        vcpus: 0,
        load_per_vcpu: 0,
        ...(wire?.host ?? {}),
      },
      api_lag: wire?.api_lag ?? [],
      venues: wire?.venues ?? [],
      callers: wire?.callers ?? [],
    };
    return { owners, deeds, diagnostics };
  },

  /**
   * Which venues are refusing us, and which agent spent the host's budget
   * (FEAT-138).
   *
   * Like `getFleetMap`, no Hummingbot call at all — one incremental read of a
   * local log — so a diagnostics view can poll it.
   */
  getVenueConditions: () =>
    apiFetch<VenueConditions>("/api/v1/agents/venue-conditions"),

  getAgent: (slug: string) =>
    apiFetch<AgentDetail>(`/api/v1/agents/${encodeURIComponent(slug)}`),

  /** Identity + the four libraries, for the panel behind a conversation. */
  getAgentBrain: (slug: string) =>
    apiFetch<AgentBrain>(`/api/v1/agents/${encodeURIComponent(slug)}/brain`),

  /** The agent's controllers, each with its verdict on `serverName`. */
  getAgentControllers: (slug: string, serverName: string) =>
    apiFetch<{
      agent: string;
      server_name: string;
      controllers: ControllerStatusRow[];
    }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/controllers?server_name=${encodeURIComponent(serverName)}`,
    ),

  /** Upload a controller where the server lacks it; `overwrite` replaces a
   *  drifted server copy (backed up first). */
  syncAgentController: (
    slug: string,
    name: string,
    serverName: string,
    overwrite = false,
  ) =>
    apiFetch<ControllerActionResult>(
      `/api/v1/agents/${encodeURIComponent(slug)}/controllers/${encodeURIComponent(name)}/sync`,
      {
        method: "POST",
        body: JSON.stringify({ server_name: serverName, overwrite }),
      },
    ),

  /** Save a style as a config on the server (`{name}__{sample}`). */
  uploadAgentControllerConfig: (
    slug: string,
    name: string,
    sample: string,
    serverName: string,
    overwrite = false,
  ) =>
    apiFetch<ControllerActionResult>(
      `/api/v1/agents/${encodeURIComponent(slug)}/controllers/${encodeURIComponent(name)}/configs/${encodeURIComponent(sample)}`,
      {
        method: "POST",
        body: JSON.stringify({ server_name: serverName, overwrite }),
      },
    ),

  getAgentControllerSource: (slug: string, name: string) =>
    apiFetch<{
      name: string;
      controller_type: string | null;
      description: string;
      shared: boolean;
      digest: string;
      source: string;
      styles: string[];
    }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/controllers/${encodeURIComponent(name)}/source`,
    ),

  getAgentControllerSample: (slug: string, name: string, sample: string) =>
    apiFetch<{ name: string; sample: string; yaml: string }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/controllers/${encodeURIComponent(name)}/configs/${encodeURIComponent(sample)}`,
    ),

  getAgentSkill: (slug: string, name: string) =>
    apiFetch<SkillBody>(
      `/api/v1/agents/${encodeURIComponent(slug)}/skills/${encodeURIComponent(name)}`,
    ),

  getAgentMemory: (slug: string, name: string) =>
    apiFetch<{ name: string; body: string }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/memories/${encodeURIComponent(name)}`,
    ),

  /** What this Agent learned *you* ask it for — the openers on an empty chat. */
  getAgentStarters: (slug: string) =>
    apiFetch<{ starters: StarterRow[] }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/starters`,
    ),

  /** Add a playbook to this Agent's own library. Publishing to the shared one
   *  is Condor's decision alone, so there is no `shared` flag to pass. */
  createAgentSkill: (
    slug: string,
    data: {
      name: string;
      description: string;
      when_to_use: string;
      body: string;
      references_routine?: string;
    },
  ) =>
    apiFetch<{ saved: boolean; name: string }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/skills`,
      { method: "POST", body: JSON.stringify(data) },
    ),

  /** Patch a playbook. Omitted fields are left alone; `references_routine: ""`
   *  unlinks the routine, which is why it is only sent when it changed. */
  updateAgentSkill: (
    slug: string,
    name: string,
    data: {
      description?: string;
      when_to_use?: string;
      body?: string;
      references_routine?: string;
    },
  ) =>
    apiFetch<SkillBody>(
      `/api/v1/agents/${encodeURIComponent(slug)}/skills/${encodeURIComponent(name)}`,
      { method: "PUT", body: JSON.stringify(data) },
    ),

  /** Switch one playbook, routine or tool off for this Agent, or back on.
   *
   *  Curation, not deletion: the item stays on disk, stays in this panel and
   *  stays editable, and every other Agent reading the same shared file is
   *  untouched. It takes effect on the Agent's next tick or next session — a
   *  system prompt already built is not rewritten, and a tool is mounted when
   *  the MCP subprocess starts, so a muted one goes with the next session. */
  setAgentMute: (
    slug: string,
    data: { kind: "skill" | "routine" | "tool"; name: string; muted: boolean },
  ) =>
    apiFetch<{ kind: string; name: string; muted: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/mutes`,
      { method: "PUT", body: JSON.stringify(data) },
    ),

  /** Allow one imported routine file to execute in the Condor process, or
   *  withdraw it (FEAT-147).
   *
   *  A separate gesture from a mute, deliberately: unmuting says *this agent
   *  may use it*, allowing says *this code may run here*. An agent imported
   *  from a bundle has every routine it brought gated until this is called,
   *  and consent is recorded against the file's content — edit it, or update
   *  the agent from a newer bundle, and it has to be read and allowed again. */
  setAgentCodeTrust: (
    slug: string,
    data: { kind: "routine"; name: string; allowed: boolean },
  ) =>
    apiFetch<{
      kind: string;
      name: string;
      allowed: boolean;
      digest: string;
    }>(`/api/v1/agents/${encodeURIComponent(slug)}/code-trust`, {
      method: "PUT",
      body: JSON.stringify(data),
    }),

  deleteAgentSkill: (slug: string, name: string) =>
    apiFetch<{ deleted: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/skills/${encodeURIComponent(name)}`,
      { method: "DELETE" },
    ),

  /** Accept the offered playbook: it becomes an ordinary skill in this Agent's
   *  own library. The only path by which a proposal ever reaches a prompt. */
  acceptAgentSkillProposal: (slug: string) =>
    apiFetch<{ accepted: boolean; name: string }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/skill-proposals/accept`,
      { method: "POST" },
    ),

  /** Throw the offered playbook away. The library is untouched either way. */
  discardAgentSkillProposal: (slug: string) =>
    apiFetch<{ discarded: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/skill-proposals`,
      { method: "DELETE" },
    ),

  /** Create or overwrite one of your memories with this Agent — the store keys
   *  on the slug, so one call serves both. */
  saveAgentMemory: (
    slug: string,
    name: string,
    data: { content: string; description: string; type?: string },
  ) =>
    apiFetch<{ saved: boolean; name: string }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/memories/${encodeURIComponent(name)}`,
      { method: "PUT", body: JSON.stringify(data) },
    ),

  deleteAgentMemory: (slug: string, name: string) =>
    apiFetch<{ deleted: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/memories/${encodeURIComponent(name)}`,
      { method: "DELETE" },
    ),

  updateAgentMd: (slug: string, content: string) =>
    apiFetch<{ updated: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}`,
      {
        method: "PUT",
        body: JSON.stringify({ content }),
      },
    ),

  /** Set or clear the Agent's server pin and model. An empty `server_name`
   *  clears the pin, so the Agent follows whatever server the chat is pointed
   *  at; an empty `agent_key` clears the model, falling back to the chat's. */
  updateAgentConfig: (
    slug: string,
    data: {
      server_name?: string;
      server_required?: boolean;
      agent_key?: string;
    },
  ) =>
    apiFetch<{
      updated: boolean;
      server_name: string;
      server_required: boolean;
      agent_key: string;
    }>(`/api/v1/agents/${encodeURIComponent(slug)}/config`, {
      method: "PATCH",
      body: JSON.stringify(data),
    }),

  deleteAgent: (slug: string) =>
    apiFetch<{ deleted: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}`,
      {
        method: "DELETE",
      },
    ),

  /** Retires a cloned agent's "New" badge — call once its row is opened. */
  markAgentSeen: (slug: string) =>
    apiFetch<{ ok: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/hub-seen`,
      { method: "POST" },
    ),

  // ── An agent as one file (FEAT-133) ──

  /**
   * The agent as one portable JSON file, as text.
   *
   * `authFetch` and not a bare `<a href>`: the endpoint is bearer-guarded like
   * everything else here, and a link has no way to carry the header — the same
   * reason `useAuthedImage` exists. The caller makes an object URL from this.
   */
  exportAgentBundle: async (slug: string, acknowledge: string[] = []): Promise<string> => {
    const query = new URLSearchParams();
    for (const fingerprint of acknowledge) query.append("acknowledge", fingerprint);
    const res = await authFetch(
      `/api/v1/agents/${encodeURIComponent(slug)}/bundle${acknowledge.length ? `?${query}` : ""}`,
    );
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw Object.assign(new Error(detail.detail || `Export failed: ${res.status}`), {
        status: res.status,
        possibleKeys: (detail.possible_keys ?? []) as PossibleKey[],
      });
    }
    return res.text();
  },

  /** What importing this bundle would do. Writes nothing on the server. */
  previewAgentImport: (file: File, asSlug = "") =>
    postAgentBundle("/api/v1/agents/import/preview", file, asSlug),

  /** Register the agent in this bundle, with its routines and skills muted. */
  importAgent: (file: File, asSlug = "") =>
    postAgentBundle("/api/v1/agents/import", file, asSlug),

  // ── Updating one from a newer bundle (FEAT-145) ──

  /** What updating `slug` from this bundle would do. Writes nothing. */
  previewAgentUpdate: (slug: string, file: File) =>
    postAgentUpdate(
      `/api/v1/agents/${encodeURIComponent(slug)}/update/preview`,
      file,
    ),

  /** Replace this agent's library from the bundle, keeping what it earned. */
  updateAgentFromBundle: (slug: string, file: File) =>
    postAgentUpdate(`/api/v1/agents/${encodeURIComponent(slug)}/update`, file),

  // ── The agent hub (FEAT-146) ──
  //
  // Every call goes to Condor, never to the hub: the dashboard's bearer stays
  // the dashboard's, and — the reason that matters — the bytes the dialog
  // previewed and the bytes installed come out of one client rather than two,
  // which is FEAT-133's one-builder rule.

  /** One page of Botcamp's published agents. Pulling one is the same
   *  `getHubListing`/install flow as a slug typed by hand. */
  browseHub: (query = "", page = 1) =>
    apiFetch<HubCataloguePage>(
      `/api/v1/hub/catalogue?${new URLSearchParams({ query, page: String(page) })}`,
    ),

  /** One agent's catalogue entry, with its approved versions, plus the one
   *  sentence about what that approval is not. The lookup by a slug someone
   *  shared — a private agent is not in `browseHub`'s catalogue. */
  getHubListing: (slug: string) =>
    apiFetch<HubCatalogue>(`/api/v1/hub/agents/${encodeURIComponent(slug)}`),

  /** What installing this agent version would do. Writes nothing on the
   *  server. `version` defaults to `"latest"`, which Botcamp resolves. */
  previewHubInstall: (slug: string, asSlug = "", version = "latest") =>
    apiFetch<HubInstallResponse>(
      `/api/v1/hub/agents/${encodeURIComponent(slug)}/install/preview`,
      { method: "POST", body: JSON.stringify({ as_slug: asSlug, version }) },
    ),

  /** Install it, through exactly the gate the file path uses. `version`
   *  and `expectedSha256` should be the preview's own `fetched` fields
   *  (BUG-2) — pinning install to what was actually reviewed, rather than
   *  re-resolving `"latest"` and risking a newer approval landing between
   *  the two calls. The server refuses when the digest no longer matches.
   *  `accepted` is the operator's own tick of the review dialog's consent
   *  checkbox — the server refuses to record a hub acceptance without it. */
  installFromHub: (
    slug: string,
    asSlug = "",
    version = "latest",
    expectedSha256 = "",
    accepted = false,
  ) =>
    apiFetch<HubInstallResponse>(
      `/api/v1/hub/agents/${encodeURIComponent(slug)}/install`,
      {
        method: "POST",
        body: JSON.stringify({
          as_slug: asSlug,
          version,
          expected_sha256: expectedSha256,
          accepted,
        }),
      },
    ),

  /** Upload one of this install's agents. Admin-only, and irreversible in
   *  practice — unpublishing removes the listing, not anybody's download.
   *  `published` is true only once the hub's own verdict says so — a 2xx
   *  here means the submission was accepted for review, not that it is live. */
  publishAgentToHub: (slug: string, notes = "", authorName = "", acknowledge: string[] = []) =>
    apiFetch<{ published: boolean; receipt: HubReceipt }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/publish`,
      {
        method: "POST",
        body: JSON.stringify({ notes, author_name: authorName, acknowledge }),
      },
    ),

  /** Where this agent's most recent hub submission stands right now, or
   *  `null` if it was never published from this install (FEAT-150). Polls
   *  the hub itself while the stored record is still pending. */
  getHubSubmission: (slug: string) =>
    apiFetch<{ receipt: HubReceipt | null }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/submission`,
    ),

  /** Withdraw a listing. Admin-only. */
  unpublishFromHub: (listingId: string) =>
    apiFetch<{ unpublished: boolean }>(
      `/api/v1/hub/agents/${encodeURIComponent(listingId)}`,
      { method: "DELETE" },
    ),

  /** Whether the hub later delisted or re-badged an installed agent
   *  (CORR-812). Any authenticated user — this reads no credential. */
  getAgentHubStatus: (slug: string) =>
    apiFetch<HubAgentStatus>(
      `/api/v1/agents/${encodeURIComponent(slug)}/hub-status`,
    ),

  /** Whether a publish token is set. **Never its value** — there is no route
   *  that reads it back, here or on the server. */
  getHubToken: () =>
    apiFetch<{ set: boolean; can_change: boolean }>("/api/v1/settings/hub-token"),

  /** Store or clear it. An empty string is how it is revoked locally. */
  setHubToken: (token: string) =>
    apiFetch<{ set: boolean }>("/api/v1/settings/hub-token", {
      method: "PUT",
      body: JSON.stringify({ token }),
    }),

  /** Redeem a code pasted from Botcamp's `/connect` page (botcamp-site
   *  PR #137's connect-code flow) for this install's token. */
  connectHubDevice: (code: string) =>
    apiFetch<HubDeviceState>("/api/v1/settings/hub-device/connect", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),

  /** Where the Botcamp connection stands right now. Admin-only — see
   *  `getHubDeviceLinked` for the non-admin-safe version. */
  getHubDevice: () => apiFetch<HubDeviceState>("/api/v1/settings/hub-device"),

  /** Whether this install is linked to Botcamp. Nothing else — every
   *  signed-in seat can call this to know if Pull agents (FEAT-153) is
   *  unlocked, unlike `getHubDevice`'s full state. */
  getHubDeviceLinked: () =>
    apiFetch<{ linked: boolean }>("/api/v1/settings/hub-device/linked"),

  /** Disconnect this install's linked Botcamp profile.
   *
   *  `revoked` is `true` only once Botcamp itself confirmed the token was
   *  revoked (`DELETE /api/condor/me`, PR #111), `false` with `error` set
   *  when the hub could not be reached or refused, and `null` when there was
   *  no token to revoke. The local credential is cleared regardless — this
   *  only says whether Botcamp's own copy was actually told. */
  disconnectHubDevice: () =>
    apiFetch<{ status: string; revoked: boolean | null; error: string }>(
      "/api/v1/settings/hub-device",
      { method: "DELETE" },
    ),

  /** Who the linked Botcamp token identifies right now, read live from the
   *  hub (PR #111's `GET /api/condor/me`) rather than the `profile_handle`
   *  `HubDeviceState` cached once at link time. A 401 means the hub revoked
   *  this install's token elsewhere — Condor has already cleared its own
   *  copy by the time this rejects, so the next `getHubDevice` reads
   *  `"none"`. */
  getHubMe: () => apiFetch<HubMe>("/api/v1/settings/hub-me"),

  // ── Delegations (fire-and-forget background agent tasks) ──

  getDelegations: () =>
    apiFetch<{ delegations: Delegation[] }>("/api/v1/agents/delegations"),

  /** Every delegation ever recorded, newest first — live ones included, and the
   *  ones whose process is long gone. Optionally scoped to one agent. */
  /** Recorded runs, newest first. `kind` omitted means every channel. */
  getDelegationHistory: (agent?: string, limit = 100, kind?: DelegationKind) =>
    apiFetch<{ delegations: DelegationSummary[] }>(
      `/api/v1/agents/delegations/history?limit=${limit}` +
        (agent ? `&agent=${encodeURIComponent(agent)}` : "") +
        (kind ? `&kind=${kind}` : ""),
    ),

  /** One code run in full — code, stdout, result, traceback (FEAT-061).
   *  Behind the same gate that ran it: a run's output is as sensitive as the
   *  snippet was, so a caller without `code_run` gets a 403 and a run that is
   *  not theirs a 404. */
  getCodeRun: (runId: string) =>
    apiFetch<CodeRun>(`/api/v1/code/runs/${encodeURIComponent(runId)}`),

  /** One delegation's full record, from the registry or from disk. */
  getDelegation: (taskId: string) =>
    apiFetch<Delegation>(
      `/api/v1/agents/delegations/${encodeURIComponent(taskId)}`,
    ),

  /** The human-facing transcript. Separate from the (agent-facing) status route
   *  on purpose — see `get_delegation_events` in condor/web/routes/agents.py.
   *  `markdown` is the fallback for records written before the events sidecar:
   *  no structured events, just the transcript as it was rendered to disk. */
  getDelegationEvents: (taskId: string) =>
    apiFetch<{
      task_id: string;
      status: DelegationStatus;
      events: DelegationEvent[];
      markdown: string;
    }>(`/api/v1/agents/delegations/${encodeURIComponent(taskId)}/events`),

  stopDelegation: (taskId: string) =>
    apiFetch<{ task_id: string; status: string }>(
      `/api/v1/agents/delegations/${encodeURIComponent(taskId)}/stop`,
      { method: "POST" },
    ),

  // ── Strategies (playbooks that loop under an Agent) ──

  getStrategy: (slug: string, sslug: string) =>
    apiFetch<StrategyDetail>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}`,
    ),

  /** Materialize the Agent's default playbook (idempotent) so it can be tuned/looped. */
  createDefaultStrategy: (slug: string) =>
    apiFetch<StrategySummary>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/default`,
      { method: "POST" },
    ),

  createStrategy: (
    slug: string,
    data: {
      name: string;
      description?: string;
      instructions?: string;
      agent_key?: string;
      default_trading_context?: string;
      config?: Record<string, unknown>;
    },
  ) =>
    apiFetch<StrategySummary>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies`,
      { method: "POST", body: JSON.stringify(data) },
    ),

  updateStrategyMd: (slug: string, sslug: string, content: string) =>
    apiFetch<{ updated: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}`,
      { method: "PUT", body: JSON.stringify({ content }) },
    ),

  deleteStrategy: (slug: string, sslug: string) =>
    apiFetch<{ deleted: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}`,
      { method: "DELETE" },
    ),

  getStrategyPerformance: (slug: string, sslug: string) =>
    apiFetch<AgentPerformanceResponse>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/performance`,
    ),

  getStrategySessionExecutors: (
    slug: string,
    sslug: string,
    sessionNum: number,
  ) =>
    apiFetch<{
      executors: AgentExecutorRow[];
      performance: AgentPerformance;
      // Realized-PnL curve sliced from the session's bot-ownership window. Derived
      // from the bots' own history, not from the journal's per-tick snapshots,
      // which only record what the aggregator believed at the time.
      pnl_series?: { timestamp: string; pnl: number; volume: number }[];
      /** What this run put into the world (FEAT-100). Empty for a run that
       *  deployed nothing, and for a session whose server is unreachable. */
      deployments?: DeploymentRow[];
      /** Why `executors` is empty when it is not "traded nothing" (CORR-706). */
      unavailable?: StrategyUnavailable;
    }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/sessions/${sessionNum}/executors`,
    ),

  startStrategy: (
    slug: string,
    sslug: string,
    config: Record<string, unknown> = {},
    trading_context = "",
  ) =>
    apiFetch<{ started: boolean; agent_id: string }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/start`,
      { method: "POST", body: JSON.stringify({ config, trading_context }) },
    ),

  stopStrategy: (slug: string, sslug: string) =>
    apiFetch<{ stopped: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/stop`,
      { method: "POST" },
    ),

  pauseStrategy: (slug: string, sslug: string) =>
    apiFetch<{ paused: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/pause`,
      { method: "POST" },
    ),

  resumeStrategy: (slug: string, sslug: string) =>
    apiFetch<{ resumed: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/resume`,
      { method: "POST" },
    ),

  /**
   * Whether this strategy's loop comes back after Condor restarts.
   *
   * Writes the stored config (so the next session starts opted in) *and* every
   * live engine's status file (so the session already running is covered
   * without being stopped first). `applied_to_running` says how many of the
   * latter there were, which is what lets the caller say "from the next
   * restart" rather than guess.
   */
  setRestartOnBoot: (slug: string, sslug: string, enabled: boolean) =>
    apiFetch<{ restart_on_boot: boolean; applied_to_running: number }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/restart-on-boot`,
      { method: "POST", body: JSON.stringify({ enabled }) },
    ),

  /**
   * Rewrite a strategy's stored config — the one the *next* session starts on.
   *
   * The route **merges**: a key absent from `config` keeps its stored value
   * (`agents.py` `config_dict.update(req.config)`), so a caller sends the whole
   * mapping rather than a patch, and cannot remove a key at all.
   *
   * It reaches the file and no running engine — a live trading loop must not
   * have its limits changed under it — so `live_engines` is how many restarts
   * applying this takes and `message` says so in words (CORR-732). All five
   * fields are typed here so a client that only reads `updated` cannot silently
   * drop the one the operator needs.
   */
  updateStrategyConfig: (
    slug: string,
    sslug: string,
    config: Record<string, unknown>,
  ) =>
    apiFetch<{
      updated: boolean;
      config: Record<string, unknown>;
      applies_to_running: boolean;
      live_engines: number;
      message: string;
    }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/config`,
      { method: "PUT", body: JSON.stringify({ config }) },
    ),

  /**
   * The old→new lines `updateStrategyConfig` would produce, without writing
   * anything — FEAT-192's own diff (`describe_loop_update`), reused here so a
   * review surface outside chat (the import flow) can show the operator the
   * identical confirmation text a chat-driven `manage_loops(action="update")`
   * would.
   */
  previewStrategyConfigDiff: (
    slug: string,
    sslug: string,
    config: Record<string, unknown>,
  ) =>
    apiFetch<{ lines: string[] }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/config/diff`,
      { method: "POST", body: JSON.stringify({ config }) },
    ),

  /**
   * Attribute an already-running bot to this strategy's newest session.
   *
   * The repair for a run whose ownership claim never landed — every run from
   * before the ACP arguments fix, whose `owned_bots.json` was never written, so
   * the fleet trades on unattributed and every money surface reads $0.
   *
   * `since` is what makes it a back-fill rather than a fresh start: the ledger
   * slices PnL over the window it owns the bot for, so claiming at "now"
   * credits the strategy with nothing it has already made.
   */
  claimBot: (slug: string, sslug: string, botName: string, since = 0) =>
    apiFetch<{ claimed: string; session: string; owned: string[] }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/claim-bot`,
      { method: "POST", body: JSON.stringify({ bot_name: botName, since }) },
    ),

  /**
   * Take a bot back off this strategy — the undo of `claimBot`.
   *
   * Claiming was one-way, so a misclick put another strategy's trading on this
   * one's book permanently. It clears the bot from *every* session of the
   * strategy, not just the newest: ownership is re-derived on each boot from
   * prior sessions and from recorded deploys, so a single-session delete undoes
   * itself on the next restart.
   *
   * `sessions` names the runs that actually changed and `live_runs` how many
   * running loops were corrected in memory — an empty pair means the bot was
   * not this strategy's to begin with.
   */
  unclaimBot: (slug: string, sslug: string, botName: string) =>
    apiFetch<{ unclaimed: string; sessions: string[]; live_runs: number }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/unclaim-bot`,
      { method: "POST", body: JSON.stringify({ bot_name: botName }) },
    ),

  updateStrategyLearnings: (slug: string, sslug: string, content: string) =>
    apiFetch<{ updated: boolean }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/learnings`,
      { method: "PUT", body: JSON.stringify({ content }) },
    ),

  /**
   * Every run this agent ever had, across its strategies, newest first
   * (FEAT-099).
   *
   * The rail's whole query. Like `getFleetMap`, it makes no Hummingbot call —
   * which is what lets the Lab poll it.
   */
  /**
   * Every stretch of work an agent has done, newest first (FEAT-111).
   *
   * `limit` is the rail's window over chats and delegations, not a filter: a
   * chatty install has hundreds of conversations, and the rail asks for a
   * bigger page rather than pulling the archive on every five-second poll.
   * Loop runs (sessions, experiments) are always carried, so the list can be
   * longer than `limit` (CORR-376).
   */
  getAgentRuns: async (slug: string, limit?: number): Promise<AgentRunRow[]> => {
    const data = await apiFetch<{ runs: AgentRunRow[] }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/runs${limit ? `?limit=${limit}` : ""}`,
    );
    return data.runs ?? [];
  },

  getSessionJournal: (slug: string, sslug: string, sessionNum: number) =>
    apiFetch<{ content: string }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/sessions/${sessionNum}/journal`,
    ),

  getSessionSnapshots: (slug: string, sslug: string, sessionNum: number) =>
    apiFetch<{ snapshots: SnapshotSummary[] }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/sessions/${sessionNum}/snapshots`,
    ),

  /**
   * What this session actually *did*, oldest-first (FEAT-097).
   *
   * Structured rows, so nothing downstream runs a regex over markdown to find
   * out. Makes no Hummingbot call — it is one tail read of a JSONL sidecar.
   */
  getSessionActions: (slug: string, sslug: string, sessionNum: number, limit?: number) =>
    apiFetch<{ actions: AgentActionRow[] }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/sessions/${sessionNum}/actions${limit ? `?limit=${limit}` : ""}`,
    ),

  getSessionCanvas: (slug: string, sslug: string, sessionNum: number) =>
    apiFetch<SessionCanvas>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/sessions/${sessionNum}/canvas`,
    ),

  // The live report this session keeps — `{report: null}` when it has none.
  getSessionReport: (slug: string, sslug: string, sessionNum: number) =>
    apiFetch<{ report: ReportSummary | null }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/sessions/${sessionNum}/report`,
    ),

  getSnapshot: (
    slug: string,
    sslug: string,
    sessionNum: number,
    tick: number,
  ) =>
    apiFetch<{ content: string; tick: number }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/sessions/${sessionNum}/snapshots/${tick}`,
    ),

  // ── Experiments ──

  getExperiment: (slug: string, sslug: string, expNum: number) =>
    apiFetch<{ content: string; number: number }>(
      `/api/v1/agents/${encodeURIComponent(slug)}/strategies/${encodeURIComponent(sslug)}/experiments/${expNum}`,
    ),

  // ── Archived Bots ──

  getArchivedBots: (server: string) =>
    apiFetch<{ bots: ArchivedBotSummary[] }>(
      `/api/v1/servers/${encodeURIComponent(server)}/archived`,
    ),

  getArchivedBotPerformance: (
    server: string,
    dbPath: string,
    includeExecutors = false,
  ) =>
    apiFetch<ArchivedBotPerformance>(
      `/api/v1/servers/${encodeURIComponent(server)}/archived/performance?db_path=${encodeURIComponent(dbPath)}&include_executors=${includeExecutors}`,
    ),

  getArchivedExecutors: (
    server: string,
    dbPath: string,
    offset = 0,
    limit = 50,
  ) =>
    apiFetch<PaginatedExecutors>(
      `/api/v1/servers/${encodeURIComponent(server)}/archived/executors?db_path=${encodeURIComponent(dbPath)}&offset=${offset}&limit=${limit}`,
    ),

  getArchivedControllers: (server: string, dbPath: string) =>
    apiFetch<{ controllers: ArchivedControllerRollup[] }>(
      `/api/v1/servers/${encodeURIComponent(server)}/archived/controllers?db_path=${encodeURIComponent(dbPath)}`,
    ),

  /**
   * The stored report for this run, or one controller of it.
   *
   * The subject key is built server-side from these parts — the dashboard sends
   * components, never a key, so a lookup cannot be pointed at another server.
   */
  getArchivedReport: (server: string, dbPath: string, controllerId = "") =>
    apiFetch<ArchivedRunReport>(
      `/api/v1/servers/${encodeURIComponent(server)}/archived/report?db_path=${encodeURIComponent(dbPath)}&controller_id=${encodeURIComponent(controllerId)}`,
    ),

  // ── Reports ──

  getReports: (params?: {
    source_type?: string;
    tag?: string;
    search?: string;
    agent?: string;
    limit?: number;
    offset?: number;
  }) => {
    return apiFetch<ReportsListResponse>(
      `/api/v1/reports${query(params ?? {})}`,
    );
  },

  getReport: (id: string) =>
    apiFetch<ReportSummary>(`/api/v1/reports/${encodeURIComponent(id)}`),

  getReportsGrouped: () =>
    apiFetch<ReportGroup[]>("/api/v1/reports/latest-by-source"),

  /**
   * A report's rendered HTML body.
   *
   * Report bodies are authenticated (SEC-112), and an iframe `src` cannot carry
   * an Authorization header — so callers fetch the HTML here and hand it to the
   * iframe as `srcDoc`, keeping the token in a header instead of the URL.
   *
   * A chart report does not carry plotly.js; it references the one shared copy
   * at `/api/v1/reports/assets/` (PERF-267), which a `srcdoc` frame resolves
   * against the parent origin and the browser caches across reports. Pass
   * `hydrate` to get that bundle inlined instead — for the Download button,
   * whose file is opened at `file://` where nothing resolves.
   */
  getReportHtml: async (
    id: string,
    options: { hydrate?: boolean } = {},
  ): Promise<string> => {
    const res = await authFetch(
      `/api/v1/reports/${encodeURIComponent(id)}/html${options.hydrate ? "?hydrate=1" : ""}`,
    );
    if (!res.ok) throw new Error(`Failed to load report (${res.status})`);
    return res.text();
  },

  deleteReport: (id: string) =>
    apiFetch<{ deleted: boolean }>(
      `/api/v1/reports/${encodeURIComponent(id)}`,
      { method: "DELETE" },
    ),

  // ── Routines ──

  getRoutines: () => apiFetch<RoutineInfo[]>("/api/v1/routines"),

  getRoutineInstances: () =>
    apiFetch<RoutineInstance[]>("/api/v1/routines/instances"),

  getRoutineInstance: (id: string) =>
    apiFetch<RoutineInstance>(
      `/api/v1/routines/instances/${encodeURIComponent(id)}`,
    ),

  /**
   * Run a routine once.
   *
   * `opts` is the conversation behind the run, when there is one: the route
   * resolves `session_key` into a conversation id, stamps the instance with it
   * — which is what puts the run in that conversation's dock — and posts the
   * outcome back into the chat when it lands (`on_complete` defaults to
   * `notify` there). Omitted, the run is what it always was: nobody's but the
   * dashboard's.
   */
  runRoutine: (
    server: string,
    name: string,
    config: Record<string, unknown> = {},
    opts?: { sessionKey?: string; attributeTo?: string },
  ) =>
    apiFetch<{ instance_id: string }>(`/api/v1/routines/run`, {
      method: "POST",
      body: JSON.stringify({
        routine_name: name,
        server_name: server,
        config,
        ...(opts?.sessionKey ? { session_key: opts.sessionKey } : {}),
        ...(opts?.attributeTo ? { attribute_to: opts.attributeTo } : {}),
      }),
    }),

  scheduleRoutine: (
    server: string,
    name: string,
    config: Record<string, unknown> = {},
    interval_sec: number = 300,
  ) =>
    apiFetch<{ instance_id: string }>(`/api/v1/routines/schedule`, {
      method: "POST",
      body: JSON.stringify({
        routine_name: name,
        server_name: server,
        config,
        interval_sec,
      }),
    }),

  stopRoutineInstance: (id: string) =>
    apiFetch<{ stopped: boolean }>(
      `/api/v1/routines/instances/${encodeURIComponent(id)}/stop`,
      {
        method: "POST",
      },
    ),

  getRoutineSource: (name: string) =>
    apiFetch<{ filename: string; source: string }>(
      `/api/v1/routines/${encodeURIComponent(name)}/source`,
    ),

  /**
   * An allowed agent routine's `Config` fields, resolved on demand.
   *
   * `getRoutines()` reads an agent's own routines without importing them, so
   * its `fields` come back empty for anything the operator has not yet
   * opened the Config panel for. This is that panel's own lookup.
   */
  getRoutineFields: (name: string) =>
    apiFetch<{ fields: Record<string, RoutineFieldInfo> }>(
      `/api/v1/routines/${encodeURIComponent(name)}/fields`,
    ),

  getRoutineReports: (name: string) =>
    apiFetch<ReportsListResponse>(
      `/api/v1/routines/${encodeURIComponent(name)}/reports`,
    ),

  getRoutineFieldOptions: (source: string, server: string) =>
    apiFetch<{ options: string[] }>(
      `/api/v1/routines/options/${encodeURIComponent(source)}?server=${encodeURIComponent(server)}`,
    ),

  getRoutineHooks: (name: string) =>
    apiFetch<RoutineHooks>(
      `/api/v1/routines/${encodeURIComponent(name)}/hooks`,
    ),

  saveRoutineHooks: (name: string, hooks: RoutineHooks) =>
    apiFetch<RoutineHooks>(
      `/api/v1/routines/${encodeURIComponent(name)}/hooks`,
      {
        method: "PUT",
        body: JSON.stringify(hooks),
      },
    ),

  // ── Settings ──

  getSettingsServers: () => apiFetch<ServerInfo[]>("/api/v1/settings/servers"),

  addServer: (data: {
    name: string;
    host: string;
    port: number;
    username: string;
    password: string;
  }) =>
    apiFetch<{ added: boolean; name: string }>("/api/v1/settings/servers", {
      method: "POST",
      body: JSON.stringify(data),
    }),

  updateServer: (
    name: string,
    data: {
      host?: string;
      port?: number;
      username?: string;
      password?: string;
    },
  ) =>
    apiFetch<{ updated: boolean }>(
      `/api/v1/settings/servers/${encodeURIComponent(name)}`,
      {
        method: "PUT",
        body: JSON.stringify(data),
      },
    ),

  deleteServer: (name: string) =>
    apiFetch<{ deleted: boolean }>(
      `/api/v1/settings/servers/${encodeURIComponent(name)}`,
      {
        method: "DELETE",
      },
    ),

  setDefaultServer: (name: string) =>
    apiFetch<{ default: boolean }>(
      `/api/v1/settings/servers/${encodeURIComponent(name)}/default`,
      {
        method: "POST",
      },
    ),

  getGatewayStatus: (server: string) =>
    apiFetch<GatewayStatus>(
      `/api/v1/settings/gateway/status?server=${encodeURIComponent(server)}`,
    ),

  startGateway: (server: string, data: { image: string; port?: number }) =>
    apiFetch<{ started: boolean }>(
      `/api/v1/settings/gateway/start?server=${encodeURIComponent(server)}`,
      {
        method: "POST",
        body: JSON.stringify(data),
      },
    ),

  stopGateway: (server: string) =>
    apiFetch<{ stopped: boolean }>(
      `/api/v1/settings/gateway/stop?server=${encodeURIComponent(server)}`,
      {
        method: "POST",
      },
    ),

  restartGateway: (server: string) =>
    apiFetch<{ restarted: boolean }>(
      `/api/v1/settings/gateway/restart?server=${encodeURIComponent(server)}`,
      {
        method: "POST",
      },
    ),

  pullGatewayImage: (server: string, data: { image: string }) =>
    apiFetch<{ pulled: boolean; image: string }>(
      `/api/v1/settings/gateway/pull?server=${encodeURIComponent(server)}`,
      {
        method: "POST",
        body: JSON.stringify(data),
      },
    ),

  getGatewayPullStatus: (server: string) =>
    apiFetch<{
      pull_operations: Record<
        string,
        {
          status: string;
          progress: string;
          duration_seconds: number;
          started_at: number;
        }
      >;
      total_operations: number;
    }>(
      `/api/v1/settings/gateway/pull-status?server=${encodeURIComponent(server)}`,
    ),

  getGatewayLogs: (server: string) =>
    apiFetch<{ logs: string }>(
      `/api/v1/settings/gateway/logs?server=${encodeURIComponent(server)}`,
    ),

  getGatewayNetworks: (server: string) =>
    apiFetch<{ networks: GatewayNetworkInfo[] }>(
      `/api/v1/settings/gateway/networks?server=${encodeURIComponent(server)}`,
    ),

  getApiServerInfo: (server: string) =>
    apiFetch<ApiServerInfo>(
      `/api/v1/settings/api/info?server=${encodeURIComponent(server)}`,
    ),

  getApiClientConfig: (server: string) =>
    apiFetch<ApiClientConfig>(
      `/api/v1/settings/api/client-config?server=${encodeURIComponent(server)}`,
    ),

  getApiUpgradePreflight: (server: string) =>
    apiFetch<ApiUpgradePreflight>(
      `/api/v1/settings/api/upgrade/preflight?server=${encodeURIComponent(server)}`,
    ),

  /**
   * Start replacing the server's hummingbot-api container. Owner only.
   *
   * `acknowledgeExecutorLoss` is consent to every running executor being closed as
   * SYSTEM_CLEANUP; the server refuses with the reason when it is withheld.
   */
  startApiUpgrade: (server: string, acknowledgeExecutorLoss: boolean) =>
    apiFetch<{ run_id: string; phase: string }>(
      `/api/v1/settings/api/upgrade?server=${encodeURIComponent(server)}`,
      {
        method: "POST",
        body: JSON.stringify({ acknowledge_executor_loss: acknowledgeExecutorLoss }),
      },
    ),

  getApiUpgradeStatus: (server: string) =>
    apiFetch<ApiUpgradeStatus>(
      `/api/v1/settings/api/upgrade/status?server=${encodeURIComponent(server)}`,
    ),

  /** Partial: only the fields present are written, the rest keep their values. */
  updateApiClientConfig: (server: string, changes: ApiClientConfigUpdate) =>
    apiFetch<{ success: boolean; message: string; config: ApiClientConfig }>(
      `/api/v1/settings/api/client-config?server=${encodeURIComponent(server)}`,
      { method: "PUT", body: JSON.stringify(changes) },
    ),

  getGatewayNetworkConfig: (server: string, networkId: string) =>
    apiFetch<GatewayNetworkConfig>(
      `/api/v1/settings/gateway/networks/${encodeURIComponent(networkId)}?server=${encodeURIComponent(server)}`,
    ),

  updateGatewayNetworkConfig: (
    server: string,
    networkId: string,
    config: Record<string, unknown>,
  ) =>
    apiFetch<{ updated: boolean; network_id: string }>(
      `/api/v1/settings/gateway/networks/${encodeURIComponent(networkId)}?server=${encodeURIComponent(server)}`,
      { method: "POST", body: JSON.stringify({ config }) },
    ),

  getGatewayWallets: (server: string) =>
    apiFetch<{ wallets: GatewayWalletGroup[] }>(
      `/api/v1/settings/gateway/wallets?server=${encodeURIComponent(server)}`,
    ),

  addGatewayWallet: (
    server: string,
    data: { chain: string; private_key: string; set_default?: boolean },
  ) =>
    apiFetch<{
      added: boolean;
      chain: string;
      address: string | null;
      is_default: boolean;
    }>(
      `/api/v1/settings/gateway/wallets?server=${encodeURIComponent(server)}`,
      { method: "POST", body: JSON.stringify(data) },
    ),

  setDefaultGatewayWallet: (
    server: string,
    data: { chain: string; address: string },
  ) =>
    apiFetch<{ default: boolean }>(
      `/api/v1/settings/gateway/wallets/default?server=${encodeURIComponent(server)}`,
      { method: "POST", body: JSON.stringify(data) },
    ),

  removeGatewayWallet: (server: string, chain: string, address: string) =>
    apiFetch<{ removed: boolean }>(
      `/api/v1/settings/gateway/wallets/${encodeURIComponent(chain)}/${encodeURIComponent(address)}?server=${encodeURIComponent(server)}`,
      { method: "DELETE" },
    ),

  getCredentials: (server: string) =>
    apiFetch<{ credentials: (CredentialInfo | string)[] }>(
      `/api/v1/settings/credentials?server=${encodeURIComponent(server)}`,
    ),

  getAvailableConnectors: (server: string, type?: string) => {
    let url = `/api/v1/settings/connectors?server=${encodeURIComponent(server)}`;
    if (type) url += `&type=${encodeURIComponent(type)}`;
    return apiFetch<{ connectors: ConnectorInfo[] }>(url);
  },

  getConnectorConfigMap: (server: string, name: string) =>
    apiFetch<{ config_map: Record<string, unknown> }>(
      `/api/v1/settings/connectors/${encodeURIComponent(name)}/config-map?server=${encodeURIComponent(server)}`,
    ),

  /** `restart_required` is the API server's own answer: the key is stored, and
   *  bots already running keep the one they started with until restarted. It
   *  used to arrive inside the opaque `result` and be dropped (CORR-732). */
  addCredential: (
    server: string,
    data: { connector_name: string; credentials: Record<string, string> },
  ) =>
    apiFetch<{ added: boolean; restart_required: boolean }>(
      `/api/v1/settings/credentials?server=${encodeURIComponent(server)}`,
      {
        method: "POST",
        body: JSON.stringify(data),
      },
    ),

  deleteCredential: (server: string, connector: string) =>
    apiFetch<{ deleted: boolean; restart_required: boolean }>(
      `/api/v1/settings/credentials/${encodeURIComponent(connector)}?server=${encodeURIComponent(server)}`,
      { method: "DELETE" },
    ),

  // ── Voice Settings ──

  getVoiceSettings: () =>
    apiFetch<VoiceSettingsResponse>("/api/v1/settings/voice"),

  updateVoiceSettings: (data: Partial<VoicePrefs>) =>
    apiFetch<{ voice: VoicePrefs }>("/api/v1/settings/voice", {
      method: "PUT",
      body: JSON.stringify(data),
    }),

  // ── Telemetry (FEAT-023) ──

  getTelemetrySettings: () =>
    apiFetch<TelemetrySettingsResponse>("/api/v1/settings/telemetry"),

  /** The notice strip's delivery receipt. Admin only (403 otherwise). */
  markTelemetryNoticeShown: () =>
    apiFetch<{
      level: TelemetryEffectiveLevel;
      consent: TelemetryConsentState;
      notice_shown: boolean;
    }>("/api/v1/settings/telemetry/notice", { method: "POST" }),

  /** Admin only (403 otherwise), and 409 when `CONDOR_TELEMETRY` is pinned.
   * `off` records a refusal and purges whatever was collected. */
  setTelemetryLevel: (level: TelemetryEffectiveLevel) =>
    apiFetch<{
      level: TelemetryEffectiveLevel;
      consent: TelemetryConsentState;
    }>(`/api/v1/settings/telemetry?level=${level}`, { method: "PUT" }),

  // ── Chat ──

  getOpenRouterModels: () =>
    apiFetch<{ models: OpenRouterModelOption[] }>(
      "/api/v1/chat/openrouter/models",
    ),

  // ── Sessions (runtime API) ──
  //
  // The same sessions the Telegram bot uses: one keyspace, so a session started
  // there is listed and killable here.

  getSessionOptions: () =>
    apiFetch<SessionOptionsResponse>("/api/v1/sessions/options"),

  destroySession: (key: string) =>
    apiFetch<{ destroyed: boolean }>(
      `/api/v1/sessions/${encodeURIComponent(key)}`,
      { method: "DELETE" },
    ),

  // Binds the chat to a different brain. The subprocess is replaced, so the
  // conversation only carries over via `handoff`.
  switchSession: (key: string, body: SwitchSessionRequest) =>
    apiFetch<{ ok: boolean; session: SessionInfo }>(
      `/api/v1/sessions/${encodeURIComponent(key)}/action`,
      { method: "POST", body: JSON.stringify({ action: "switch", ...body }) },
    ),

  // ── Conversations (durable transcripts) ──
  //
  // Everything the user has ever said, across Telegram and the dashboard, in
  // one keyspace. A conversation is continuable long after its session died.

  listConversations: (limit = 100) =>
    apiFetch<ConversationMeta[]>(`/api/v1/conversations?limit=${limit}`),

  getConversation: (id: string, limit = 200) =>
    apiFetch<ConversationDetail>(
      `/api/v1/conversations/${encodeURIComponent(id)}?limit=${limit}`,
    ),

  /**
   * What this conversation put into the world (FEAT-110).
   *
   * The conversation-shaped sibling of a run's ledger, in the same
   * `DeploymentRow` shape, so the panel beside the chat and the one in the
   * agent's Lab are the same component reading the same wire.
   */
  getConversationDeployments: (id: string) =>
    apiFetch<ConversationDeployments>(
      `/api/v1/conversations/${encodeURIComponent(id)}/deployments`,
    ),

  setConversationArchived: (id: string, archived: boolean) =>
    apiFetch<ConversationMeta>(`/api/v1/conversations/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({ archived }),
    }),

  renameConversation: (id: string, title: string) =>
    apiFetch<ConversationMeta>(
      `/api/v1/conversations/${encodeURIComponent(id)}`,
      {
        method: "PATCH",
        body: JSON.stringify({ title }),
      },
    ),

  /**
   * Store one image against a conversation; the id goes on the send frame.
   *
   * Called at *send* time, not at paste time (FEAT-098): the composer holds the
   * browser's own `File` objects and previews them with `createObjectURL`, so
   * nothing is written to disk for a message that is never sent and there is no
   * orphan to sweep. `authFetch` because the body is `FormData` — forcing
   * `Content-Type: application/json` on it would be wrong.
   */
  uploadAttachment: async (
    conversationId: string,
    file: File,
  ): Promise<ConversationAttachment> => {
    const body = new FormData();
    body.append("file", file);
    const res = await authFetch(
      `/api/v1/conversations/${encodeURIComponent(conversationId)}/attachments`,
      { method: "POST", body },
    );
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      throw new Error(detail.detail || `Upload failed: ${res.status}`);
    }
    return res.json();
  },

  /** Where the bytes of a stored attachment live. Bearer-guarded, so this is a
   *  URL for `useAuthedImage` to fetch, never one for an `<img src>`. */
  attachmentUrl: (conversationId: string, attachmentId: string) =>
    `/api/v1/conversations/${encodeURIComponent(conversationId)}/attachments/` +
    encodeURIComponent(attachmentId),

  /** The only way to lose a transcript. Killing a session no longer does.
   *  A shared conversation is unshared on the way out — otherwise "delete"
   *  would mean "delete here, keep there". */
  deleteConversation: (id: string) =>
    apiFetch<{
      deleted: boolean;
      sessions_destroyed: number;
      unshared: boolean;
    }>(`/api/v1/conversations/${encodeURIComponent(id)}`, { method: "DELETE" }),

  // ── Sharing a conversation (FEAT-054) ──

  /** What would be sent, scrubbed. Sends nothing — the dialog renders this and
   *  the POST below runs the identical code path, so what the user approves is
   *  what leaves. */
  previewShare: (id: string) =>
    apiFetch<SharePreview>(
      `/api/v1/sharing/conversations/${encodeURIComponent(id)}/preview`,
    ),

  shareConversation: (id: string) =>
    apiFetch<ShareReceipt>(
      `/api/v1/sharing/conversations/${encodeURIComponent(id)}`,
      {
        method: "POST",
      },
    ),

  unshareConversation: (id: string) =>
    apiFetch<{ unshared: boolean; conversation_id: string }>(
      `/api/v1/sharing/conversations/${encodeURIComponent(id)}`,
      { method: "DELETE" },
    ),

  listSharedConversations: () =>
    apiFetch<SharedConversation[]>("/api/v1/sharing/conversations"),

  getSharingSettings: () =>
    apiFetch<SharingSettingsResponse>("/api/v1/sharing/settings"),

  setSharingEnabled: (enabled: boolean) =>
    apiFetch<SharingSettingsResponse>("/api/v1/sharing/settings", {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    }),

  // ── Sharing every conversation, opt-in (FEAT-055) ──

  getSharingPreference: () =>
    apiFetch<SharingPreferenceResponse>("/api/v1/sharing/preference"),

  /** Leaving Always also destroys whatever the sweep queued but never sent.
   *  The back catalogue is a separate decision — `unshareEverything` below. */
  setSharingPreference: (state: SharingState) =>
    apiFetch<SharingPreferenceResponse>("/api/v1/sharing/preference", {
      method: "PUT",
      body: JSON.stringify({ state }),
    }),

  unshareEverything: () =>
    apiFetch<{ unshared: number }>("/api/v1/sharing/conversations", {
      method: "DELETE",
    }),

  getConversationSharing: (id: string) =>
    apiFetch<ConversationSharingStatus>(
      `/api/v1/sharing/conversations/${encodeURIComponent(id)}/status`,
    ),

  /** Take one conversation out of the sweep, or put it back. Does not unshare
   *  a copy already sent — that is Unshare, and it means something else. */
  setConversationExcluded: (id: string, excluded: boolean) =>
    apiFetch<ConversationSharingStatus>(
      `/api/v1/sharing/conversations/${encodeURIComponent(id)}/exclusion`,
      { method: "PUT", body: JSON.stringify({ excluded }) },
    ),

  // ── Custom OpenAI-compatible LLM endpoints ──

  getCustomProviders: () =>
    apiFetch<{ providers: CustomProvider[] }>(
      "/api/v1/settings/custom-providers",
    ),

  /** Validates the endpoint server-side before saving; rejects with the
   *  provider's own error text (bad key, unreachable host, wrong shape). */
  addCustomProvider: (data: {
    base_url: string;
    api_key?: string;
    name?: string;
  }) =>
    apiFetch<{ provider: CustomProvider; models: string[] }>(
      "/api/v1/settings/custom-providers",
      { method: "POST", body: JSON.stringify(data) },
    ),

  getCustomProviderModels: (name: string) =>
    apiFetch<{ provider: CustomProvider; models: string[] }>(
      `/api/v1/settings/custom-providers/${encodeURIComponent(name)}/models`,
    ),

  deleteCustomProvider: (name: string) =>
    apiFetch<{ deleted: boolean; name: string }>(
      `/api/v1/settings/custom-providers/${encodeURIComponent(name)}`,
      { method: "DELETE" },
    ),

  // ── Pending approvals (FEAT-010) ──

  /**
   * Approvals this user has not answered yet, scoped to the JWT server-side.
   *
   * The WS `permission_request` event is the low-latency path and dies with the
   * socket that carried it; this is how a page that just reloaded mid-approval
   * finds out an agent is still waiting on it. Answering still goes over the
   * socket — the registry is the same one either way.
   */
  getPendingConfirmations: () =>
    apiFetch<PendingConfirmation[]>("/api/v1/confirmations"),

  // ── Notifications (FEAT-048) ──

  /** The bell's history. Scoped to the JWT server-side — there is no user param. */
  getNotifications: (limit = 50) =>
    apiFetch<NotificationsResponse>(`/api/v1/notifications?limit=${limit}`),

  /** Mark some notifications read, or all of them when `ids` is omitted. */
  markNotificationsRead: (ids?: string[]) =>
    apiFetch<{ unread: number }>("/api/v1/notifications/read", {
      method: "POST",
      body: JSON.stringify({ ids: ids ?? null }),
    }),

  /** Delete all of this user's notifications. */
  clearNotifications: () =>
    apiFetch<{ unread: number }>("/api/v1/notifications", { method: "DELETE" }),

  // ── Web Push (FEAT-083) ──
  //
  // The bell with the window closed. Every one of these is scoped to the JWT
  // server-side: an endpoint in a body is a device to store, never an
  // authorization to touch someone else's row.

  /** The `applicationServerKey` this browser needs before it can subscribe. */
  getVapidKey: () => apiFetch<{ public_key: string }>("/api/v1/push/vapid"),

  /** The caller's own subscribed devices. */
  getPushSubscriptions: () =>
    apiFetch<{ items: PushSubscriptionRow[] }>("/api/v1/push/subscriptions"),

  /** Register (or re-register) one browser. Upserts on `endpoint`. */
  pushSubscribe: (body: {
    endpoint: string;
    p256dh: string;
    auth: string;
    label: string;
  }) =>
    apiFetch<{ subscribed: boolean; items: PushSubscriptionRow[] }>(
      "/api/v1/push/subscribe",
      { method: "POST", body: JSON.stringify(body) },
    ),

  /** Forget one of the caller's own devices. */
  pushUnsubscribe: (endpoint: string) =>
    apiFetch<{ removed: boolean; items: PushSubscriptionRow[] }>(
      "/api/v1/push/unsubscribe",
      { method: "POST", body: JSON.stringify({ endpoint }) },
    ),
};
