# E29.2 · Robinhood MCP read-only spike + soak (D142)

Status: **interim, 2026-12-24 02:30 ET.** Q1, Q4, Q5 and Q6 are answered from live
calls. Q2 (≥ 5 trading days of unattended refresh) and Q3 (≥ 3 RTH sessions of
quotes vs Alpaca) need wall-clock time. The soak LaunchAgent
`com.projectarc.robinhood-soak` started at 02:25 ET and ticks every 30 min until
2027-01-08. Their sections hold off-hours evidence now and get final numbers after
the 2026-12-31 close. The trading days are Dec 24 (half day), 28, 29, 30 and 31.

Every call went through Arc's allow-listed `McpClient` (reads + `review_option_order`
only; `place_option_order` is not in the client). The account is pinned from
`~/.arc/live.env` and shows as `••••4136`. No token or full account number appears here
or in any script output. No order was placed.

Account at the time of the spike (`get_accounts` pinned row + `get_portfolio`):
`limited_margin`, `option_level_3`, individual, `agentic_allowed: true`,
`buying_power == unleveraged_buying_power == 5000.00`, `pending_deposits: 5000`.
`limited_margin` gives no leverage, so buying power is cash.

| # | Question | Verdict |
|---|---|---|
| 1 | Real `tools/list`, schema lock | **GO**: re-pinned, models fixed |
| 2 | Auth survives ≥ 5 trading days unattended | **interim GO**: soak running |
| 3 | Quotes vs Alpaca (RTH) | **pending**: shape OK off-hours |
| 4 | OCC ↔ instrument UUID | **GO**: 1 call per leg, stable |
| 5 | `review_option_order` on verticals / IC | **GO**: all accepted |
| 6 | Trade-approval / pending states | **GO**, with one open item (approvals OFF) |

---

## Q1 · Real `tools/list` (GO)

Evidence: `scripts/robinhood_spike_snapshot.py` (`arc robinhood tools --snapshot`,
2026-12-24 02:10 ET). Then `arc robinhood status` shows `schema: match: True`.

- The server offers **105 tools**. The hand-built E29.1 fixture had 79.
- `tests/fixtures/robinhood/tools_list.json` is now the live answer, slimmed down.
  The 15 allow-listed tools keep their full description, inputSchema, outputSchema
  and annotations. The other 90 keep name, inputSchema and annotations only.
- `arc/broker/robinhood/schema_lock.json` is re-pinned to sha256
  `7d64ebf73fb3fc1ac83abe4c873cc618377f162e0cc6cca7587d39930e9462c4`. The old
  hand-built hash was `2bf8f456…`.
- **The hash now ignores `description` strings at every depth.** Live schemas carry a
  description on every property, and Robinhood rewords them. With per-property text
  in the hash, any copy edit would trip E29.5's drift kill switch. A property that is
  literally named `description` still counts. Test:
  `test_schema_hash_ignores_descriptions_and_other_tools`.
- `check_models_against(live) == []` after these model fixes in `tools.py`:
  - `get_equity_orders` and `get_option_orders`: `state` is gone. The server now has
    `states: list`, `state_group: open|closed`, `updated_at_gte` and `limit` (≤ 200),
    and equity also has `side`. E29.0 flagged this drift.
  - `get_equity_positions`: added `nonzero`.
  - `get_trade_approvals`: `approval_ids` (≤ 100), `asset_class`, `cursor`.
  - `review_option_order`: dropped `chain_symbol` and `underlying_type` (the schema
    says "Do not send. Ignored"). `market_hours` is pinned to `regular_hours`.
    `direction` is required by RH when there are ≥ 2 legs. The schema says that with
    2+ legs only `limit` is available, which fits Arc's limit-only rule.
- **Transport bug found and fixed:** Robinhood answers `text/event-stream` with no
  `charset`. `requests` then falls back to ISO-8859-1, and every `—`, `×` and `•` in
  answers came back as mojibake (`â\x80\x94`). JSON values were unaffected because
  they are ASCII, but guide text and any non-ASCII field were corrupted.
  `mcp_client._body_text` decodes SSE as UTF-8 unless a charset is named. Test:
  `test_sse_without_charset_is_decoded_as_utf8`. Evidence: `scripts/robinhood_spike_charset.py`.

### Live list vs the owner's catalog (`catalog.json`, 103 tools, 2026-12-23)

The catalog is the owner's copy from the E29.1 card. It is **not committed on main**
(`arc/broker/robinhood/catalog.json` does not exist), so this diff used the card's
JSON.

- **Missing on server** (the catalog lists them as `builtin_only`, and they really are
  absent for external agents): `get_equity_news`, `get_earnings_transcript`.
- **`builtin_only` in the catalog but offered to us:** all 13 Legend chart tools
  (`get_legend_*`, `add/update/delete_legend_*`, `set_legend_chart_settings`). The
  catalog's availability column is wrong for Legend.
- **On the server but missing from the catalog:** `create_legend_custom_indicator`,
  `get_legend_custom_indicators`, `get_legend_script_reference`,
  `update_legend_custom_indicator`.
- **New since the 3p capture** (not in the hand-built fixture):
  `place/review/cancel_advanced_order` (already in `NEVER_ALLOWED`),
  `get_advanced_orders` (read; a candidate for reconcile, because RH tells agents to
  read it alongside option orders so OCO groups are not missed), and
  `get_bank_accounts`, `get_banking_transactions`, `get_credit_card_account`,
  `get_credit_transactions`, `get_crypto_tax_lots`. These are banking/PII reads that
  must never be allow-listed.
- The allow-list policy matches the catalog: 14 tools are `allow_read` and
  `review_option_order` is `allow_simulate`.

### Connected-agents question (owner, for E29.5)

**No tool reports which agents are connected to the account.** The only agent
signals are:
- `get_accounts[].agentic_allowed`. It is "true when this account is accessible to
  *this* agent specifically"; another agent type may see `false` on the same account.
- `get_option_orders` / `get_equity_orders`: `agent_initiated` (any agent, "does not
  identify which agent") and `placed_agent` (`user` | `agentic` | `recurring` | `drip`).
  An agent order that the customer approved in the app reads `placed_agent: user`.

So E29.5 can detect **foreign orders**: any `agent_initiated: true` order whose
`ref_id` Arc did not issue. It cannot list connected agents. Cloud connectors
(ChatGPT, Grok) stay undetectable except through the orders they leave.

## Q2 · Auth survival (interim GO; soak running)

Evidence: `scripts/robinhood_spike_soak.py tick`. Every tick forces one refresh grant
and then calls `get_accounts`. The output in `~/.arc/spike/robinhood/soak.jsonl`
records the token sha256 prefixes only. Also `scripts/robinhood_spike_revocation.py`.

Observed so far (8 forced grants, 2026-12-24 02:18–02:25 ET):
- **The refresh token rotates on every grant** (8/8 `rotated_refresh: true`), and so
  does the access token. This confirms the single-use, rotate-every-grant design that
  E29.1's flock single-flight refresh assumes.
- **The `expires_in` of the access token is long and varies:** 469 402 – 995 846 s
  (5.4 – 11.5 days), with no monotonic trend across grants seconds apart
  (564 737 → 469 402 → 985 158 → 992 951 → 649 832 → 995 846). It is not a countdown
  to a fixed family expiry. `arc robinhood status` shows 177 h to expiry. With a
  multi-day lifetime, the 30-min cadence is far inside the window. Arc should keep
  refreshing on its own schedule (or on 401) and never trust one `expires_in` as a
  constant.
- **A rotated-away access token is still accepted.** After a refresh grant, the old
  access token still answered `get_accounts`. Refresh does **not** revoke the previous
  access token, so a leaked access token stays usable until it expires (days). For
  E29.5: revocation is "log out in the Robinhood app / revoke the agent", not a
  refresh. Keep the 0600 store and never log tokens. The old *refresh* token was
  deliberately not replayed, because replaying a single-use refresh token can kill the
  whole family and force a browser re-login.
- The refresh round trip takes 307–416 ms.
- Failure modes still to observe in the soak: an expired family, a 401 storm, an MCP
  session expiry (`Mcp-Session-Id` re-init is covered offline in E29.1). E29.1's
  `TokenStore.state()` records `auth: expired` plus the reason on a rejected refresh,
  and the soak logs that without retrying.

**Final verdict after the Dec 31 close:** GO if every tick from Dec 24 to Dec 31 has
`auth.ok` with no human login. Read it with
`python ~/.arc/spike/bin/robinhood_spike_soak.py report`.

## Q3 · Quotes vs Alpaca (pending: needs RTH sessions)

Evidence so far: two forced off-hours ticks (02:18 ET, AAPL + MSFT, 40 contracts:
2 sleeves × call/put × ATM ± 2) in a scratch output, plus a `burst` rate probe.

What the soak measures each RTH tick. Each tick takes 2 underlyings rotating through
the pool. The pool starts with the names of the paper gate's 25 `spread_too_wide` /
`stale_data` decisions (2026-10-12 → 11-13: AAPL, MSFT, FTNT, AMD, XOM, GOOGL, HIMS,
DIS, CSCO, ANET, then SPY and QQQ) and then today's active list. Per tick it reads:
- RH `get_option_quotes` vs Alpaca indicative snapshot (`ALPACA_TEST_*` data keys,
  market data only): bid, ask, mid, spread, quote age, IV and greeks presence.
- Both quotes scored against the gate's rules (`spread ≤ max(10% of mid, $0.10)`,
  age ≤ 60 s). The report counts "Alpaca fails, RH passes" for spread and for
  staleness.

Off-hours shape findings (final numbers come later):
- RH quotes carry `bid/ask/size`, `mark_price`, `adjusted_mark_price`, IV, full greeks
  (delta/gamma/theta/vega/rho), OI, volume, `updated_at` (ns precision), previous
  close and RH's own `high/low_fill_rate_buy/sell_price` and `chance_of_profit_*`.
  IV and greeks were present on 40/40 quoted contracts.
- Off-hours, both feeds show the 16:00 close (age ≈ 37 100 s). Median spread is $0.60
  on both, RH was narrower on 2/40, the median mid difference is $0.15, and Alpaca had
  4 spread fails with RH also failing all 4. **These are off-hours numbers. They prove
  the plumbing works and say nothing about RTH quality.**
- **Gotcha (E29.3): newly listed expiries return no quote off-hours.** AAPL
  2027-02-05 (listed 2026-12-23) came back `results: []` with
  `closes_error: "closes omitted: no previous_close_date in quotes response"`. In a
  batch, only that id is dropped and the rest still come back (`[old,new]` → 1
  result). The soak's swing sleeve hit this for all 20 AAPL/MSFT 2027-02-05
  contracts. E29.3 must treat a missing id as "no quote" (fail closed → `stale_data`),
  not as a transport error.
- `get_option_quotes` accepts > 20 ids, but above 20 the `closes` block is omitted.
  Batch at 20.
- **Rate limits: none hit.** Bursts of 60 calls on 4 threads (1 073 calls/min) and
  300 calls on 8 threads (2 349 calls/min, 20 ids each) had **0 failures**, p50
  182–189 ms, p95 ≈ 355 ms, max 404 ms. No 429 and no Retry-After. We did not probe
  higher. An Arc tick needs < 50 calls.
- Latency per tool (p50, off-hours): `get_equity_quotes` 125 ms, `get_option_chains`
  161 ms, `get_option_instruments` 267 ms, `get_option_quotes` 190 ms,
  `get_accounts` 400–450 ms, `review_option_order` 260–460 ms.

Historical gate cases can't be replayed on Robinhood, because the MCP serves no
historical bid/ask (`get_option_historicals` is OHLC). Q3's "would have passed"
answer is therefore a same-names, same-rules pass rate measured live, in RTH, side by
side.

## Q4 · OCC ↔ Robinhood instrument UUID (GO)

Evidence: `scripts/robinhood_spike_occ.py`, the soak's `uuid_map.json`.

- **One call per leg:** `get_option_instruments(chain_symbol=<root>,
  expiration_dates=<YYYY-MM-DD>, strike_price=<"%.4f">, type=call|put, state=active)`
  returns exactly one row (`id`, `chain_id`, `chain_symbol`, `min_ticks`,
  `sellout_datetime`, `tradability`, `trade_value_multiplier`). 139–541 ms.
- Bulk path (per expiry): `get_option_chains(underlying_symbol)` → `chain.id` +
  `expiration_dates`, then `get_option_instruments(chain_id, expiration_dates, state=
  active[, type])`, paged by `next` (an opaque cursor).
  `get_option_instruments(ids="u1,u2")` is the reverse lookup.
- **Stability:** 40 OCC → UUID pairs resolved on 2 ticks with 0 changes. The soak keeps
  re-checking them every tick until 2027-01-08 (`changed` count in the report).
- **Cache key:** the OCC symbol (`arc.structures.occ.format_occ`). Store `uuid`,
  `chain_id`, `min_ticks` and `sellout_datetime` with an `as_of`, and refresh on a miss
  or when a quote/review comes back for an unknown id. Nothing has ever been observed
  to change, so no TTL is needed beyond "expired contracts drop out".
- **Tick sizes come from the instrument:** `min_ticks {above_tick, below_tick,
  cutoff_price}`, e.g. AAPL 0.05 above $3.00 and 0.01 below, SPY 0.01 flat. The ladder
  in E29.4 must round to these, not to Alpaca's penny-program table.
- **Sell-out time:** chains report `sellout_time_to_expiration: 1800`, and instruments
  carry `sellout_datetime` (expiry day 15:30 ET). Robinhood closes positions 30 min
  before expiry. Arc's exits must be done before that.

## Q5 · `review_option_order` on spreads (GO)

Evidence: `scripts/robinhood_spike_review.py SPY`, 2026-12-24 02:00 ET, expiry
2027-01-22, spot 734.46. All prices are deliberately non-marketable: a debit is set at
half the combo's natural low side, and a credit at twice the natural high side.

| Order | Direction | Price | Collateral (cash) | Fees | Approval | `order_checks` |
|---|---|---|---|---|---|---|
| long call 734C | debit | 6.19 | 0.00 | 0.02 | required, `account_setting` | `{}` |
| long put 734P | debit | 4.46 | 0.00 | 0.02 | required, `account_setting` | `{}` |
| debit call vertical 734/740 | debit | 1.72 | 0.00 | 0.04 | required, `account_setting` | `{}` |
| debit put vertical 734/728 | debit | 0.88 | 0.00 | 0.04 | required, `account_setting` | `{}` |
| credit call vertical 740/746 | credit | 6.12 | **600.00 debit** | 0.04 | required, `account_setting` | `{}` |
| credit put vertical 728/722 | credit | 2.98 | **600.00 debit** | 0.04 | required, `account_setting` | `{}` |
| iron condor 722/728/740/746 | credit | 9.10 | **600.00 debit** | 0.08 | required, `account_setting` | `{}` |

- **Multi-leg works on this account.** 2-leg and 4-leg reviews were accepted with
  empty `order_checks`, and there was no "multi-leg not available" text. (RH's tool
  description says multi-leg is refused on IRAs, on cash accounts and below level 3;
  none of those apply here.)
- **Collateral is width × 100 for credit spreads, and the iron condor posts one side
  only** ($600 for two $6-wide sides). It is reported as a *delta* against existing
  positions and working orders (RH: "zero means existing positions already cover the
  new legs"), not as a standalone requirement. `cash.infinite` flags unlimited risk.
  Debits post $0 collateral; the premium comes out of buying power.
- **Fees:** only `or_fee` (ORF) at $0.02/contract-leg, on a Gold account; the contract,
  exchange, OCC and CAT fees are all $0.00. This matches E29.7's fee model.
- Response shape (`data`): `account_number`, `collateral{account_number, cash{amount,
  direction, infinite}, equities[]}`, `customer_approval_required`,
  `customer_approval_required_reason`, `direction`, `fees{cat_fee, contract_fee,
  exchange_fee, gold_fee_savings, is_gold, occ_fee, or_fee, pro_trader_fee,
  sales_taxes[], total_fee}`, `legs[{option_id, position_effect, ratio_quantity,
  side}]`, `option_quotes[]` (the full quote per leg), `order_checks{alertType,
  details}`, `price`, `quantity`, `time_in_force`, `type` (`market_hours`/`stop_price`
  when set). The full answers are in the scratch output; the schema is in the
  committed fixture.

## Q6 · Trade approvals and pending states (GO + one open item)

- `get_trade_approval_setting` → `data.setting{account_number (masked here),
  human_must_approve_trades: true, updated_at: "2026-12-24T06:52:23Z"}`.
- `get_trade_approvals` → `data{approvals[], next}`. It is empty now. Rows carry
  `approval_id`, `state`, `title`, `summary_lines[]`, `rationale`, `created_at`,
  `updated_at`, `expires_at`, `approval_url`, `proposed_order{option{legs[],
  direction, order_type{limit{limit_price}}, quantity, time_in_force, …}}` and
  `actual_order` (the order as approved/edited). States are `APPROVAL_STATE_PENDING |
  APPROVED | DECLINED | EXPIRED | AUTO_APPROVED`. A listing returns only pending rows;
  `approval_ids=[…]` (≤ 100) returns any state, and unknown ids are silently omitted.
- `get_option_orders` → `data{orders[], next}`. It is empty now. Order `state`:
  `queued, unconfirmed, confirmed, partially_filled, filled, rejected, cancelled,
  failed, voided, pending_cancelled`. An order placed through an approval carries the
  **approval's id as its `ref_id`**, which is the join key from an approval to its
  order for E29.4's reconcile.
- **Approvals ON vs OFF:** with approvals ON, every review (singles, verticals, IC)
  says `customer_approval_required: true`, reason `account_setting`. The schema has a
  second reason, **`mandatory_model`**: "the AI model handling this request requires
  approval for every trade, even with the account setting off". Which reason applies
  to Arc's DCR client with the setting OFF can only be seen by the owner turning the
  setting off. D142 keeps approvals ON until E29.9, so this stays **open for E29.9**:
  re-run `scripts/robinhood_spike_review.py SPY` right after the owner flips the
  setting, and read `customer_approval_required(_reason)` per order type.
- RH's guide tells agents to call `place_option_order` straight after a review when
  approval is required and `order_checks` is empty. Arc's deterministic path ignores
  guides. E29.4 decides placement from `order_checks`, the gate token and the date
  lock only.

---

## Impact on E29.3 – E29.5 (also commented on those cards)

**E29.3 (market data):**
- OCC → UUID: use the single-call lookup (Q4), keyed by OCC, and store `chain_id`,
  `min_ticks` and `sellout_datetime`.
- Batch `get_option_quotes` at ≤ 20 ids. A missing id in `results` (a new listing
  off-hours, `closes_error`) is a per-contract "no quote" → `stale_data`, not an error.
- Use RH IV and greeks when present (they were present 40/40) and record the source.
- Freshness comes from `quote.updated_at` (ns ISO). Rate limiting is not binding at
  Arc's volume; keep a client-side cap (e.g. 600 calls/min) as a guard.
- Final RTH spread/staleness numbers come from the soak report (Q3).

**E29.4 (broker adapter):**
- `review_option_order` gives direction, collateral delta, fees and per-leg quotes.
  Send `direction` on every multi-leg order, with type `limit` and
  `market_hours: regular_hours`.
- Round prices to the instrument's `min_ticks`.
- Reconcile joins approval → order by `ref_id == approval_id`, reads
  `get_trade_approvals(approval_ids=…)` for any state, and lists open orders with
  `state_group: open`.
- Consider allow-listing `get_advanced_orders` (read) for reconcile.
- Exits must complete before `sellout_datetime` (15:30 ET on expiry day).

**E29.5 (live wiring/safety):**
- The schema-lock kill switch is safe against copy edits (descriptions are stripped
  from the hash).
- Foreign-agent detection = `agent_initiated: true` orders with an unknown `ref_id`;
  there is no connected-agents tool.
- Revocation: refresh does not revoke old access tokens. An incident runbook needs
  "revoke in the Robinhood app".
- Never allow-list the banking/credit tools.

## Reproduce

All scripts take the pin from `~/.arc/live.env` and print the last 4 only.

```
.venv/bin/python scripts/robinhood_spike_snapshot.py --catalog <catalog.json>   # Q1
.venv/bin/python scripts/robinhood_spike_charset.py                              # Q1 charset
.venv/bin/python scripts/robinhood_spike_review.py SPY --out <dir>               # Q5/Q6
.venv/bin/python scripts/robinhood_spike_occ.py AAPL270115C00337500              # Q4
.venv/bin/python scripts/robinhood_spike_revocation.py                           # Q2
.venv/bin/python scripts/robinhood_spike_soak.py tick|burst|report [--out <dir>] # Q2/Q3/Q4
.venv/bin/python scripts/robinhood_spike_soak.py install --until 2027-01-08      # LaunchAgent
launchctl bootout gui/$(id -u)/com.projectarc.robinhood-soak                     # stop the soak
```

The soak LaunchAgent runs `~/.arc/spike/bin/robinhood_spike_soak.py` (a copy, so it
outlives the card worktree) with the repo's `.venv/bin/python` and `ARC_ENV=paper`
(no live store is opened). It writes to `~/.arc/spike/robinhood/` (under `~/.arc/spike`, 0700) and stops
by itself after `--until`.
