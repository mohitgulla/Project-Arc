import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";

import { useNow } from "../components/AsOfBadge";
import { CappedList, LIST_CAP } from "../components/CappedList";
import { Card } from "../components/Card";
import { ChangePill } from "../components/ChangePill";
import { EmptyState } from "../components/EmptyState";
import { Freshness } from "../components/Freshness";
import { InfoTip } from "../components/InfoTip";
import { KeyValueList } from "../components/KeyValueList";
import { Money } from "../components/Money";
import { PillGrid } from "../components/PillGrid";
import { ProgressRow } from "../components/ProgressRow";
import { ProportionBar } from "../components/ProportionBar";
import { RangeControl } from "../components/RangeControl";
import { StatCard } from "../components/StatCard";
import { StatusStepper } from "../components/StatusStepper";
import { StructureLabel } from "../components/StructureLabel";
import { TickerPill } from "../components/TickerPill";
import { Tile, TileRow } from "../components/Tile";
import { TrendChart } from "../components/TrendChart";
import { num } from "../lib/api";
import {
  STALE_FACTOR,
  formatEt,
  formatMoney,
  formatNumber,
  formatPercent,
  isStale,
  olderSource,
} from "../lib/format";
import {
  OVERVIEW_RANGES,
  directionView,
  equityView,
  greekRiskLabel,
  haltLines,
  marginSplitView,
  parseOverviewRange,
  pnlSplit,
  proposalStage,
  shortAge,
  sortMovers,
  statusRow,
  stripTone,
  usedOfCap,
  violationCode,
  withBenchmarks,
  type StatusSlot,
  type AccountSplit,
  type ActivityItem,
  type MarginSplitView,
  type Overview,
  type OverviewRange,
  prevCloseNote,
} from "../lib/overview";
import {
  alsoInTitle,
  carriedTitle,
  memberDetail,
  moreLabel,
  pickHeader,
  pickScore,
  pickSections,
  PICK_LEGEND_INFO,
  universeHref,
  type Universe,
} from "../lib/universe";
import { sleeveUsageLine } from "../lib/sleeves";
import { useControlMeta, useMeta, useOps, useOverview } from "../lib/useApi";
import { useArmState } from "../lib/armContext";
import { switcherLabel } from "../lib/arm";
import { ArmSwitcher, Chevron } from "../components/ArmSwitcher";
import { PositionsTable } from "./PositionsTable";

const PROPOSAL_STAGES = ["proposed", "gate", "approval", "execution", "filled"] as const;

/** Cadence (s) of the producing jobs, from /api/meta; stale = 3x (AsOfBadge). */
function useCadences() {
  const meta = useMeta();
  const c = meta.data?.cadences ?? {};
  return {
    monitor: c.monitor?.every_s,
    reconcile: c["broker.reconcile"]?.every_s,
    tick: c.tick?.every_s,
    health: c.health?.every_s,
    caps: meta.data?.gate_caps,
    env: meta.data?.env,
    accountProfile: meta.data?.account_profile,
  };
}

// ---------------------------------------------------------------------------
// Status strip
// ---------------------------------------------------------------------------

const DOT: Record<StatusSlot["tone"], string> = {
  ok: "bg-pos",
  warn: "bg-warn",
  neg: "bg-neg",
  none: "bg-track",
};

/** One fixed cell: `● label value`; stale / non-ok turns the value --warn (no pill). */
function SlotCell({ slot }: { slot: StatusSlot }) {
  return (
    <>
      <span className={`h-2 w-2 shrink-0 rounded-full ${DOT[slot.tone]}`} aria-hidden="true" />
      <span className="min-w-0 truncate">
        {slot.label && <span className="text-secondary">{slot.label} </span>}
        <span className={`font-semibold tabular-nums ${slot.tone === "warn" ? "text-warn" : "text-primary"}`}>{slot.value}</span>
      </span>
    </>
  );
}

/** Phone cells are tight (px-1, gap-1.5) so `Orders 0/200` and `Paper Trade · Arc Investor` fit at 390–520 px (D99). */
const CELL = "flex min-h-[44px] min-w-0 items-center gap-1.5 rounded-control px-1 text-caption tablet:min-h-[32px] tablet:gap-2 tablet:px-2";
/** D92 groups: Account ‖ Trading ‖ Orders · Tick · Health · Alerts (a divider before each group on desktop). */
const GROUP_START = "tablet:border-l tablet:border-line tablet:pl-4";
/** Phone (≤ 768 px) grid: row 1 Account | Trading (2 + 2 cols), row 2 Orders | Tick | Health | Alerts
 * (columns sized to their usual text so `Orders 0/200` and `Health Failed 30m` fit at 520 px, D99).
 * Below 480 px: 2 columns (left one wider for the account name), rows Account | Trading,
 * Orders | Tick, Health | Alerts. */
const PHONE_SPAN: Partial<Record<StatusSlot["key"], string>> = { account: "min-[480px]:col-span-2", trading: "min-[480px]:col-span-2" };

/**
 * Status row (D92; was D48/D50): fixed slots Account · Trading · Orders · Tick · Health · Alerts,
 * each `label value` with a status dot. The account slot (`Paper Trade · Arc Investor`, the switcher) has a
 * neutral dot; Trading carries the session count (`Enabled (7)`); Tick is `4m`. A 4-column
 * grid up to 768 px (row 1 Account | Trading, row 2 the four checks); one row above, with a
 * divider before Trading and before Orders. A halt replaces the Trading slot with HALTED +
 * reason + age (full width on a phone).
 */
function StatusStrip({ o, cad, now }: { o: Overview; cad: ReturnType<typeof useCadences>; now: number }) {
  const [open, setOpen] = useState(false);
  const s = o.status;
  const tone = stripTone(o);
  const alerts = s.alerts ?? [];
  const { arm } = useArmState();
  const armsMeta = useControlMeta().data?.arms;
  const slots = statusRow(o, {
    now,
    tickS: cad.tick,
    healthS: cad.health,
    env: cad.env,
    accountProfile: cad.accountProfile,
    // the account slot is the switcher's trigger: "Arc Investor" for production (owner exception)
    account: switcherLabel(arm, armsMeta),
  });
  const border = tone === "neg" ? "border-neg" : tone === "warn" ? "border-warn" : "border-line";
  const groupStart = (key: StatusSlot["key"]) => (key === "trading" || key === "orders" ? GROUP_START : "");
  return (
    <section
      data-testid="status-strip"
      data-tone={tone}
      className={`arc-card flex flex-col gap-2 border ${border} !py-2 max-tablet:!px-3`}
      aria-label="Trading status"
    >
      <ul className="grid grid-cols-[minmax(0,1.1fr)_minmax(0,0.9fr)] gap-x-0.5 gap-y-1 min-[480px]:grid-cols-[minmax(0,1.15fr)_minmax(0,0.8fr)_minmax(0,1.35fr)_minmax(0,0.9fr)] tablet:flex tablet:flex-wrap tablet:items-center tablet:gap-x-4" data-testid="status-slots">
        {slots.map((slot) => {
          const span = PHONE_SPAN[slot.key] ?? "";
          if (slot.key === "trading" && (slot.tone === "neg" || slot.opensOnly))
            return (
              <li key={slot.key} className={`${CELL} col-span-2 flex-wrap py-1 min-[480px]:col-span-4 ${GROUP_START}`} data-testid="halt-banner" data-scope={slot.opensOnly ? "opens" : "all"} title={slot.title}>
                <span className={`rounded-pill px-2 py-0.5 font-bold ${slot.opensOnly ? "bg-warn-bg text-warn-text" : "bg-neg-bg text-neg-text"}`}>{slot.label}</span>
                <span className="min-w-0 text-primary [overflow-wrap:anywhere]">{slot.detail}</span>
                <span className="text-muted tabular-nums">
                  {s.halt?.actor}
                  {slot.value && <> · {slot.value}</>}
                  {s.active_halts > 1 && <> · {s.active_halts} active</>}
                </span>
                {haltLines(s).map((h) => (
                  <span key={h.id} className="w-full text-secondary [overflow-wrap:anywhere]" data-testid="halt-line">
                    {h.text}
                  </span>
                ))}
              </li>
            );
          if (slot.key === "alerts")
            return (
              <li key={slot.key} className="min-w-0">
                <button
                  type="button"
                  aria-expanded={open}
                  aria-controls="status-alerts"
                  disabled={alerts.length === 0}
                  onClick={() => setOpen(!open)}
                  className={`${CELL} arc-press w-full text-left enabled:hover:bg-hover`}
                  title={slot.title}
                  data-testid="alerts-toggle"
                >
                  <SlotCell slot={slot} />
                  {alerts.length > 0 && (
                    <span aria-hidden="true" className="text-micro text-muted">
                      {open ? "▲" : "▼"}
                    </span>
                  )}
                </button>
              </li>
            );
          const testid = slot.key === "account" ? "account-slot" : slot.key === "orders" ? "order-budget" : `slot-${slot.key}`;
          // E15.7 (D92, D103): the account slot is the Tower's one master account switcher.
          if (slot.key === "account")
            return (
              <li key={slot.key} className={`min-w-0 ${span}`} data-testid={testid}>
                <ArmSwitcher className={CELL} title={slot.title}>
                  <SlotCell slot={slot} />
                  <Chevron />
                </ArmSwitcher>
              </li>
            );
          return (
            <li key={slot.key} className={`${CELL} ${span} ${groupStart(slot.key)}`} title={slot.title} data-testid={testid}>
              <SlotCell slot={slot} />
            </li>
          );
        })}
      </ul>
      {open && alerts.length > 0 && (
        <div id="status-alerts" className="border-t border-line pt-2">
          <CappedList className="grid gap-1 text-caption" testid="status-alerts" noun="alerts">
            {alerts.map((a) => (
              <li key={a.key} className="flex flex-wrap gap-x-3">
                <span className="font-semibold text-warn">{a.kind.replace(/_/g, " ")}</span>
                <span className="min-w-0 text-primary [overflow-wrap:anywhere]">{a.message}</span>
                {a.opened_at && <span className="text-muted tabular-nums">{shortAge(a.opened_at, now)}</span>}
              </li>
            ))}
          </CappedList>
        </div>
      )}
    </section>
  );
}

// ---------------------------------------------------------------------------
// Equity + P&L
// ---------------------------------------------------------------------------

function EquityCard({ o, range, cad }: { o: Overview; range: OverviewRange; cad: ReturnType<typeof useCadences> }) {
  const e = o.equity;
  const v = equityView(e, range);
  const bench = withBenchmarks(e.range === range ? e : undefined, v.series, v.reference);
  const value = num(e.value);
  const startNote = prevCloseNote(e.start_source);
  return (
    <StatCard
      title={
        <span className="flex items-center gap-2">
          Equity
          {e.source === "reconciled" && (
            <span className="rounded-pill bg-control px-2 py-0.5 text-micro text-secondary">reconciled</span>
          )}
        </span>
      }
      headerExtra={
        <InfoTip label="About the equity series" testid="equity-info">
          {v.source === "intraday" ? "Today's 10-min monitor marks." : "Reconciled daily closes."}
        </InfoTip>
      }
      value={value === null ? "—" : <Money value={value} kind="equity" />}
      change={
        v.change !== null && v.changePct !== null ? (
          <span className="inline-flex items-center gap-2">
            <ChangePill value={v.changePct} metric="equity" />
            <span className="text-caption text-secondary">
              <Money value={v.change} kind="pnl" explicitSign />
            </span>
          </span>
        ) : undefined
      }
      comparison={
        v.reference !== undefined ? (
          <span data-testid="equity-comparison">
            vs {formatMoney(v.reference, "equity")} at {e.start_label ?? "range start"}
            {startNote && <span className="text-muted" title={startNote.title}> · {startNote.text}</span>}
          </span>
        ) : undefined
      }
      freshness={{
        at: e.value_at,
        cadenceS: e.source === "intraday" ? cad.monitor : cad.reconcile,
        label: e.source === "intraday" ? "monitor mark" : "reconcile",
      }}
    >
      {/* D50: the range selector sits below the hero; no date range beside it (D104). */}
      <div className="mb-3 flex flex-wrap items-center gap-x-4 gap-y-1" data-testid="equity-range">
        <RangeControl fallback="1D" ranges={OVERVIEW_RANGES} size="sm" />
      </div>
      {v.series.length > 1 ? (
        <TrendChart
          data={bench.data}
          reference={v.reference}
          kind="equity"
          overlays={bench.lines.map((l) => ({ key: l.key, label: l.symbol, color: l.color }))}
        />
      ) : (
        <EmptyState caption={range === "1D" ? "No monitor marks today yet." : "No reconciled days in this range."} />
      )}
      {v.series.length > 1 && bench.lines.length > 0 && (
        <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-caption tabular-nums" data-testid="equity-benchmarks">
          {bench.lines.map((l) => {
            const gap = v.changePct == null ? null : (v.changePct - l.changePct) * 100;
            return (
              <li key={l.symbol} className="flex items-center gap-1.5" data-testid={`benchmark-${l.symbol}`}>
                <span className="h-0 w-3 border-t-2 border-dashed" style={{ borderColor: l.color }} aria-hidden="true" />
                <span className="text-secondary">{l.symbol}</span>
                <span className="font-semibold text-primary">{formatPercent(l.changePct, { explicitSign: true })}</span>
                {gap !== null && (
                  <span className={gap >= 0 ? "text-pos-text" : "text-neg-text"} title={`Portfolio minus ${l.symbol}, percentage points`}>
                    ({gap >= 0 ? "+" : "−"}
                    {formatNumber(Math.abs(gap), 2)} pts)
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      )}
      <AccountSplitRow o={o} cad={cad} />
    </StatCard>
  );
}

/** D87: cash available to trade vs equity held in open positions (latest monitor mark).
 *  D129: on a margin profile the panel becomes Buying Power (available / collateral / invested / cash). */
function AccountSplitRow({ o, cad }: { o: Overview; cad: ReturnType<typeof useCadences> }) {
  const a = o.account;
  if (!a) return null;
  const margin = marginSplitView(a);
  if (margin) return <MarginSplitRow a={a} v={margin} cad={cad} />;
  const cash = num(a.cash) ?? 0;
  const held = num(a.in_positions) ?? 0;
  const equity = num(a.equity) ?? 0;
  const share = (x: number) => (equity ? formatPercent(x / equity) : "—");
  return (
    <div className="mt-4 border-t border-line pt-3" data-testid="account-split">
      <div className="mb-2 flex items-center gap-2 text-caption text-secondary">
        Cash vs Invested
        <Freshness at={a.at} cadenceS={cad.monitor} label="monitor mark" />
        <InfoTip label="About the cash split" testid="account-split-info" formula="Invested = equity − cash">
          Cash is what the account can spend on new debit trades (cash account: options buying power = cash).
          Invested is the marked value of the open structures, locked up until they close.
        </InfoTip>
      </div>
      <dl className="grid grid-cols-2 gap-3">
        {(
          [
            ["Cash (available)", cash, "var(--accent-bar)"],
            ["Invested", held, "var(--series-1)"],
          ] as const
        ).map(([label, value, color]) => (
          <div key={label} className="min-w-0">
            <dt className="flex items-center gap-2 text-caption text-secondary">
              <span className="h-2 w-2 rounded-full" style={{ background: color }} aria-hidden="true" />
              {label}
            </dt>
            <dd className="text-title font-semibold tabular-nums">
              <Money value={value} kind="equity" /> <span className="text-caption font-normal text-secondary">{share(value)}</span>
            </dd>
          </div>
        ))}
      </dl>
      <div className="mt-2">
        <ProportionBar
          legend={false}
          segments={[
            { label: "Cash (available)", value: cash, color: "var(--accent-bar)" },
            { label: "Invested", value: held, color: "var(--series-1)" },
          ]}
        />
      </div>
    </div>
  );
}

/** D129: margin profile — what new trades can open with is options buying power, not cash. */
function MarginSplitRow({ a, v, cad }: { a: AccountSplit; v: MarginSplitView; cad: ReturnType<typeof useCadences> }) {
  const share = (x: number) => (v.equity ? formatPercent(x / v.equity) : "—");
  const tiles = [
    ["Available to trade", v.available, "var(--accent-bar)"],
    ["Collateral held", v.collateral, "var(--series-2)"],
    ["Invested", v.invested, "var(--series-1)"],
    ["Cash", v.cash, null],
  ] as const;
  return (
    <div className="mt-4 border-t border-line pt-3" data-testid="account-split">
      <div className="mb-2 flex items-center gap-2 text-caption text-secondary" data-testid="account-split-margin">
        Buying Power
        <Freshness at={a.at} cadenceS={cad.monitor} label="monitor mark" />
        <InfoTip
          label="About buying power"
          testid="account-split-info"
          formula="Available = options buying power · Collateral = cash − options buying power · Invested = equity − cash"
        >
          Available is what new options trades can open with on this margin account. Collateral is what the broker holds
          against open spreads; Invested is the net mark of the open structures (negative when short premium dominates).
        </InfoTip>
      </div>
      <dl className="grid grid-cols-2 gap-3">
        {tiles.map(([label, value, color]) => (
          <div key={label} className="min-w-0">
            <dt className="flex items-center gap-2 text-caption text-secondary">
              {color && <span className="h-2 w-2 rounded-full" style={{ background: color }} aria-hidden="true" />}
              {label}
            </dt>
            <dd className="text-title font-semibold tabular-nums">
              <Money value={value} kind="equity" /> <span className="text-caption font-normal text-secondary">{share(value)}</span>
            </dd>
          </div>
        ))}
      </dl>
      <div className="mt-2">
        <ProportionBar
          legend={false}
          segments={[
            { label: "Available to trade", value: v.bar.available, color: "var(--accent-bar)" },
            { label: "Collateral held", value: v.bar.collateral, color: "var(--series-2)" },
            { label: "Invested", value: v.bar.invested, color: "var(--series-1)" },
          ]}
        />
      </div>
      {v.stockBuyingPower !== null && (
        <p className="mt-2 text-caption text-secondary" data-testid="account-split-stock-bp">
          Stock buying power {formatMoney(v.stockBuyingPower, "equity")} (4×) — not usable for options.
        </p>
      )}
    </div>
  );
}

function PnlCard({ o, cad }: { o: Overview; cad: ReturnType<typeof useCadences> }) {
  const d = o.day_pnl;
  const day = num(d.day_pnl);
  const realized = num(d.realized);
  const unrealized = num(d.unrealized);
  const split = pnlSplit(realized, unrealized);
  const perf = d.performance;
  const pct = (v: number | null | undefined) => (v == null ? "—" : formatPercent(v, { explicitSign: true }));
  const money = (v: number | null | undefined) => (v == null ? "—" : formatMoney(v, "pnl", { explicitSign: true }));
  // Mixed sources (D48): the header badges the older of realized (reconcile) and unrealized
  // (monitor mark); the per-value dots below stay inline.
  const pnlFreshness = olderSource([
    { at: d.realized_at, cadenceS: cad.reconcile, label: "realized · reconcile" },
    { at: d.unrealized_at, cadenceS: cad.monitor, label: "unrealized · monitor mark" },
  ]) ?? {
    at: d.as_of,
    cadenceS: d.source === "intraday" ? cad.monitor : cad.reconcile,
    label: d.source === "intraday" ? "monitor mark" : "reconcile",
  };
  const prevNote = prevCloseNote(d.prev_close_source);
  return (
    <StatCard
      title="P&L Today"
      value={day === null ? "—" : <Money value={day} kind="pnl" explicitSign />}
      change={d.day_pct != null ? <ChangePill value={d.day_pct} metric="pnl" /> : undefined}
      comparison={
        d.prev_equity != null ? (
          <span title={prevNote?.title ?? "Arc's own prior-session close mark"}>
            vs prior close {formatMoney(num(d.prev_equity) ?? 0, "equity")}
            {prevNote && <span className="text-muted"> · {prevNote.text}</span>}
          </span>
        ) : undefined
      }
      freshness={pnlFreshness}
    >
      <dl className="grid grid-cols-2 gap-3" data-testid="pnl-split">
        {(
          [
            ["Realized", realized, d.realized_at, cad.reconcile, "reconcile"],
            ["Unrealized", unrealized, d.unrealized_at, cad.monitor, "monitor mark"],
          ] as const
        ).map(([label, v, at, cadence, src]) => (
          <div key={label} className="min-w-0">
            <dt className="flex flex-wrap items-center gap-x-2 text-caption text-secondary">
              {label}
              <Freshness at={at} cadenceS={cadence} label={src} />
            </dt>
            <dd className="text-title font-semibold tabular-nums">{v === null ? "—" : <Money value={v} kind="pnl" explicitSign />}</dd>
          </div>
        ))}
      </dl>
      <div className="mt-3">
        <ProportionBar
          legend={false}
          segments={[
            { label: "Realized", value: split.realized, color: "var(--accent-bar)" },
            { label: "Unrealized", value: split.unrealized, color: "var(--series-1)" },
          ]}
        />
      </div>
      <div className="mt-3 text-caption" data-testid="mtd-ytd">
        <KeyValueList
          items={[
            {
              label: "MTD",
              value: (
                <>
                  {money(perf?.mtd_pnl)} <span className="font-normal text-secondary">({pct(perf?.mtd_pct)})</span>
                </>
              ),
            },
            {
              label: "YTD",
              value: (
                <>
                  {money(perf?.ytd_pnl)} <span className="font-normal text-secondary">({pct(perf?.ytd_pct)})</span>
                </>
              ),
              hint: d.performance_day ? `through ${d.performance_day}` : undefined,
            },
          ]}
        />
      </div>
    </StatCard>
  );
}

// ---------------------------------------------------------------------------
// Greeks vs caps
// ---------------------------------------------------------------------------

type GateCapsMeta = {
  portfolio_dollar_delta_cap_pct?: number;
  portfolio_beta_delta_cap_pct?: number;
  portfolio_vega_cap_pct?: number;
};

/** An advisory band for tip text: `0.25%` of equity. */
function bandText(pct: number | undefined): string {
  return pct == null ? "—" : `${formatNumber(pct * 100, 2)}%`;
}

const RISK_TONE = {
  pos: "bg-pos-bg text-pos-text",
  warn: "bg-warn-bg text-warn-text",
  neg: "bg-neg-bg text-neg-text",
  muted: "bg-control text-muted",
} as const;

/** D87: an uncapped Greek on its own line: label · value · info-only Risk Low/Med/High. */
function AdvisoryRow({
  label,
  value,
  risk,
  info,
  testid,
}: {
  label: string;
  value: number | null;
  risk: "low" | "med" | "high" | null | undefined;
  info: React.ReactNode;
  testid: string;
}) {
  const r = greekRiskLabel(risk);
  return (
    <div className="flex items-center justify-between gap-3 border-t border-line py-2 text-caption" data-testid={testid}>
      <span className="flex min-w-0 items-center text-secondary">
        {label}
        {info}
      </span>
      <span className="flex shrink-0 items-center gap-2">
        <span className="font-semibold text-primary tabular-nums">{value == null ? "—" : formatMoney(value, "pnl")}</span>
        <span
          className={`rounded-pill px-2 py-0.5 text-micro font-semibold ${RISK_TONE[r.tone]}`}
          data-testid={`${testid}-risk`}
          data-risk={risk ?? "none"}
          title="Advisory only: no cap, the gate does not read it"
        >
          {r.text}
        </span>
      </span>
    </div>
  );
}

/** A cap share for tip text, from /api/meta (effective config): `100%`, `1%`, or `cap`. */
function capText(pct: number | undefined): string {
  return pct == null ? "cap" : `${formatNumber(pct * 100, 2)}%`;
}

function GreeksCard({ o, monitorS, caps }: { o: Overview; monitorS?: number; caps?: GateCapsMeta }) {
  const g = o.greeks.greeks;
  const now = useNow();
  // Judged in the browser too, so the badge appears between polls (and with the tab asleep).
  const cadence = monitorS ?? o.stale_after_s / STALE_FACTOR;
  const stale = o.marks_stale || isStale(g.at, cadence, now);
  // D57: the gate caps dollar delta (Σ Δ × spot); a pre-D57 heartbeat has none (—).
  // D116 (E3.8): debit verticals / long options count at signed max loss in both caps;
  // the plain Σ Δ × spot is shown in the tip (— on a heartbeat written before E3.8).
  const dollarDelta = g.dollar_delta ?? null;
  const dollarDeltaRaw = g.dollar_delta_raw ?? null;
  const dollarCap = g.dollar_delta_cap ?? null;
  // D62: beta-weighted dollar delta (SPY-equivalent); a pre-D62 heartbeat has none (—).
  const betaDelta = g.beta_dollar_delta ?? null;
  const betaDeltaRaw = g.beta_dollar_delta_raw ?? null;
  const betaCap = g.beta_delta_cap ?? null;
  const betaRows = Object.entries(g.delta_by_underlying ?? {}).sort(
    ([, a], [, b]) => Math.abs(b.beta_dollar_delta) - Math.abs(a.beta_dollar_delta),
  );
  const vegaUsd = g.vega_usd ?? null;
  const byUnderlying = Object.entries(o.greeks.max_loss_by_underlying ?? {});
  const cap = num(o.greeks.per_underlying_cap);
  return (
    <Card
      title="Greeks vs Caps"
      freshness={{ at: g.at, cadenceS: cadence, label: "monitor mark", stale, testid: "greeks-freshness" }}
    >
      {!g.valued && g.at == null ? (
        <EmptyState caption="No monitor run yet." />
      ) : (
        <div className="grid">
          <ProgressRow
            label="|$Δ| net dollar delta"
            info={
              <InfoTip
                label="About net dollar delta"
                testid="greeks-info-dollar-delta"
                formula={
                  <>
                    |Σ Δ × spot| ≤ {capText(caps?.portfolio_dollar_delta_cap_pct)} × equity
                    <span className="mt-1 block" data-testid="greeks-debit-max-loss-note">
                      Debit structures count at max loss: debit verticals and long calls/puts add sign(Δ) × max loss,
                      not Δ × spot.
                    </span>
                    <span className="block" data-testid="greeks-dollar-delta-raw">
                      Plain Σ Δ × spot: {dollarDeltaRaw === null ? "—" : formatMoney(dollarDeltaRaw, "allocation")}
                    </span>
                  </>
                }
              >
                How many dollars of stock the whole book behaves like (longs minus shorts).
              </InfoTip>
            }
            value={usedOfCap(
              dollarDelta === null ? "—" : formatMoney(dollarDelta, "allocation"),
              dollarCap != null ? formatMoney(dollarCap, "allocation") : null,
            )}
            fraction={dollarDelta !== null && dollarCap ? Math.abs(dollarDelta) / dollarCap : 0}
            warnAt={0.8}
          />
          <ProgressRow
            label="|β$Δ| beta-weighted net dollar delta"
            info={
              <InfoTip
                label="About beta-weighted net dollar delta"
                testid="greeks-info-beta-delta"
                formula={
                  <>
                    |Σ Δ × spot × max(β,1)| ≤ {capText(caps?.portfolio_beta_delta_cap_pct)} × equity · β = 1y daily vs SPY
                    <span className="mt-1 block">
                      Debit structures count at max loss × max(β,1). Plain Σ Δ × spot × max(β,1):{" "}
                      {betaDeltaRaw === null ? "—" : formatMoney(betaDeltaRaw, "allocation")}
                    </span>
                    {betaRows.length > 0 && (
                      <span className="mt-1 block" data-testid="greeks-beta-breakdown">
                        {betaRows.map(([t, r]) => (
                          <span key={t} className="block">
                            {t} β {r.beta.toFixed(2)}
                            {r.beta_source === "default" ? " (default)" : ""} ·{" "}
                            {formatMoney(r.beta_dollar_delta, "allocation")}
                          </span>
                        ))}
                      </span>
                    )}
                  </>
                }
              >
                The same, in S&amp;P 500 (SPY-equivalent) dollars: high-beta names count more.
              </InfoTip>
            }
            value={usedOfCap(
              betaDelta === null ? "—" : formatMoney(betaDelta, "allocation"),
              betaDelta !== null && betaCap != null ? formatMoney(betaCap, "allocation") : null,
            )}
            fraction={betaDelta !== null && betaCap ? Math.abs(betaDelta) / betaCap : 0}
            warnAt={0.8}
          />
          <ProgressRow
            label="|ν| vega dollar/vol pt"
            info={
              <InfoTip
                label="About vega"
                testid="greeks-info-vega"
                formula={<>|Σ ν| / 100 ≤ {capText(caps?.portfolio_vega_cap_pct)} × equity per vol pt</>}
              >
                Dollars the book gains or loses when implied volatility moves one point.
              </InfoTip>
            }
            value={usedOfCap(
              vegaUsd === null ? "—" : formatMoney(vegaUsd, "price"),
              g.vega_cap_usd != null ? formatMoney(g.vega_cap_usd, "price") : null,
            )}
            fraction={vegaUsd !== null && g.vega_cap_usd ? Math.abs(vegaUsd) / g.vega_cap_usd : 0}
            warnAt={0.8}
          />
          <AdvisoryRow
            label="Θ theta dollar/day"
            testid="greeks-theta"
            value={o.greeks.theta?.value ?? g.theta ?? null}
            risk={o.greeks.theta?.risk}
            info={
              <InfoTip
                label="About theta"
                testid="greeks-info-theta"
                formula={
                  <>
                    Σ Θ ($ per day) · no cap · decay paid vs equity: Med ≥ {bandText(o.greeks.theta?.med_pct)}, High ≥{" "}
                    {bandText(o.greeks.theta?.high_pct)}
                  </>
                }
              >
                Dollars the book gains or loses per day from time decay alone. The risk label is for info only.
              </InfoTip>
            }
          />
          <AdvisoryRow
            label="$Γ gamma dollar/1% move"
            testid="greeks-gamma"
            value={o.greeks.gamma?.value ?? null}
            risk={o.greeks.gamma?.risk}
            info={
              <InfoTip
                label="About gamma"
                testid="greeks-info-gamma"
                formula={
                  <>
                    Σ Γ × spot² / 100 per underlying · no cap · vs equity: Med ≥ {bandText(o.greeks.gamma?.med_pct)}, High ≥{" "}
                    {bandText(o.greeks.gamma?.high_pct)} · net Γ {g.gamma == null ? "—" : formatNumber(g.gamma, 2)} sh/$1
                  </>
                }
              >
                How many dollars the net dollar delta shifts when every stock moves 1%. The risk label is for info only.
              </InfoTip>
            }
          />
          <div className="border-t border-line pt-2 text-caption text-secondary" data-testid="max-loss-caps">
            <p className="flex items-center">
              <span>
                Max loss per underlying vs {formatPercent(o.greeks.max_alloc_pct)} of equity
                {cap !== null && <> ({formatMoney(cap, "max_loss")})</>}
              </span>
              <InfoTip
                label="About max loss per underlying"
                testid="greeks-info-max-loss"
                formula={
                  <>
                    Σ max loss per ticker ≤ {formatPercent(o.greeks.max_alloc_pct_base ?? o.greeks.max_alloc_pct)} ×
                    equity while deployed &lt; {formatPercent(o.greeks.alloc_tier_threshold_pct ?? 1)}, else{" "}
                    {formatPercent(o.greeks.max_alloc_pct_reduced ?? o.greeks.max_alloc_pct)}
                  </>
                }
              >
                The most one ticker&apos;s open structures can lose together at their worst outcome. The cap drops to the
                reduced tier once the book&apos;s deployed max loss (open positions plus orders in flight) reaches the
                threshold share of equity.
              </InfoTip>
            </p>
            {o.greeks.deployed_pct != null && o.greeks.alloc_tier_threshold_pct != null && (
              <p className="tabular-nums" data-testid="alloc-tier">
                Deployed {formatPercent(o.greeks.deployed_pct)} of equity ·{" "}
                {o.greeks.alloc_tier === "reduced" ? "Reduced Tier" : "Base Tier"} (drops at{" "}
                {formatPercent(o.greeks.alloc_tier_threshold_pct)})
              </p>
            )}
            {o.greeks.deployed_pct != null && o.greeks.max_open_risk_pct != null && (
              <p className="tabular-nums" data-testid="open-risk">
                Open risk {formatPercent(o.greeks.deployed_pct)} / {formatPercent(o.greeks.max_open_risk_pct)} of
                equity
              </p>
            )}
            {byUnderlying.length === 0 ? (
              <p className="text-muted">No open structures.</p>
            ) : (
              <ul className="mt-1 flex flex-wrap gap-x-4 gap-y-1 tabular-nums">
                {byUnderlying.map(([t, v]) => {
                  const loss = num(v) ?? 0;
                  return (
                    <li key={t}>
                      <span className="font-semibold text-primary">{t}</span> {formatMoney(loss, "max_loss")}
                      {cap ? <span className="text-muted"> ({formatPercent(loss / cap)} of cap)</span> : null}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </div>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Proposals, movers, activity
// ---------------------------------------------------------------------------

function ProposalsCard({ o }: { o: Overview }) {
  const rows = o.proposals ?? [];
  return (
    <Card
      title="Today's Proposals"
      action={{ label: "VIEW ALL", to: "/trades?since=today" }}
      subtitle={<>last 24 h · since {formatEt(o.proposals_since)}</>}
    >
      {rows.length === 0 ? (
        <EmptyState caption="No proposals in the last 24 hours." />
      ) : (
        <ul className="grid" data-testid="proposals">
          {rows.map((p) => {
            const st = proposalStage(p);
            const code = violationCode(p.violations?.[0]);
            return (
              <li key={p.proposal_hash} className="border-b border-line last:border-b-0">
                <Link
                  to={`/trades/${p.proposal_hash}`}
                  className="grid grid-cols-[auto_1fr_auto] items-center gap-x-3 gap-y-1 py-2.5 hover:bg-hover"
                >
                  <span className="text-caption text-muted tabular-nums">{p.created_at ? formatEt(p.created_at).slice(10) : "—"}</span>
                  <span className="min-w-0 truncate">
                    <span className="font-semibold text-title">{p.ticker ?? "?"}</span>{" "}
                    <span className="text-secondary">
                      {p.kind} · <StructureLabel kind={p.structure_kind} direction={p.direction} />
                      {p.contracts != null && <> · {p.contracts}×</>}
                    </span>
                  </span>
                  <StatusStepper compact stages={PROPOSAL_STAGES} reached={st.reached} failedAt={st.failedAt} />
                  <span />
                  <span className="flex flex-wrap gap-x-3 text-caption text-secondary tabular-nums">
                    <span>
                      net EV {p.net_ev == null ? "—" : formatMoney(p.net_ev, "pnl", { explicitSign: true })}
                    </span>
                    <span>PoP {(p.pop_managed ?? p.pop) == null ? "—" : formatPercent((p.pop_managed ?? p.pop) as number)}</span>
                    {code && <span className="font-semibold text-neg-text">{code}</span>}
                  </span>
                  <span className="text-right text-micro text-muted">{st.label}</span>
                </Link>
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}

/** D59 / E14.10 (D67): Today's Pick, two stacked sections (Discovery, then Trending), each a
 *  4-column pill grid of the tier's active names by rank (ticker + score, at most 12, then
 *  `+k more` → Ops › Universe). A pill opens that name's Universe panel (`?t=`). */
function PickCard() {
  const q = useOps("/api/ops/universe");
  const u = q.data as Universe | undefined;
  return (
    <Card
      title="Today's Pick"
      testid="picks"
      action={{ label: "VIEW ALL", to: "/ops/universe" }}
      headerExtra={<InfoTip label="About Today's Pick">{PICK_LEGEND_INFO}</InfoTip>}
      subtitle={<span data-testid="pick-asof">{u?.resolved_at ? <>as of {formatEt(u.resolved_at)} ET</> : "not resolved yet"}</span>}
    >
      {!u ? (
        <EmptyState caption={q.isError ? "Could not load the universe." : "Loading…"} />
      ) : (
        <div className="grid gap-3">
          {pickSections(u).map((sec) => {
            const more = moreLabel(sec.more);
            return (
              <div key={sec.tier} className="min-w-0" data-testid="pick-tier" data-tier={sec.tier}>
                <div className="mb-1.5 border-b border-line pb-1">
                  <span className="text-caption font-semibold text-secondary tabular-nums" data-testid="pick-header">
                    {pickHeader(sec)}
                  </span>
                </div>
                {sec.rows.length === 0 ? (
                  <p className="py-1.5 text-caption text-muted">None today</p>
                ) : (
                  <PillGrid
                    items={sec.rows}
                    keyOf={(m) => m.ticker}
                    testid="pick-grid"
                    renderPill={(m) => (
                      <TickerPill
                        ticker={m.ticker}
                        score={pickScore(m)}
                        carriedTitle={carriedTitle(m)}
                        alsoTitle={alsoInTitle(m)}
                        to={universeHref(m.ticker)}
                        title={memberDetail(m).join("\n")}
                        testid="pick-pill"
                      />
                    )}
                  />
                )}
                {more && (
                  <Link to="/ops/universe" className="arc-action mt-1 inline-block text-caption" data-testid="pick-more">
                    {more}
                  </Link>
                )}
              </div>
            );
          })}
        </div>
      )}
    </Card>
  );
}

/** D88: `Play Bearish` / `Play Bullish`: the trade's direction, styled like the `Stock` line. */
function PlayDirection({ m }: { m: { direction?: Parameters<typeof directionView>[0] } }) {
  const d = directionView(m.direction);
  return (
    <span className="text-secondary">
      Play <span className={`font-semibold ${d?.className ?? "text-muted"}`}>{d?.label ?? "—"}</span>
    </span>
  );
}

/** D88: the stock's own day change under the Bullish/Bearish tag, so the two read together. */
function StockChange({ v }: { v: number | null | undefined }) {
  if (v == null) return <span className="text-muted">Stock —</span>;
  const tone = v > 0 ? "text-pos-text" : v < 0 ? "text-neg-text" : "text-secondary";
  return (
    <span className="text-secondary" title="The stock's change today (spot vs prior close)">
      Stock <span className={`font-semibold ${tone}`}>{formatPercent(v, { explicitSign: true })}</span>
    </span>
  );
}

function MoversCard({ o, monitorS }: { o: Overview; monitorS?: number }) {
  // D87: ranked by today's change, best to worst; the name line is the trade direction
  // (Bullish / Bearish / Neutral); the pill is today's change (the overall
  // change since entry lives on the Positions card below).
  const movers = sortMovers(o.movers ?? []);
  return (
    <Card title="Movers" freshness={{ at: o.marks_at, cadenceS: monitorS, label: "monitor mark" }}>
      {movers.length === 0 ? (
        <EmptyState caption="No open structures." />
      ) : (
        <TileRow>
          {movers.map((m) => (
            <Tile
              key={m.structure_id}
              ticker={m.ticker}
              name={`Play ${directionView(m.direction)?.label ?? "—"}`}
              nameNode={<PlayDirection m={m} />}
              sub={<StockChange v={m.underlying_change} />}
              values={m.spark ?? []}
              change={m.change_today ?? 0}
              to={`/trades/${m.open_proposal_hash}`}
            />
          ))}
        </TileRow>
      )}
    </Card>
  );
}

const ACTIVITY_TONE: Record<ActivityItem["tone"], string> = {
  neutral: "bg-track",
  pos: "bg-pos",
  neg: "bg-neg",
  warn: "bg-warn",
};

/** Severity dot · message (2-line clamp, full text on tap) · age; grouped alerts expand inline. */
function ActivityRow({ a, now }: { a: ActivityItem; now: number }) {
  const [open, setOpen] = useState(false);
  const entries = a.entries ?? [];
  const grouped = (a.count ?? 1) > 1;
  const age = (
    <span className="shrink-0 text-micro text-muted tabular-nums" title={`${formatEt(a.at)} ET`}>
      {shortAge(a.at, now)}
    </span>
  );
  const dot = <span className={`mt-1.5 h-2 w-2 shrink-0 rounded-full ${ACTIVITY_TONE[a.tone]}`} aria-hidden="true" />;
  const text = (
    <span className={`min-w-0 flex-1 text-caption text-primary [overflow-wrap:anywhere] ${open ? "" : "line-clamp-2"}`}>{a.text}</span>
  );
  const row = "flex min-h-[44px] w-full items-start gap-3 py-2 text-left hover:bg-hover tablet:min-h-[36px]";
  return (
    <li className="border-b border-line last:border-b-0" data-group={a.group ?? undefined}>
      {a.ref ? (
        <Link to={`/trades/${a.ref}`} className={row}>
          {dot}
          {text}
          {age}
        </Link>
      ) : (
        <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className={row}>
          {dot}
          {text}
          {grouped && (
            <span aria-hidden="true" className="text-micro text-muted">
              {open ? "▲" : "▼"}
            </span>
          )}
          {age}
        </button>
      )}
      {open && grouped && (
        <ul className="mb-2 ml-5 grid gap-1 border-l border-line pl-3" data-testid="activity-group">
          {entries.map((e, i) => (
            <li key={`${e.at}-${i}`} className="flex gap-3 text-micro">
              <span className="min-w-0 flex-1 text-secondary [overflow-wrap:anywhere]">{e.text}</span>
              <span className="shrink-0 text-muted tabular-nums" title={`${formatEt(e.at)} ET`}>
                {shortAge(e.at, now)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}

function ActivityCard({ o }: { o: Overview }) {
  const now = useNow();
  const items = o.activity ?? [];
  const h = o.activity_hours;
  return (
    <Card
      title={`Recent Activity · ${h} h`}
      action={{ label: "VIEW ALL", to: "/ops#alerts" }}
      subtitle={<>since {formatEt(o.activity_since)} ET · repeated alerts grouped</>}
      testid="activity-card"
    >
      {items.length === 0 ? (
        <EmptyState caption={`Nothing in the last ${h} h`} />
      ) : (
        <CappedList className="grid" testid="activity" limit={LIST_CAP}>
          {items.map((a, i) => (
            <ActivityRow key={`${a.at}-${a.group ?? ""}-${i}`} a={a} now={now} />
          ))}
        </CappedList>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Page
// ---------------------------------------------------------------------------

export function OverviewPage() {
  const [params] = useSearchParams();
  const range = parseOverviewRange(params.get("range"));
  const q = useOverview(range);
  const cad = useCadences();
  const now = useNow();
  const o = q.data;

  if (!o) {
    return (
      <Card title="Overview">
        <EmptyState caption={q.isError ? `Could not load the overview: ${String(q.error)}` : "Loading…"} />
      </Card>
    );
  }
  const positions = o.positions ?? [];
  // Mobile/tablet (one column, D87 order): status → Equity → P&L Today → Movers → Positions →
  // Greeks vs Caps → Today's Proposals → Today's Pick → Recent Activity. Desktop: Movers sits
  // under P&L Today in the right column. The column wrappers are
  // `display: contents` below desktop so `order` interleaves them; desktop keeps two stacks.
  const col = "contents desktop:grid desktop:min-w-0 desktop:content-start desktop:gap-10";
  return (
    <div className="grid gap-6 desktop:gap-10" data-testid="overview" data-marks-stale={o.marks_stale}>
      <StatusStrip o={o} cad={cad} now={now} />
      <div className="grid gap-6 desktop:grid-cols-2 desktop:gap-10" data-testid="overview-grid">
        <div className={col}>
          <div className="order-1 min-w-0 desktop:order-none">
            <EquityCard o={o} range={range} cad={cad} />
          </div>
          <div className="order-4 min-w-0 desktop:order-none">
            <Card
              title="Positions"
              subtitle={sleeveUsageLine(o.sleeves) ?? undefined}
              action={{ label: "VIEW ALL", to: "/positions" }}
              freshness={{ at: o.marks_at, cadenceS: cad.monitor, label: "monitor mark" }}
            >
              {positions.length === 0 ? <EmptyState caption="No open structures." /> : <PositionsTable rows={positions} />}
            </Card>
          </div>
          <div className="order-6 min-w-0 desktop:order-none">
            <ProposalsCard o={o} />
          </div>
          <div className="order-7 min-w-0 desktop:order-none">
            <PickCard />
          </div>
        </div>
        <div className={col}>
          <div className="order-2 min-w-0 desktop:order-none">
            <PnlCard o={o} cad={cad} />
          </div>
          <div className="order-3 min-w-0 desktop:order-none">
            <MoversCard o={o} monitorS={cad.monitor} />
          </div>
          <div className="order-5 min-w-0 desktop:order-none">
            <GreeksCard o={o} monitorS={cad.monitor} caps={cad.caps} />
          </div>
          <div className="order-8 min-w-0 desktop:order-none">
            <ActivityCard o={o} />
          </div>
        </div>
      </div>
    </div>
  );
}
