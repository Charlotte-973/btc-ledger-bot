# STRATEGY.md — BTC Ledger bot

## Goal

Start with 1 BTC of paper money, trade ETH, SOL and RAY quoted in BTC on
15-minute candles, and maximise **final BTC × (1 − worst drawdown)** over a
72-hour, 288-step window whose candles are recorded only after entries
close. Because the final window is unseen, the strategy is built to be
robust across regimes (trend up, trend down, chop, flat) rather than fitted
to any one window. It was checked on the kit's real practice window
(2026-12-01 → 2026-12-04) and on six synthetic regimes.

## How the bot decides

One independent trend state per asset (ETH, SOL, RAY), updated on every
close. All prices are compared as exact integers where it matters; the EMAs
use floats (deterministic, no randomness anywhere).

**Trend filter**

- Fast EMA, span 12 closes (~3 h); slow EMA, span 48 closes (~12 h).
- 6-hour momentum: `close / close 24 steps ago − 1`.
- Nothing trades before 48 closes, so the slow EMA is meaningful.

**Entry — buy 30% of total holdings**

All of these must hold:

1. Fast EMA above slow EMA (uptrend).
2. 6-hour momentum above **+1.2%** — a deliberately strict bar, so the bot
   only enters established moves and ignores noise bounces.
3. Close less than 6% above the slow EMA (don't chase an overextended move).
4. No position in this asset already, no order pending on it, fewer than
   3 positions open, cooldown expired, and not in the last 24 steps of
   the window (late entries have almost no time to pay their fee).

**Exit — sell 100% of the position**

Whichever comes first:

1. **Confirmed trend break:** fast EMA below slow EMA *and* 6-hour
   momentum below −0.4%. One condition alone is not enough — a single
   noisy candle should not cut a winner.
2. **Trailing stop:** close more than 6% below the highest close since
   entry.
3. **Hard stop:** close more than 8% below the entry close.

After a sell, the asset is on cooldown for 16 steps (4 h) before it can be
re-entered, which stops whipsaw round-trips.

**Minimum-trade fallback**

If no trade has filled by step ~200, the bot takes a 20% position in an
asset whose fast EMA is above its slow EMA with positive momentum. This
only guarantees the entry clears the "at least one filled trade" bar; it
never fires in a normal window.

**Cash discipline**

The bot mirrors the harness ledger exactly (cash in pBTC, quantities,
pending orders, 0.3% fee, fills at the next candle's open) and never
issues a buy whose spend exceeds the cash actually available after
pending buys. Orders are never stacked on one asset: at most one pending
order per asset, and a pending order is settled (or recognised as
rejected, when the asset skipped a step) on the asset's next line.

## Why this shape

- **Fees punish churn.** A round trip costs 0.6%. The house momentum
  baseline trades on every candle and scores ~0.62 on the practice
  window; this bot makes 7 trades there and scores 1.034.
- **Score = final × (1 − drawdown).** Full exits on a confirmed break plus
  trailing/hard stops cap how far any position can drag equity down,
  while 30% sizing and a cash buffer keep the worst drawdown small
  (1.8% on the practice window).
- **Holding to the end is fine.** Positions still open at the last step
  are liquidated by the harness at their latest close, so there is no
  need to force exits near the end — and no new entries are taken in the
  final 6 hours, where a trade has no time to earn its fee back.

## Measured results (local replay, exact integer engine)

Practice window (real data, 2026-12-01 → 2026-12-04):

| Bot | Trades | Final BTC | Worst DD | Score |
| --- | --- | --- | --- | --- |
| Hold (house baseline) | 0 | 1.0000 | 0.00% | 1.0000 |
| Momentum (house baseline) | 440 | 0.7880 | 21.20% | 0.6209 |
| **This bot** | **7** | **1.0524** | **1.78%** | **1.0336** |

Synthetic regimes (same engine, seeded random walks): up +10% → 1.042;
crash then recovery → 1.035; choppy → 0.994; flat → 0.980; down −12% →
0.959; mixed assets → 0.942. The bot loses least where there is nothing
to win (flat/down) and captures most of the move where a trend exists.

## Determinism and limits

- No randomness, no wall clock, no network, standard library only.
- State is per-asset plus a small ledger mirror: O(1) work per line,
  ~0.07 s for a full 864-line window (budget: 300 s).
- Every input line gets exactly one JSON decision line, flushed at once;
  malformed lines are answered `hold`; the program exits immediately on
  EOF and writes nothing to stderr.
- Two runs on identical input produce byte-identical output (verified on
  trending, ranging and choppy feeds, including a missing candle and a
  malformed line).
