# Control tower v2 — design spec (D35)

Reference: Copilot Money (macOS, dark theme) — owner screenshots 2026-09-28. This file is the
single source for tokens, components and layout rules. Every E8.7x card renders against it;
do not restate tokens in card bodies or code comments, import them from `web/src/theme/tokens.css`.

## 1. Principles

- **Flat, dense, quiet.** No drop shadows. Surfaces are separated by 1 px hairlines and a
  two-step luminance ladder (page → card). One accent colour. Colour carries meaning only for
  P&L direction, status and the accent.
- **Numbers first.** Every card leads with one hero number, a change pill, and a one-line
  comparison ("vs $x in <prior period>"). Charts have no axes unless a tick adds information
  (then at most two Y ticks and endpoint X ticks).
- **Everything drills down.** Every ticker, structure, proposal, run id and persona label is a
  link into the Trades or Ops pages. Row click opens detail; nothing is a dead end.
- **Read-only.** The tower has no state-changing control. Approve / halt / config stay in Slack.
- **Mobile is a first-class layout, not a fallback.** See §6.

## 2. Tokens

Two themes via `[data-theme="dark"|"light"]` on `<html>`; default follows
`prefers-color-scheme`, a header toggle overrides and persists in `localStorage`.

| Token | Dark (sampled from reference) | Light |
|---|---|---|
| `--bg-page` | `#00080F` | `#F5F7FA` |
| `--bg-sidebar` | `#030D19` | `#FFFFFF` |
| `--bg-card` | `#02101C` | `#FFFFFF` |
| `--bg-header` | `#041322` | `#FFFFFF` |
| `--bg-control` | `#041A2E` | `#EEF2F7` |
| `--bg-hover` | `#0C2135` | `#E9EEF5` |
| `--border` | `#112943` | `#E3E8EF` |
| `--border-input` | `#2A5D92` | `#B9C7DA` |
| `--track` | `#112943` | `#E3E8EF` |
| `--text-primary` | `#D0DBE5` (titles `#FFFFFF`) | `#0B1524` |
| `--text-secondary` | `#7089AA` | `#4A5A70` |
| `--text-muted` | `#567799` | `#7A8797` |
| `--accent` | `#6AA7F8` | `#2F7CF6` |
| `--accent-bar` | `#3787F7` | `#2F7CF6` |
| `--accent-slate` | `#365C8B` | `#A9BBD3` |
| `--range-active` | `#2A3A5C` | `#DCE6F5` |
| `--pos` / `--pos-text` / `--pos-bg` | `#0BBB00` / `#41AF24` / `#103621` | `#1A9E2C` / `#177F24` / `#E3F5E6` |
| `--neg` / `--neg-text` / `--neg-bg` | `#EE0000` / `#E52329` / `#3A1821` | `#D9232B` / `#B8161D` / `#FBE5E6` |
| `--warn` | `#FF7F02` | `#E56F00` |
| series extras | `#A34FF6` `#E0AC25` `#EA1BC6` `#49CCCB` `#B9C0CC` | same |

Shape and spacing (both themes):

```
--r-card: 12px; --r-control: 8px; --r-pill: 6px; --r-full: 999px; --r-label: 4px;
--s-1: 4px; --s-2: 8px; --s-3: 12px; --s-4: 16px; --s-6: 24px; --s-8: 32px; --s-10: 40px;
--sidebar-w: 260px; --header-h: 46px; --bar-h: 4px; --line-w: 2.5px;
--font: Inter, "Nunito Sans", -apple-system, system-ui, sans-serif;   /* tabular numerals on */
--fs-hero: 28px; --fs-stat: 22px; --fs-title: 16px; --fs-body: 14px; --fs-caption: 12px; --fs-micro: 11px;
```

Card: `bg-card`, 1 px `border`, `r-card`, padding 24 (16 on mobile), no shadow. Title 16 px
semibold top-left; action link top-right 12 px uppercase, 0.06 em tracking, `text-muted`, with
`↗` glyph (`TRADES ↗`, `VIEW ALL ↗`).

## 3. Number formatting (`web/src/lib/format.ts`, unit-tested)

- Money: thousands commas, `$` glyph rendered smaller and raised (`<sup>`-like span). Cents on
  prices, fills, P&L; whole dollars on equity, max loss, allocation. Negative money uses a
  leading `-` (`-$7,260.02`), never parentheses.
- Axis ticks: `$71K`, `-$9K`, `$1.2M`.
- Percent: 2 decimals below 100 %, 1 decimal at/above (`↗ 148.1%`).
- Change pill: `↗`/`↘` glyph + value, **no sign**; direction from the glyph, favourability from
  colour. Green = favourable, red = unfavourable. Rule table:
  - P&L, equity, PoP, net EV, win rate: up = green.
  - Cost, slippage, spend, drawdown, max loss, gate violations, latency, LLM cost: up = red.
  - Neutral quantities (contracts, count, delta exposure): no colour, `text-secondary`.
- Total return on a detail panel: explicit sign and parenthesised percent, neutral colour
  (`-$25,599.00 (-59.79%)`).
- Times: ET, `Mon 09-28 15:35`; ages `4m ago`, `2h ago`, `3d ago`. Every data card carries
  one freshness badge on its header line (§10): compact `● 3m ago`, with
  `as of <time> ET · <source> · stale after <3× cadence>` as its tooltip; when age > 3× the
  producing job's cadence the badge turns `--warn` and reads `stale · <age>`.
- Options: legs as `AMD 10/02 620C` (root, M/DD, strike, C/P); OCC symbol in `text-muted`
  10 px bold beneath or on hover.

## 4. Components (`web/src/components/`, one file each, both themes, all with a story in
`/kitchen-sink`)

| Component | Notes |
|---|---|
| `Shell` | sidebar (desktop) / bottom tab bar (mobile), header with page title, theme toggle, `AsOfBadge`, global search (ticker / hash / run id → jumps to detail) |
| `StatCard` | hero number, optional `ChangePill`, comparison line, optional child chart; `freshness` / `subtitle` / `headerExtra` as `Card` (§10) |
| `ChangePill` | see §3 |
| `RangeControl` | segmented `1D 1W 1M 3M YTD 1Y ALL`; a `SegmentedControl` preset; URL-synced (`?range=`) |
| `SegmentedControl` | one active `range-active` pill (white bold text); `sm` fits a card header; horizontal scroll on overflow (`data-scroll-x`); URL-synced key configurable (`param`) or controlled; 0.96 press scale; 44 px tall on touch (§10) |
| `Freshness` | the header freshness badge (§10): `● 3m ago` / `● stale · 1d ago` (`--warn`) / `● no data`; full line in a tap-to-reveal tooltip |
| `InfoTip` | ⓘ (1.5 px stroke, `currentColor`); popover on hover, focus and tap; Esc / outside tap closes; ≤ 2 short sentences + optional mono formula line; 44 px hit area on touch, 40 px desktop (§10) |
| `CappedList` | renders the first `limit` (default 8) items and `Show n more` / `Show less` (§10) |
| `TrendChart` | axis-less line, `line-w`, series colour by sign of the change, gradient fill to transparent (~30 % → 0), hollow-ring endpoint, hover tooltip (time + value), optional dotted reference line (prev close / start of range) |
| `DivergingBars` | monthly/daily bars, green above 0 red below, dotted gridlines, 2 Y ticks, "Now" marker (white 4 px-radius label + thin vertical line), future slots rendered empty so the axis is always full; optional dashed overlay lines (cumulative series) on their own hidden axis |
| `StackedBars` | category-stacked, 1 px gaps, negative segments allowed, no legend (tooltip) |
| `EquityDrawdownChart` | equity line (TrendChart styling) with the drawdown (distance below the running peak) shaded red in a lower strip (Performance) |
| `ModelScatter` | one dot per trade, x = modelled, y = realised, dotted y = x diagonal; dots on/above it `pos`, below `neg`; click → trade detail (Performance) |
| `ProportionBar` | dual/multi-segment 4 px bar + legend row (dot · label · value) |
| `ProgressRow` | dot · label · value · 4 px bar · right value (used for Greeks vs caps, allocation, budgets) |
| `Sparkline` | ~80×28, gradient fill, dotted reference line |
| `DataTable` | TanStack Table; sortable, column visibility, sticky header, row click → detail; density 40 px rows; on mobile renders `CardRow`s (see §6) |
| `KeyValueList` | 34 px rows, label `text-secondary` left, bold value right |
| `Timeline` | vertical stepper for the decision trail: persona label pill, stage, reason code, time, expandable body |
| `StatusStepper` | horizontal: proposed → gate → approval → execution → filled → open → exit → closed; done = accent, failed = neg, pending = track |
| `Section` | collapsible header `▶/▼ Title`, right-side sort/filter control; remembers open/closed per page + section in `localStorage` (`arc.section:<page>:<section>`), `defaultOpen` applies on first visit only (§10) |
| `FilterBar` | chips + dropdowns + date-range preset, URL-synced, "Clear" link, collapses into a "Filters (n)" sheet on mobile |
| `EmptyState` | glowing accent circle + caption |
| `Tile` | ~100×138 mover tile: ticker, name ellipsised, `Sparkline`, `ChangePill`; horizontal scroll container |
| `DetailPanel` | right-side panel on ≥1280 px, full page route below that |

Charts: Recharts, wrapped so no page imports Recharts directly. Tooltips share one style
(card surface, hairline border, caption text).

## 5. Layout (desktop)

- Sidebar `sidebar-w`, nav rows 30 px, active item = full-width accent pill (8 px radius).
  Nav: Overview · Trades · Positions · Performance · Ops. Below: `ACCOUNT` micro-header with
  paper account name, equity, and buying power as sidebar rows (dot · name · value).
  Footer: `Docs`, `Settings` (theme, density, refresh interval — all client-side).
- Content padding 40–60; two equal columns on Overview; one full-width + two halves on
  Performance; three columns (list · detail) on Trades ≥1280 px.
- Row gap 40, card gutter 40.

## 6. Mobile (≤768 px) and tablet (769–1279 px)

- Sidebar becomes a 6-item bottom tab bar (56 px, safe-area aware; Experiments added by E10.5); header keeps title +
  as-of badge + theme toggle. Search moves to a header icon.
- All grids collapse to one column; card padding 16; hero numbers `fs-stat`.
- `DataTable` renders each row as a `CardRow`: primary line (ticker · structure · change
  pill), secondary line (the three most important columns), tap → detail route.
  Column picker hidden; sort in the `FilterBar` sheet.
- `DetailPanel` is a full-page route with a back button.
- Charts stay full-width; `RangeControl` scrolls horizontally if needed; touch targets ≥ 44 px.
- Tablet: two columns, sidebar collapsed to icons (56 px) with tooltips.
- Verified with Playwright at 390×844, 768×1024 and 1440×900 in both themes (screenshots
  attached to the PR).

### 6.1 Account under view (E15.7, D69/D92)

- The Tower reads one account at a time: **Production** (the production account; the default, never
  called "Control" in UI text) or one running experiment arm, shown as `XP-12 · T1`.
- The choice lives only in the URL (`?arm=XP-12:t1`, shareable). Every API call carries it;
  in-app links that drop it get it back (`ArmProvider`, `web/src/lib/armContext.tsx`). A load
  without `?arm` is Production; nothing is stored in `localStorage`. Back/forward follows the
  URL.
- Switcher (D103): one master control, Overview's status-strip account slot. The choice
  applies to every page; other pages have no per-page account control (the header pill was
  removed), and show the banner below while an arm is under view. Menu = Arc Investor, then an
  `Experiment Arms` group of running arms (dot in the arm's Experiments-page colour,
  `Virtual account · updated 2m ago`), one checked item, 44 px rows on phones, Esc / outside
  tap closes, arrow keys move.
- Banner under the header on every page while an arm is selected: `Viewing XP-12 · T1`
  (owner 2026-10-14: no subtitle) + **Back to Arc Investor**. No per-panel
  "from Control" tags (owner). An arm the API refuses (stopped, unknown) gets a `--neg` banner
  `XP-n · Tn is not a running experiment arm` with the same way back.
- Helpers: `web/src/lib/arm.ts` (pure, vitest); component `web/src/components/ArmSwitcher.tsx`.

### 6.2 Environment under view (E29.5a, D142)

- Paper (default) or live, in the URL only (`?env=live`), with the same rules as `?arm=`
  (in-app links keep it, nothing is stored, back/forward follows the URL). Switching the
  environment drops the arm: arms belong to one store.
- Switch: in the sticky header of every page, `Paper | LIVE`; one 44 px button showing the
  current environment on phones. LIVE is `--neg`, so it doubles as the badge that stays on
  screen while scrolling. LIVE is disabled (reason in its tooltip) without a live store.
  This is not an account control (D103): the Overview slot still picks the account.
- Banner on every page in live, `--neg`: `LIVE · Robinhood live account ••••1234` + **Back to
  Paper**; without a live store it says why nothing shows.
- Paper data is never kept on screen as a placeholder while live loads, or the reverse.
- Start-of-day note: `prev close: Arc start-of-day reading` when the baseline is `venue_sod`.
- Helpers `web/src/lib/env.ts`; components `web/src/components/EnvSwitch.tsx`.

## 7. Data freshness and polling

- TanStack Query, `refetchInterval` 60 s (configurable in Settings: 30/60/120 s), paused when
  the tab is hidden, resumed on focus. No websockets; the backend is a read-only SQLite read.
- Every response carries `as_of` and each section carries the timestamp of the row it came
  from; the UI never displays a number without an age.
- Stale thresholds come from `config/routines.yaml` cadences (via `/api/meta`), not constants.

## 8. Semantics specific to Arc

- Equity trend colour = sign of change over the selected range.
- "Day P&L" = intraday equity − `last_equity` (broker's prior close) from the latest monitor
  heartbeat; falls back to the reconciled `pnl_snapshots` day P&L with a "reconciled" tag.
- Position P&L is per structure (sum of its legs' broker unrealised P&L), never per leg on
  the Overview. Legs appear in the drill-down.
- Gate FAIL, halt ACTIVE, reconcile MISMATCH, stale marks, and open ops alerts are the only
  things that may use `--neg`/`--warn` outside P&L.

## 9. Ops & pipeline (`/ops`, E8.7d)

- Loaders in `arc/tower/data_ops.py`, routes `GET /api/ops/{session,health,alerts,halts,
  runs,runs/{run_id},budget,context,context/{entry_id},sources,llm,config}`.
- Session timeline slots are `config/routines.yaml` slots (`arc.routines.schedule
  .slots_between`) in the requested window, joined to root `routine_runs` on
  `(job, scheduled_for)`. D93: `GET /api/ops/session?window=rolling` is the last 8 h and the
  next 4 h around the current ET hour (`[hour − 8 h, hour + 5 h)`, may span midnight, `day`
  ignored); `window=day&day=…` (the API default) is the full ET day `[00:00, 24:00)`, so the
  23:00 jobs show (the old 02:00–22:00 span cut them off). Colours: done `--accent`, running
  pulsing `--accent`, failed `--neg`, skipped / no_change muted, missed `--warn`, upcoming
  (`future`) `--track`. The D31 trading loop (`loop.job`) is its own row.
- Run detail renders the stored D27 manifest (`run_manifests.payload`) and the trace from
  `arc.context.trace.trace_runs`, the same serializer `arc context trace` prints. A read or
  write of a kind outside the job's declared contract is highlighted `--neg`.
- Order budget: the Ops widget was removed (D48, E8.8d); `GET /api/ops/budget` stays as a
  read-only API (the Overview's `Orders today n/200` comes from the snapshot).
- Effective config goes through `arc.control.service.ControlService` reads (`show`,
  `history`, `version`); a store without the D26 tables shows yaml values with a note.
- Health thresholds: tick stale after `monitoring.tick_stale_after`; the health check
  (LaunchAgent every 30 min) stale after 3×; the log judged against `monitoring.log.max_bytes`.

## 10. E8.8 visual pass (D48)

Mobile first: the owner reads the tower on an iPhone in Safari at 75 % page zoom, about
**520 CSS px** wide. Design at 520, then check 390 and 1440; if the two would need different
layouts, mobile wins. Same level of detail everywhere: numbers move (tooltip, tab, disclosure),
they are never dropped.

- **Title Case widget titles** (`P&L Today`, `Greeks vs Caps`, `Win / Loss`, `Today's
  Proposals`). Small words stay lower case inside a title (a, an, and, as, at, by, for, from,
  in, of, on, or, per, the, to, vs, via); acronyms and mixed-case tokens stay as written (P&L,
  LLM, EV, PoP, t0). `titleCase()` / `isTitleCase()` in `lib/format.ts`;
  `lib/sources.e88.test.ts` scans every `Card` / `StatCard` / `Section` / `SectionBlock` title
  literal and fails on sentence case. Slack cards stay sentence case (D22).
- **One freshness slot per widget**, on the header line right after the title (before the
  action link): `Card` / `StatCard` `freshness={{ at, cadenceS, label }}`. Compact text is
  `● 3m ago`, `● stale · 1d ago` (`--warn`, past 3× the cadence) or `● no data`; the full line
  `as of Fri 10-02 15:59 ET · monitor mark · stale after 15m` is the tooltip (tap-to-reveal on
  touch). A widget mixing two sources badges the **older** (`olderSource()`); per-value dots
  stay inline. The footer `asOf` slot is gone (a test greps `web/src` for `asOf=`);
  non-time footnotes (`last 24 h`, `local count`) go in the one-line `subtitle` under the title.
- **InfoTip rule:** on-card sub-text is at most one line (~60 chars at 520 px). Anything
  longer goes in an `InfoTip`: ≤ 2 short sentences plus an optional mono formula line.
- **Long lists are capped**: `CappedList` renders 8 rows and `Show n more`; never an
  unbounded wall on a phone.
- **Section persistence:** open/closed is remembered per page + section; `defaultOpen`
  applies only on the first visit.
- **Polish** (`make-interfaces-feel-better`): `tabular-nums` on every number (body and form
  controls), `text-wrap: balance` on headings / `pretty` on paragraphs, antialiased root,
  never `transition: all`, 0.96 press scale (`.arc-press`), hit areas ≥ 44 px on touch / 40 px
  desktop (`.arc-hit` pseudo-element), concentric radii (a tile inside a card uses
  `--r-control`).
- **phone-75 target:** the Playwright project `phone-75` (520×1125, `isMobile`, `hasTouch`,
  iPhone Safari UA, Chromium) runs every spec's `@phone-75`-tagged viewport block in both
  themes. `web/e2e/mobile.ts` holds the shared asserts later cards call per page:
  `expectNoOverflow` (page and every `.arc-card`, except `data-scroll-x` containers),
  `expectTouchTargets` (≥ 44 px) and `expectMinFontSize` (≥ `--fs-micro`, 11 px).
- **Page range selector** (E8.8c, Performance): a page-level `SegmentedControl`
  `1D 1W 1M 3M YTD ALL` (default 3M, `?range=`) replaces per-page period / compare
  dropdowns. On mobile it is sticky under the header (`top: --header-h`, page background, a
  hairline under it). No period-over-period deltas on the cards.
- **Sub-text marker:** every one-line explanation (`Card subtitle`, `KeyValueList` `sub`)
  carries `data-subtext` and truncates; e2e asserts each is one line at 520 px. A metric's
  long explanation goes in an `InfoTip` beside its label (`KeyValueList` `info`).
- **Compact key-values:** `KeyValueList columns={2}` splits rows into two lists side by side
  from 400 px up (one column below), e.g. Win / Loss.

### 10.1 Overview (E8.8b)

- **Status row** (order and wording D92; was D50 `Trading · env · Health · Orders · Tick ·
  Alerts`): fixed slots `● Paper Trade · Arc Investor` · `● Trading Enabled (7)` · `Orders 8/200`
  (+ tier when not normal; never "Orders today") · `Tick 4m` · `Health OK 1m` · `Alerts n`
  (button; expands the open alerts inline, capped). The account slot names the account under view:
  **Production** for the production account (D108; was "Arc Investor" under D92; "Control" is only a v3 XP's control arm), except the account switcher (trigger, production menu row, Back button), which says **Arc Investor** (owner, 2026-10-14), an arm's treatment name (`XP-12 · T1`) in
  E15.7's arm view, which also has no "from Control" tag. On Overview this slot **is** the arm
  switcher (a button with a chevron opening the account menu) and the Tower's only account
  control (D103): the pick applies to every page, which carry no per-page switcher. The account profile (`cash_debit`) is
  in its tooltip only; neutral dot, never a pill. `(n)` = trading sessions since the account
  started (`status.sessions`; tooltip `n trading sessions since <day>`). Tick shows minutes only
  (D92 rev; seconds dropped). Values are Title Case (`Enabled`, `OK`, `Failed`, `No data`). Each slot is `label
  value` with a status dot, no nested pills. A stale or non-ok heartbeat turns the value `--warn`
  (stale = 3× the cadence from `/api/meta` `cadences.tick|health`). A halt replaces the Trading
  slot with the red `HALTED` pill + reason + actor · age. ≤ 768 px: a 4-column grid, row 1
  `Account | Trading` (2 + 2), row 2 `Orders | Tick | Health | Alerts`; wider: one row in the same
  order, with a divider before Trading and before Orders. Phone cells are tight (card `px-3`,
  cell `px-1`, columns `1.15 / 0.8 / 1.35 / 0.9fr`; < 480 px `1.1 / 0.9fr`) so no slot text
  truncates at 390–520 px (D99). Model: `statusRow()` in `lib/overview.ts`.
- **Equity** (D50): the `1D 1W 1M 3M YTD ALL` control sits **below the hero block** (value,
  pill, $ change, `vs … at prev close`), then the chart. No date range beside the control
  (D104; it printed the range's `formatRange` dates until then), and the Performance RangeBar
  likewise shows only the range control and the sleeve filter. The series caption is an
  InfoTip in the header.
- **Structure labels** (D50, every Tower surface: Trades, Positions, trade detail, Overview,
  Performance breakdowns): Title Case (`Debit Vertical`, `Credit Vertical`, `Long Call`,
  `Long Put`, `Iron Condor`, `Covered Call`, `Cash-Secured Put`; unknown kinds Title Case each
  word), followed by the trade direction `· Bullish` / `· Bearish` / `· Neutral` coloured
  `--pos-text` / `--neg-text` / `--text-secondary` (`StructureLabel` component). The direction
  is the API's `direction` field, derived deterministically from leg sides and strikes
  (`arc.structures.legs_direction`): long call bullish, long put bearish, a vertical is bullish
  when its long leg is the lower strike, everything else neutral, no legs → nothing shown. A
  close row inherits the direction of the structure it exits. Slack keeps sentence case (D22).
- **P&L Today:** hero + pill; Realized / Unrealized as a 2-column stat pair (inline freshness
  dot each) above the proportion bar (no legend); MTD / YTD as two KeyValue rows.
- **Recent Activity · 24 h:** rolling window (`activity_hours`, default
  `tower.overview.activity_hours`, 1–168), repeats of one alert kind grouped into one row
  (`missed_window ×12`, tap to expand), severity dot · message (2-line clamp, full on tap) ·
  age, capped at 8, `VIEW ALL ↗` → `/ops#alerts`, empty state `Nothing in the last 24 h`.
- **Rows:** capped Greeks read `used / cap` (`|$Δ| net dollar delta`, `|β$Δ| beta-weighted net
  dollar delta`, `|ν| vega dollar/vol pt`); Θ (`dollar/day`) and $Γ (`dollar/1% move`) each
  get their own line with an info-only `Risk Low/Med/High` pill (D87). Position card rows show
  three lines (D88): legs as chips; qty · entry → mark · DTE; exit state when set. Total $
  and total % since entry sit right-aligned in two fixed-width columns (`CardRow aside`); the
  desktop table has `Total $` and `Total %` columns. Movers tiles scroll-snap, ranked by
  today's change best → worst: name line = `Play <direction>` (Bullish / Bearish / Neutral), then
  `Stock ±x%` (the stock's own day change), pill = the position's change today.
- **Equity (D87):** dashed SPY / QQQ lines rebased to the range-start equity, legend with each
  benchmark's % and the gap in points; a Cash vs Invested split (stat pair + bar) below.
  On a margin profile (D129) that split is a Buying Power panel: Available to trade (options
  buying power) · Collateral held (cash − options buying power) · Invested (equity − cash, may be
  negative) · Cash, a bar of the first three, and a caption for the 4× stock-only buying power.
- **Order** at ≤ 1279 px (one column, D87): status → Equity → P&L Today → Movers → Positions →
  Greeks vs Caps → Today's Proposals → Today's Pick → Recent Activity. Desktop keeps two
  columns (Movers under P&L Today on the right).

### 10.2 Ops (E8.8d)

- **Widget order** (`OPS_WIDGETS` in `lib/ops.ts`, same on phone and desktop): Session
  Timeline · Sources · LLM Usage · Context Store · Auto-Approve · Config · Health · Alerts ·
  Halts · Runs (D89: Health moved from under Sources to under Config) (the last three collapsible, closed on a first visit). Config (D50) is two
  buttons, **Effective Config** (`/ops/config`) and **Change Log** (`/ops/config/changes`),
  plus the `v7 · 196 keys · 7 changes` caption. No Order Budget widget.
- **Timeline bands come from `config/routines.yaml`**, never code: each job may carry `label`,
  `group` (`sources | universe | scout | scalp | trading_loop | position_management | post_market | other`;
  D89: `universe` = the active-list resolve and the momentum / trending tiers),
  `persona` (chip; sources declare none) and `about` (one line ≤ 160 chars, the ⓘ text).
  A typo fails config load. Sources band by their D47 category (`sources.<category>`, labels
  from the category registry, so a rename needs no UI change); anything else falls under
  Other. The group row rolls up settled slots (`14/16 ok · 1 missed`).
- **Session Timeline (D93)** is one fixed-scale, interactive cron timeline at **every** width
  (it replaced the desktop Gantt and the ≤ 768 px section list; `pages/SessionTimeline.tsx`):
  - Window control `Rolling | Day` (`?tl=day`; Rolling is the default and drops `?day=`).
    Rolling opens scrolled to now (now ≈ ⅔ across the visible track); Day shows
    `Today · Yesterday · date` and covers 00:00–24:00 ET.
  - Fixed scale: 96 px per hour (120 on a phone), hour labels in ET, faint ticks every 10 min
    (the routines tick). A vertical `--accent` now-line re-renders every 60 s without a reload
    (`useNow(60_000)`; the payload still polls on its own cadence).
  - Job names (Title Case label, persona chip, ⓘ with persona · cadence · window · LLM · writes ·
    `9/12 done · next 10:30`) sit in a pinned left column **outside** the horizontal scroller (no
    `position: sticky`); both columns render one item list with fixed row heights so a name and
    its marks share a line. On a phone the chip moves into the ⓘ.
  - Each `TIMELINE_GROUPS` group is a collapsible label row on the same scale (name + rollup,
    warn-coloured when a slot failed or was missed); Sources keeps its D47 category sub-labels.
  - Each scheduled run is a mark coloured by state; clicking or tapping a mark with a run opens
    `/ops/runs/<run_id>` (upcoming and missed slots have no run and are disabled).
- **Sources** group by D47 category: share, `max_age`, newest doc, worst-wins status
  (`ok < idle < pending < backoff < late < failed`). Category and in-category shares are read
  from `SourceRegistry`, never recomputed. Rows add `skipped (stale)` (E4.7) and, for YouTube
  channels, the E4.6 brief state (brief ok / pending: reason / no video in window). On a phone a
  category shows its header only unless its status is pending or worse.
- **Health** (D89) is a grid of equal-size tiles (5 across ≥ 768 px, 3 on a phone), each the
  check name + a Title Case value line (`OK · 1m`, `0.2 / 50 MB`); the long text is in each
  tile's ⓘ, and a degraded or failed check adds its message under the grid.
- **Context Store** (D89) groups kinds by the Timeline group of their writer jobs, one
  collapsible block per group (active count, kinds live, newest entry); each kind shows its ttl,
  active count, next expiry, **From** / **Read by** (routines.yaml `writes:` / `reads:`) and its
  latest entry.
- **Auto-Approve** is a key/value list (paper, live, scorecard gate, last flip), with no
  sub-text (D50: the gate's full reason is on `/ops/config`, `auto_approve.*`); **Alerts /
  Halts** collapse repeats like the Overview (`missed_window ×12`).
- **Config page** (`/ops/config`, `pages/OpsConfig.tsx`, E8.8e / D50) is **one page-level
  scroll**: no inner scroll container anywhere (no `max-h-*` + `overflow-auto`).
  - One page filter (key, group, description, value) at the top, sticky under the app header
    below 1280 px, plus an **Overrides only** toggle; both filter every section.
  - Sections are the registry groups (`Group` order in `arc/control/registry.py`, labels
    from `GROUP_LABELS` in `data_ops.py`); a left rail at ≥ 1280 px, a sideways-scrolling
    chip bar (`data-scroll-x`) below, both jump to the section headers.
  - Key rows: the key wraps after each `.` and is never truncated; scalar values sit beside
    it; **list values (universe, approver ids) sit on their own full-width line below the
    key**, every member as a chip with a count (`100 tickers`), no "show more" cap. Under it:
    description, default, allowed (registry bounds; choices as chips with the current one
    highlighted, like `!arc config`), risk direction in words, last change (age + actor).
    A row with history expands to its own change list.
  - **Change Log** (`/ops/config/changes`, deep-linkable tab): newest first, paged 20 at a
    time. Lists read `universe · 20 → 100 tickers` with a wrapping `+SMH … −DIA` chip diff
    and a **Show full lists** disclosure (both lists wrap); scalars read `old → new`. Actors
    show their `tower.actor_names` display name (`config/routines.yaml`; display only, an
    unknown id shows as is); source reads Slack / CLI.
  - Footer: read-only, edits happen in Slack (`!arc config set …`).
  - E12.6: the `universe` row is labelled **Core Universe (≤ 30)** with a `Universe ↗` link;
    an effective override of > 30 names shows an inline `--warn` line that it is ignored
    (pre-D51 flat list) and links to the core list in use.
- **Universe** (`/ops/universe`, `pages/OpsUniverse.tsx`, E12.6 / D51; `Universe ↗` on the
  Ops Config card): what can Arc trade today, and why each name is there.
  - Data: `GET /api/ops/universe` reads the **stored** `active_universe` resolve and the latest
    `universe_tier` entry per feed tier (`arc/tower/data_universe.py`); it never re-resolves.
    No resolve today → the latest one with its age. Before the Scalp's first resolve of the
    day is due (window start + one `every`, from the effective `scalp` job; overnight,
    weekends, holidays) and while that is the previous session's resolve, the pill reads
    `Awaiting Today's Resolve` in the neutral tone with a muted `Next resolve at 06:30 ET
    (Scalp)` note (`state = pending`, `next_resolve_at`; E14.11 / D110). A missed, older or
    expired resolve keeps the warn `Not Resolved Today` pill and note; none at
    all → the core list (`Never Resolved`). Never a blank page.
  - Pinned summary card: `Active 50/50 · Core 25 · Momentum 17 · Trending 0 · Discovery 8`,
    the resolve state, its age and config version.
  - One section per tier, Core → Momentum → Discovery → Trending (E14.10, D67; was E14.8
    tables): header = `20 names` (core) / `top 20 of 24 listed` (momentum: tier size vs feed
    rows) / `25 names (3 carried)` (discovery, trending), then `source · refreshed <age> ·
    active n / size`, data date, `Partial` / `Expired` pills; then a **4-column pill grid**
    (`TickerPill` + `PillGrid`, `grid-cols-4` at every width, equal cells, fixed height) of the
    tier's active names by rank. Pill = ticker (semibold, truncated), a muted micro score on
    Discovery / Trending, a hollow ring for `carried` and a dot for `also in` (titles explain).
  - Click / tap a pill → its detail panel, full width under the pill's grid row (accordion,
    one open, Esc or a second click closes, `aria-expanded`): Rank, Picked (20d), Trades (20d),
    SPMO Weight (momentum), Score + Today / Prev, Stance + Sources (discovery), Inputs
    (trending), then In tier (sessions of 20), carried from, velocity, reason, `also in`.
    The open pill is in the URL: `/ops/universe?t=<TICKER>` deep-links to it.
  - **No Stocktwits sentiment (ST)** on this page or Today's Pick (D67).
  - Today's Pick (Overview): Discovery then Trending stacked, header `Discovery (n)` (n =
    active), the same 4-column pill grid (ticker + score), at most 12 per tier then `+k more`
    → Ops › Universe, `None today` when empty; a pill opens `/ops/universe?t=<TICKER>`.
  - **Market Reference** stays one visible line (`SPY QQQ (regime only, not traded)`); tail
    cuts, dropped (ticker · tier · reason in words), the Scout discovery fill and the Research
    diversification mode sit in one `Dropped & Reference (n)` disclosure, closed by default.
- **Run detail** (`/ops/runs/:runId`, `pages/RunDetail.tsx`, E8.8e) is concise:
  - Summary card: job label + persona chip (routines.yaml), status, duration, trigger,
    scheduled-for, config version, git sha (12, copy-on-tap), LLM cost + tokens, attempt,
    chain link.
  - Chain runs list their steps (step · label · status · duration · `r/w` counts · LLM
    calls); tapping one shows the same layout below (`?step=<run id>`, deep-linkable).
  - Body: Declared vs Actual (violations in `--neg`) · Context Read / Written as **count
    chips per kind** (`raw_doc_ref 312`), undeclared kinds first and always red; a chip
    expands to a capped list (8) and the raw ids stay hidden until **Show ids** · LLM Calls
    (capped) · Outputs (capped per kind) · Links.
  - **Full Manifest** and **Log** are collapsed disclosures; the manifest groups are
    KeyValue blocks with hashes shortened and copy-on-tap; the log shows the last 50 lines at
    the chosen level. Every field of the former page is still reachable (D48).

### 10.5 Trade detail (E8.8f)

- **Pinned summary** (D50, E8.8g): ticker · structure · direction · kind · qty · status pill; leg chips; StatusStepper (compact on mobile: dots +
  the current stage label); a stat strip of Net EV (managed) · PoP (managed) · Max gain / loss
  · Cost (bps) · DTE · P&L now (Realized P&L once closed), 3×2 ≤ 768 px, one row wider. Values
  are the same API fields the Numbers tab shows (`statStrip()` in `lib/tradeDetail.ts`,
  parity-tested). The whole top section, tabs included, is fixed in place at every width and
  never collapses: it is rendered outside the scroller (DetailPanel `pinned`: a flex column,
  summary `shrink-0`, tab panel `min-h-0 flex-1 overflow-auto` carrying `data-detail-scroll`),
  not `position: sticky`, so iPhone Safari keeps it put. A tab switch resets the panel to its
  top. At 520×1125 the content area keeps ≥ 45 % of the viewport.
- **Tabs** (SegmentedControl, `?tab=` URL-synced, horizontally scrollable): **Why** (thesis
  with its persona, Risk view, decision trail) · **Numbers** (payoff, then Quant as Value ·
  Odds · Costs & Liquidity · Vol & Sizing; the leg table is one card per leg on mobile) ·
  **Lifecycle** (Gate → Approval → Execution → Position & Exits → Outcome & Review as one
  vertical timeline; each reached stage shows a one-line result and expands; not-reached stages
  are muted; the first failure, else the latest reached stage, opens expanded) · **Context**
  (market context, Regime Read, Scalp Candidate, and the context entries the trade's own steps
  read, counted per kind, expandable) · **Audit** (identity with the shortened proposal hash +
  copy, run manifest incl. declared reads / inputs read, and the `source: <tables>` lines that
  used to sit under every section header). Default tab: Why while live, Lifecycle once
  finished (closed, gate fail, rejected, expired, cancelled). Links to another trade drop
  `tab` so it opens on its own default.
- **Risk view:** presentation-only parse of Risk's narrative (`parseRiskNarrative()`): the
  sizing facts it states unambiguously (formula, structure cap, suggested size) as a KeyValue
  box, the enumerated `Label: (1)…(n)` / `(a)…(c)` list as an ordered list, the trailing
  advisory sentences as a callout; everything else stays verbatim. When no list and no sizing
  fact is found it renders the original paragraph. No prompt or stored-text change.
- **Decision trail:** this trade's own steps only; chain context (other tickers, the session
  read) behind `Show chain context (n)`. Timelines cap at 8 with `Show n more`.
- **Desktop** keeps the right-side DetailPanel, widened to 600 px (`wide`) so the stat strip
  is one row.

### 10.6 D56 pass (E13.14)

- **Persona chips** read `/api/meta` `personas` (label + emoji from `config/routines.yaml` and
  `arc/slack/personas.py`); `web/src/lib/personas.ts` is the only lookup and keeps no names.
  A dotted step reads `🛡️ Risk (exit)`; monitor (no emoji) shows its job label. The server
  maps stored pre-rename values (`director`, `investor`, `sweep`) through `arc.journal.legacy`,
  so the SPA never sees them (a test fails on `Director|Investor|Auditor|Sweep` in `web/src`).
- **Sources** keep one block per category from `/api/ops/sources`: the six D56 categories, then
  a **Reference data** group (no share). options_fast rows are Scalp feed.
- **Positions exit path**: an `Exit path` strip (one line, wraps) above the table; three columns
  `Exit watch` (chip: `Review · Weakened` warn, `Hold · Intact` neutral, broken neg) · `Exit
  case` (`Close · EV −$6.50`, a red mandatory chip when a stop/DTE/expiry signal is pending)
  · `Risk` (`Close` neg / `Hold` pos / `Unavailable` warn). Evidence lines, triggers and the
  Risk reason sit in a collapsed `Exit path details (n)` list under the table (cards on a
  phone carry the same words). Hidden under `exit_path: deterministic`.
- **Idea Funnel card** (Performance, full width, follows the page range): one ProgressRow per
  stage with the feed split and the stage-over-stage % on the right; top sources (capped);
  the discovery-fill line.
- **Universe**: a `Tail Cuts` list (chips with `#rank in Tier`) inside the `Dropped &
  Reference` disclosure (E14.10), with `Discovery fill n / 20 today (Scout)` under d56.
