# XSP check: can the account trade it, and what does it cost? (E38.1)

Read 2026-12-28. Evidence: Robinhood reads and `review_option_order` answers (it only
simulates; nothing was placed), Alpaca reads, and Cboe's own pages.

## Answer

- **Accepted.** `review_option_order` took a $5-wide XSP put spread, to open and to close,
  with no warning. The review is not an order: only a real order proves it end to end.
- **Quoted width at the 30-day strikes was about the same as SPY's** at one closing
  snapshot: $0.10 against $0.09 at 16 delta, $0.11 against $0.11 at 30 delta. At 14 days
  XSP's put spreads were 2 to 2.5 times wider. One snapshot settles nothing; the log needs 10 sessions.
- **The fee is higher:** $0.74 per spread per order, against $0.04 on SPY.
- **The expiry matters more than the product.** XSP's own nearest 30-day expiry
  (Wednesday 2027-01-27, no open interest) quoted $0.37 and $0.53. Use expiries SPY also lists.

## Review answers

One spread, 30 days, 16-delta short put, limit priced so it could not fill.

| | XSP open | XSP close | SPY open | SPY close |
|---|---:|---:|---:|---:|
| Accepted | yes | yes | yes | yes |
| Warnings (`order_checks`) | none | none | none | none |
| Contract fee | $0.70 | $0.70 | $0 | $0 |
| Exchange fee | $0 | $0 | $0 | $0 |
| Regulatory fee | $0.04 | $0.04 | $0.04 | $0.04 |
| **Total fee** | **$0.74** | **$0.74** | **$0.04** | **$0.04** |
| Collateral held | $500 | - | $500 | - |

- The contract fee is $0.35 per contract with Robinhood Gold. The answer shows Gold saves
  $0.15, so it is $0.50 without.
- Both products need the owner's approval in the app (`customer_approval_required`).
- Cboe charges customers $0.07 per contract on XSP orders of 10 or more contracts. Not
  tested here; we would trade one.
- The answers do not say whether cash settlement has a fee.

## Quotes against SPY

Both legs' bid/ask spreads added, $ per share. Same expiries, each product's own strikes at
the target delta, last Robinhood quotes of the day (about 16:15 ET).

| Days (expiry) | Spread | SPY | XSP |
|---|---|---:|---:|
| 14 (2027-01-11) | put 16 delta | 0.11 | 0.28 |
| 14 | put 30 delta | 0.16 | 0.32 |
| 14 | call debit 50 delta | 0.21 | 0.37 |
| 30 (2027-01-29) | put 16 delta | 0.09 | 0.10 |
| 30 | put 30 delta | 0.11 | 0.11 |
| 30 | call debit 50 delta | 0.15 | 0.17 |
| 45 (2027-02-05) | put 16 delta | 0.12 | 0.10 |
| 45 | put 30 delta | 0.18 | 0.11 |
| 45 | call debit 50 delta | 0.18 | 0.17 |

- XSP shows less size: 46 to 49 contracts at the 16-delta legs and 5 to 33 at the 30-delta
  legs, against 49 to 228 on SPY. Enough for one spread.
- **Rough entry cost, S3's spread (30 days, 16 delta), at our 0.25 x spread assumption:**
  XSP $2.50 + $0.74 = $3.24; SPY $2.25 + $0.04 = $2.29. S1 pays again to close. S3 does
  not, if settlement is free. So S3 is not clearly the dearer one, as the plan assumed.

## Contract facts

| | XSP | Source |
|---|---|---|
| Multiplier | $100; index is 1/10 of the S&P 500 | [Cboe fact sheet][facts] |
| Tick | $0.01, all series, any premium | Cboe fact sheet; Robinhood's chain agrees |
| Exercise | European: no early assignment | Cboe fact sheet |
| Settlement | Cash, next business day, at 1/10 of the official S&P 500 close on the last trading day (PM) | Cboe fact sheet |
| Last trading | 16:00 ET on expiry day; 16:15 ET on other days | Cboe fact sheet |
| OCC symbol | Root `XSP`, e.g. `XSP270129P00709000`. No second root, unlike SPX/SPXW | Cboe fact sheet; Alpaca uses the same symbols |
| Fee at Cboe | $0.07 per contract from 10 contracts up; a rebate below | [Cboe fee schedule][fees] |

[facts]: https://cdn.cboe.com/resources/xsp/XSP_Options_Fact_Sheet.pdf
[fees]: https://cdn.cboe.com/resources/membership/Cboe_FeeSchedule.pdf

**Index level:** not through anything Arc may call today. `get_equity_quotes` answers 404 for
XSP. Robinhood has `get_index_quotes`, but it is not on Arc's allow-list, so it was not called
and XSP on it is untested. The chain itself gives a level: call minus put plus strike agreed
within $0.05 across nine strikes. That is a forward price, not the settlement value.

## What S3 needs

1. **Expiries SPY also lists.** The nearest-to-30-days rule would pick thin midweek ones.
2. **XSP fees in `config/costs.yaml`:** $0.35 per contract on top of the regulatory fee.
   Today's Robinhood table would charge XSP as if it were SPY.
3. **A settlement value.** `settle_from_market` reads the root's daily stock bar, which XSP
   does not have, so an expired XSP spread would stay open in our books. It needs the
   official S&P 500 close divided by 10.
4. **An index level** for the entry rules: add the index tool to the allow-list, or derive it
   from the chain.
5. **XSP in `penny_all_underlyings`** if a single leg is ever sent. Spreads already use $0.01.
6. **Deltas from Robinhood.** Alpaca's chain sends none for XSP.
7. **A paper route.** Alpaca's paper account lists XSP contracts as tradable. No paper order
   was tried.
8. **10 sessions of the log**, then the comparison below.

## The log

`index.spreads` now reads XSP right after each SPY, QQQ and IWM sample, on SPY's expiries. The
rows go to `data/index_spreads/xsp/`. SPY's sampling, tables and session count do not change.

    .venv/bin/arc data spread-report --tickers XSP --dir data/index_spreads/xsp

Alpaca's side may be unusable for XSP: in the closing snapshot its quotes were 15 minutes
older than SPY's. The log will show whether that holds during the session.

To repeat the review check: `scripts/robinhood_xsp_check.py --out <scratch dir>`.
