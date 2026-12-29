/**
 * Overview page helpers (E8.7a): pure functions, unit-tested in overview.test.ts.
 * Pages never derive display values inline.
 */
import type { TrendPoint } from "../components/TrendChart";
import type { Stage } from "../components/StatusStepper";
import { num, type Schemas } from "./api";
import { STALE_FACTOR, formatAge, formatEt, formatPercent, isStale } from "./format";

export type Overview = Schemas["OverviewResponse"];
export type EquitySection = Schemas["EquitySection"];
export type PositionRow = Schemas["PositionRow"];
export type ProposalRow = Schemas["ProposalRow"];
export type ActivityItem = Schemas["ActivityItem"];

/** The ranges /api/overview accepts (the RangeControl's 1Y is not one of them). */
export const OVERVIEW_RANGES = ["1D", "1W", "1M", "3M", "YTD", "ALL"] as const;
export type OverviewRange = (typeof OVERVIEW_RANGES)[number];

export function parseOverviewRange(v: string | null): OverviewRange {
  return (OVERVIEW_RANGES as readonly string[]).includes(v ?? "") ? (v as OverviewRange) : "1D";
}

export interface EquityView {
  series: TrendPoint[];
  /** Dotted reference line: the equity at the range start. */
  reference: number | undefined;
  /** "intraday" (1D monitor marks) or "daily" (reconciled closes). */
  source: "intraday" | "daily";
  change: number | null;
  changePct: number | null;
}

/**
 * Range -> series selection. `1D` plots today's 10-min monitor marks; every other range
 * plots reconciled daily closes (plus today's live mark as the last point). A response for
 * a different range than requested (a poll that raced a range click) is not plotted.
 */
export function equityView(e: EquitySection | undefined, range: OverviewRange): EquityView {
  const empty: EquityView = {
    series: [],
    reference: undefined,
    source: range === "1D" ? "intraday" : "daily",
    change: null,
    changePct: null,
  };
  if (!e || e.range !== range) return empty;
  const series = (e.series ?? [])
    .map((p) => ({ t: p.t, v: num(p.v) }))
    .filter((p): p is TrendPoint => p.v !== null)
    .sort((a, b) => Date.parse(a.t) - Date.parse(b.t));
  return {
    series,
    reference: num(e.start_value) ?? undefined,
    source: e.series_source ?? "daily",
    change: num(e.change),
    changePct: e.change_pct ?? null,
  };
}

// Title Case on the Tower (D50); Slack keeps sentence case (D22).
const KIND_LABEL: Record<string, string> = {
  vertical_debit: "Debit Vertical",
  vertical_credit: "Credit Vertical",
  long_call: "Long Call",
  long_put: "Long Put",
  iron_condor: "Iron Condor",
  calendar: "Calendar",
  diagonal: "Diagonal",
  butterfly: "Butterfly",
  strangle: "Strangle",
  straddle: "Straddle",
  covered_call: "Covered Call",
  cash_secured_put: "Cash-Secured Put",
};

/** `snake_case` -> `Snake Case` (each word capitalised). */
export function titleWords(s: string): string {
  return s
    .split(/[_\s]+/)
    .filter(Boolean)
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");
}

/** `vertical_debit` -> `Debit Vertical`; unknown kinds Title Case each word. */
export function structureLabel(kind: string | null | undefined): string {
  if (!kind) return "—";
  return KIND_LABEL[kind] ?? titleWords(kind);
}

export type Direction = "bullish" | "bearish" | "neutral";

/**
 * D50 direction after the structure label: `Bullish` / `Bearish` / `Neutral` + its colour. The
 * --pos / --neg family's text tokens (`--pos-text` / `--neg-text`): plain --pos on the light card
 * is ~3:1, under AA for caption text.
 */
export function directionView(d: Direction | null | undefined): { label: string; className: string } | null {
  if (!d) return null;
  const className = d === "bullish" ? "text-pos-text" : d === "bearish" ? "text-neg-text" : "text-secondary";
  return { label: titleWords(d), className };
}

/** Exit column: `pending · profit target`, `profit target`, or an em dash. */
export function exitStatus(p: Pick<PositionRow, "exit_pending" | "exit_reason">): string {
  const reason = p.exit_reason ? p.exit_reason.replace(/_/g, " ") : "";
  if (p.exit_pending) return reason ? `pending · ${reason}` : "pending";
  return reason || "—";
}

/** First violation's code (`max_alloc: …` -> `max_alloc`). */
export function violationCode(v: string | undefined): string | null {
  if (!v) return null;
  const i = v.indexOf(":");
  return (i > 0 ? v.slice(0, i) : v).trim();
}

export interface StepperState {
  reached: Stage;
  failedAt?: Stage;
  label: string;
}

const EXEC_DONE = new Set(["filled"]);
const EXEC_FAILED = new Set(["rejected", "cancelled", "unconfirmed", "expired", "partially_filled"]);
const APPROVAL_FAILED = new Set(["rejected", "expired", "not_actionable", "superseded", "cancelled"]);

/** Lifecycle position of a proposal: proposed -> gate -> approval -> execution -> filled. */
export function proposalStage(p: Pick<ProposalRow, "gate_passed" | "approval" | "execution">): StepperState {
  if (p.gate_passed === false) return { reached: "gate", failedAt: "gate", label: "gate fail" };
  if (p.gate_passed == null) return { reached: "proposed", label: "proposed" };
  const exec = p.execution ?? null;
  if (exec && EXEC_DONE.has(exec)) return { reached: "filled", label: "filled" };
  if (exec && EXEC_FAILED.has(exec))
    return { reached: "execution", failedAt: "execution", label: exec.replace(/_/g, " ") };
  if (exec) return { reached: "execution", label: exec.replace(/_/g, " ") };
  const appr = p.approval ?? null;
  if (appr === "approved") return { reached: "approval", label: "approved" };
  if (appr && APPROVAL_FAILED.has(appr))
    return { reached: "approval", failedAt: "approval", label: appr.replace(/_/g, " ") };
  if (appr === "pending") return { reached: "gate", label: "awaiting approval" };
  return { reached: "gate", label: "gate pass" };
}

/** Status strip tone: only the strip and P&L may use --neg / --warn (card rule). */
export function stripTone(o: Pick<Overview, "status">): "neg" | "warn" | "ok" {
  if (o.status.halted && !o.status.opens_only) return "neg";
  if (o.status.opens_only) return "warn"; // E3.9: new opens stopped, exits still run
  if ((o.status.alerts ?? []).length > 0) return "warn";
  return "ok";
}

/** Movers ranked by today's change, best to worst (D87; structures without one last). */
export function sortMovers<T extends { change_today?: number | null }>(movers: T[]): T[] {
  const key = (m: T) => (m.change_today == null ? Number.NEGATIVE_INFINITY : m.change_today);
  return [...movers].sort((a, b) => key(b) - key(a));
}

/** D87: Low / Med / High advisory label for an uncapped Greek (info only, no gate). */
export function greekRiskLabel(risk: "low" | "med" | "high" | null | undefined): { text: string; tone: "pos" | "warn" | "neg" | "muted" } {
  if (risk === "high") return { text: "Risk High", tone: "neg" };
  if (risk === "med") return { text: "Risk Med", tone: "warn" };
  if (risk === "low") return { text: "Risk Low", tone: "pos" };
  return { text: "Risk —", tone: "muted" };
}

export interface BenchmarkLine {
  symbol: string;
  key: string;
  changePct: number;
  color: string;
}

/** D87: benchmarks in neutral shades (theme-aware): SPY near-black, QQQ gray. */
export const BENCHMARK_COLORS: Record<string, string> = { SPY: "var(--text-primary)", QQQ: "var(--text-muted)" };

/**
 * D87: the equity series with each benchmark rebased onto it (benchmark ÷ its range-start
 * price × the portfolio's range-start equity), so all lines start at the same point and the
 * gap is relative performance. Points without a benchmark price carry no value for it.
 */
export function withBenchmarks(
  e: EquitySection | undefined,
  series: TrendPoint[],
  reference: number | undefined,
): { data: TrendPoint[]; lines: BenchmarkLine[] } {
  const benches = e?.benchmarks ?? [];
  const base = reference ?? series[0]?.v;
  if (!benches.length || base === undefined) return { data: series, lines: [] };
  const lines: BenchmarkLine[] = [];
  const byKey = new Map<string, Map<number, number>>();
  for (const b of benches) {
    const start = num(b.start_value);
    if (!start) continue;
    const key = `b_${b.symbol}`;
    const pts = new Map<number, number>();
    for (const p of b.series ?? []) {
      const v = num(p.v);
      if (v !== null) pts.set(Date.parse(p.t), (v / start) * base);
    }
    byKey.set(key, pts);
    lines.push({ symbol: b.symbol, key, changePct: b.change_pct, color: BENCHMARK_COLORS[b.symbol] ?? "var(--text-secondary)" });
  }
  const data = series.map((p) => {
    const row: TrendPoint = { ...p };
    for (const [key, pts] of byKey) row[key] = pts.get(Date.parse(p.t));
    return row;
  });
  return { data, lines };
}

export type AccountSplit = Schemas["AccountSplit"];

/** D129: the four tiles of the margin Buying Power panel plus the bar segments (equity =
 * available + collateral + invested; a negative invested is clamped to 0 in the bar only). */
export interface MarginSplitView {
  available: number;
  collateral: number;
  invested: number;
  cash: number;
  equity: number;
  stockBuyingPower: number | null;
  bar: { available: number; collateral: number; invested: number };
}

export function marginSplitView(a: AccountSplit): MarginSplitView | null {
  if (a.buying_power_kind !== "margin") return null;
  const cash = num(a.cash) ?? 0;
  const equity = num(a.equity) ?? 0;
  const invested = num(a.in_positions) ?? equity - cash;
  const available = num(a.available) ?? num(a.options_buying_power) ?? cash;
  const collateral = num(a.collateral) ?? Math.max(cash - available, 0);
  return {
    available,
    collateral,
    invested,
    cash,
    equity,
    stockBuyingPower: num(a.stock_buying_power),
    bar: { available, collateral, invested: Math.max(invested, 0) },
  };
}

/** Realized vs unrealized split for the ProportionBar (absolute magnitudes). */
export function pnlSplit(realized: number | null, unrealized: number | null): { realized: number; unrealized: number } {
  return { realized: Math.abs(realized ?? 0), unrealized: Math.abs(unrealized ?? 0) };
}

// ---------------------------------------------------------------------------
// E8.8b status row (D48): fixed slots, `label value` + a status dot, no nested pills.
// ---------------------------------------------------------------------------

export type SlotTone = "ok" | "warn" | "neg" | "none";

export interface StatusSlot {
  key: "account" | "trading" | "orders" | "tick" | "health" | "alerts";
  label: string;
  value: string;
  tone: SlotTone;
  /** Full text for the tooltip / accessible name. */
  title?: string;
  /** Halt only: reason line and age, shown under the HALTED / Opens halted pill. */
  detail?: string;
  /** E3.9: an opens-only halt (exits still run): `Opens halted` pill, --warn. */
  opensOnly?: boolean;
}

/** D92: the production account's display name (was "Control" in D69 specs). */
/**
 * The account slot is the account switcher's trigger, so it says "Arc Investor" for the
 * production account: the owner's switcher exception (2026-10-14, E25.6) to D108's
 * "Production" everywhere else.
 */
export const ARC_INVESTOR = "Arc Investor";

export interface StatusContext {
  now: number;
  tickS?: number;
  healthS?: number;
  env?: string;
  accountProfile?: string;
  /** Account being viewed: Arc Investor (default) or an arm's treatment name (E15.7). */
  account?: string;
}

/** `3m ago` -> `3m`; `just now` -> `now`. */
export function shortAge(at: string | null | undefined, now: number): string {
  if (!at) return "—";
  const a = formatAge(at, now);
  return a === "just now" ? "now" : a.replace(/ ago$/, "");
}

/** Heartbeat status in Title Case: `ok` -> `OK`, `failed` -> `Failed`. */
export function statusWord(status: string | null | undefined): string {
  if (!status) return "?";
  return status.toLowerCase() === "ok" ? "OK" : titleWords(status);
}

/** Where a start-of-day equity came from, when it is not Arc's own prior close (E29.5a). */
export function prevCloseNote(source: string | null | undefined): { text: string; title: string } | null {
  if (source === "broker_last_equity")
    return { text: "prev close: broker", title: "No Arc close for the prior session: baseline is the broker's last_equity" };
  if (source === "venue_sod")
    return {
      text: "prev close: Arc start-of-day reading",
      title: "Robinhood has no previous close: baseline is Arc's own reading before the open",
    };
  return null;
}

/** `paper` -> `Paper Trade` (D50 rev): the env only; the account profile goes in the slot tooltip. */
export function envLabel(env?: string): string {
  return env ? `${titleWords(env)} Trade` : "";
}

/** D92 account slot: `Paper Trade · Arc Investor` (or an arm's treatment name). */
export function accountLabel(env?: string, account: string = ARC_INVESTOR): string {
  return [envLabel(env), account].filter(Boolean).join(" · ");
}

/** `Fri 10-16 14:00` -> `14:00` (ET). */
function etClock(at: string): string {
  return formatEt(at).slice(-5);
}

/**
 * E3.9 (D122): the halt line's live context, `at 14:00 ET · now −2.77%`, so a frozen
 * reason (`day loss 3.01% …`) never reads as a P&L mismatch with the current day P&L.
 */
export function haltWhen(at: string | null | undefined, dayPct: number | null | undefined): string {
  const parts: string[] = [];
  if (at) parts.push(`at ${etClock(at)} ET`);
  if (dayPct !== null && dayPct !== undefined && Number.isFinite(dayPct)) parts.push(`now ${formatPercent(dayPct)}`);
  return parts.join(" · ");
}

/**
 * E34.4: every active halt with its scope, reason, actor and start, newest first. Empty for one
 * halt or none (the Trading slot already says it all).
 */
export function haltLines(s: Overview["status"]): { id: string; text: string }[] {
  const halts = s.halts ?? [];
  if (halts.length < 2) return [];
  return halts.map((h) => ({
    id: h.id,
    text: `${h.scope === "opens" ? "Opens only (exits run)" : "Everything (exits too)"} · ${h.reason} · ${h.actor}${h.at ? ` · since ${formatEt(h.at)}` : ""}`,
  }));
}

/**
 * Slot order (fixed, D92; was D50 Trading · env · Health · Orders · Tick · Alerts):
 * Account · Trading · Orders · Tick · Health · Alerts. The account slot reads
 * `Paper Trade · Arc Investor`; Trading carries the account's session count, `Enabled (7)`;
 * Tick shows minutes (`4m`; D92 rev, owner dropped seconds). A halt replaces the Trading slot (`HALTED`, reason, age);
 * an opens-only halt (E11.4/E3.9: exits still run) reads `Opens halted` in --warn, with when it
 * fired and the live day P&L (`at 14:00 ET · now −2.77%`).
 * a stale or non-ok heartbeat turns its slot --warn. Values are Title Case.
 */
export function statusRow(o: Pick<Overview, "status"> & Partial<Pick<Overview, "day_pnl">>, ctx: StatusContext): StatusSlot[] {
  const s = o.status;
  const slots: StatusSlot[] = [];
  const account = ctx.account ?? ARC_INVESTOR;
  const envTitle = [account, ctx.env && `environment ${ctx.env}`, ctx.accountProfile && `account profile ${ctx.accountProfile}`]
    .filter(Boolean)
    .join(" · ");
  slots.push({ key: "account", label: "", value: accountLabel(ctx.env, account), tone: "none", title: envTitle });
  const n = s.sessions ?? null;
  const since = s.sessions_since ? ` since ${s.sessions_since}` : "";
  const sessionsTitle = n === null ? "" : ` · ${n} trading session${n === 1 ? "" : "s"}${since}`;
  if (s.halted && s.halt) {
    const at = s.halt.at ? `${shortAge(s.halt.at, ctx.now)} · since ${formatEt(s.halt.at)}` : "";
    const more = s.active_halts > 1 ? ` · ${s.active_halts} active` : "";
    const opensOnly = !!s.opens_only;
    const when = haltWhen(s.halt.at, o.day_pnl?.day_pct);
    slots.push({
      key: "trading",
      label: opensOnly ? "Opens halted" : "HALTED",
      value: s.halt.at ? shortAge(s.halt.at, ctx.now) : "",
      tone: opensOnly ? "warn" : "neg",
      opensOnly,
      detail: when ? `${s.halt.reason} · ${when}` : `${s.halt.reason}`,
      title:
        (opensOnly ? `New opens halted by ${s.halt.actor} (exits still run): ` : `Halted by ${s.halt.actor}: `) +
        `${s.halt.reason}${at ? ` (${at})` : ""}${more}${sessionsTitle}`,
    });
  } else {
    slots.push({
      key: "trading",
      label: "Trading",
      value: n === null ? "Enabled" : `Enabled (${n})`,
      tone: "ok",
      title: `Trading enabled (no active halt)${sessionsTitle}`,
    });
  }
  const b = s.order_budget;
  if (b) {
    const tier = b.tier && b.tier !== "normal" ? ` · ${titleWords(b.tier)}` : "";
    slots.push({
      key: "orders",
      label: "Orders",
      value: `${b.used}/${b.limit}${tier}`,
      tone: tier ? "warn" : "ok",
      title: `Order budget: ${b.used} of ${b.limit} today${tier}${b.as_of ? ` · as of ${formatEt(b.as_of)} ET` : ""}`,
    });
  } else {
    slots.push({ key: "orders", label: "Orders", value: "—", tone: "none", title: "No order budget in the monitor heartbeat yet" });
  }
  const beat = (key: "tick" | "health", label: string, at: string | null | undefined, status: string | null | undefined, cadence?: number): StatusSlot => {
    if (!at) return { key, label, value: "No data", tone: "none", title: `${label}: no heartbeat yet` };
    const stale = cadence !== undefined && isStale(at, cadence, ctx.now);
    const bad = !!status && status !== "ok";
    const age = shortAge(at, ctx.now);
    const value = key === "health" || bad ? `${statusWord(status)} ${age}` : age;
    const note = stale ? ` · stale (after ${Math.round((STALE_FACTOR * (cadence ?? 0)) / 60)}m)` : "";
    return {
      key,
      label,
      value,
      tone: stale || bad ? "warn" : "ok",
      title: `${label} ${status ? statusWord(status) : ""} · as of ${formatEt(at)} ET${note}`.replace(/\s+/g, " "),
    };
  };
  slots.push(beat("tick", "Tick", s.tick_at, s.tick_status, ctx.tickS));
  slots.push(beat("health", "Health", s.health_at, s.health_status, ctx.healthS));
  const k = (s.alerts ?? []).length;
  slots.push({ key: "alerts", label: "Alerts", value: String(k), tone: k > 0 ? "warn" : "ok", title: `${k} open alert${k === 1 ? "" : "s"}` });
  return slots;
}

/** Greeks row value `2.1 / 300` (used / cap), cap omitted when unknown. */
export function usedOfCap(used: string, cap: string | null): string {
  return cap === null ? used : `${used} / ${cap}`;
}

// -- E13.14 (D56): the exit path on the Positions page ---------------------------------

export type ExitPathStrip = Schemas["ExitPathStrip"];
export type ExitTone = "pos" | "neg" | "warn" | "neutral";

/** The exit-path columns and strip (always on since E13.15; `deterministic` = an old fixture). */
export function exitPathVisible(strip: ExitPathStrip | null | undefined): boolean {
  return !!strip && strip.mode !== "deterministic";
}

/** `Research · 1 mandatory pending · 2 cases today · 1 close proposed · 1 hold` */
export function exitPathStripText(s: ExitPathStrip): string {
  const mode = s.mode.charAt(0).toUpperCase() + s.mode.slice(1);
  return [
    mode,
    `${s.mandatory_pending} mandatory pending`,
    `${s.cases_today} ${s.cases_today === 1 ? "case" : "cases"} today`,
    `${s.closes_proposed_today} ${s.closes_proposed_today === 1 ? "close" : "closes"} proposed`,
    `${s.holds_today} ${s.holds_today === 1 ? "hold" : "holds"}`,
  ].join(" · ");
}

/** Exit watch chip: `Review · Weakened` (warn), `Hold · Intact` (neutral), broken = neg. */
export function exitWatchChip(p: Pick<PositionRow, "exit_watch">): { text: string; tone: ExitTone } | null {
  const w = p.exit_watch;
  if (!w) return null;
  const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
  const tone: ExitTone = w.thesis_status === "broken" ? "neg" : w.action === "review" ? "warn" : "neutral";
  return { text: `${cap(w.action)} · ${cap(w.thesis_status)}`, tone };
}

/** Exit case cell: `Close · EV −$6.50` (EV = remaining managed when known, else hold). */
export function exitCaseText(p: Pick<PositionRow, "exit_case">): string | null {
  const c = p.exit_case;
  if (!c) return null;
  const ev = c.remaining_ev_managed ?? c.remaining_ev_hold;
  const rec = c.recommendation === "close" ? "Close" : "Hold";
  if (ev == null) return rec;
  const abs = Math.abs(ev).toFixed(2);
  return `${rec} · EV ${ev < 0 ? "−" : ""}$${abs}`;
}

/** Risk verdict chip: `Close` (neg), `Hold` (pos), `Unavailable` (warn). */
export function exitVerdictChip(p: Pick<PositionRow, "exit_review">): { text: string; tone: ExitTone } | null {
  const v = p.exit_review;
  if (!v) return null;
  if (v.unavailable) return { text: "Unavailable", tone: "warn" };
  return v.verdict === "close" ? { text: "Close", tone: "neg" } : { text: "Hold", tone: "pos" };
}

/** Mandatory signal label: `stop`, `DTE exit`, `expiry`. */
export function mandatoryLabel(s: string | null | undefined): string | null {
  if (!s) return null;
  return s === "dte_exit" ? "DTE exit" : s.replace(/_/g, " ");
}

/** Positions with anything to show in the exit-path details list. */
export function exitPathRows(rows: PositionRow[]): PositionRow[] {
  return rows.filter((p) => p.exit_watch || p.exit_case || p.exit_review || p.mandatory_signal);
}
