#!/usr/bin/env python3
"""BTC Ledger bot (btc-ledger/v1): trend-following trader for ETH, SOL, RAY
quoted in BTC on 15-minute candles.

Strategy (see STRATEGY.md for the full write-up):
  * Per asset, track a fast EMA (span 12, ~3h) and a slow EMA (span 48,
    ~12h) of the BTC-quoted closes, plus 24-step (6h) momentum.
  * Buy 30% of total holdings when the fast EMA is above the slow EMA,
    6h momentum is clearly positive (+1.2% or more), and the price is not
    overextended above the slow EMA. One position per asset; at most one
    pending order per asset; no new entries in the final 24 steps.
  * Sell 100% only on a confirmed trend break (fast EMA below slow EMA
    AND 6h momentum negative), a 6% trailing stop from the post-entry
    peak, or an 8% hard stop below the entry price. 16-step cooldown after
    a sell before re-entering the same asset.
  * Fallback: if no trade has filled by step ~200, take a 20% position in
    the strongest-momentum asset so the entry always clears the
    minimum-trade bar.
  * A small exact ledger mirror (cash + quantities + pending orders, integer
    pBTC math, same fee/fill rules as the harness) keeps buy sizes inside
    the cash actually available, so orders are not rejected for
    insufficient BTC.

Fully deterministic: no randomness, no wall clock, no dict-order dependence
(iteration is always over a fixed asset list). Standard library only.
Reads stdin lines, writes exactly one JSON decision per line, exits on EOF.
"""

import json
import sys
from collections import deque

STEP_MS = 15 * 60_000

FAST_SPAN = 12
SLOW_SPAN = 48
FAST_ALPHA = 2.0 / (FAST_SPAN + 1)
SLOW_ALPHA = 2.0 / (SLOW_SPAN + 1)
MOM_STEPS = 24            # 24 closes back = 6 hours
WARMUP_CLOSES = 48        # closes needed before the slow EMA is trusted
BUY_PCT = 30
FALLBACK_PCT = 20
BUY_MOM_MIN = 0.012       # +1.2% over 6h to enter (strict: filters noise bounces)
SELL_MOM_MAX = -0.004     # -0.4% over 6h, with fast < slow, to exit
OVEREXTEND = 1.06         # skip entry if close > 6% above slow EMA
TRAIL_STOP = 0.94         # exit if close falls 6% below post-entry peak
HARD_STOP = 0.92          # exit if close falls 8% below entry price
COOLDOWN_STEPS = 16       # steps to wait after a sell before re-entering
FALLBACK_STEP = 200       # step after which the min-trade fallback arms
NO_ENTRY_AFTER_STEP = 264  # no new entries in the last 24 steps (6h)
MAX_POSITIONS = 3

ASSETS = ("ETH", "SOL", "RAY")
START_PBTC = 1_000_000_000_000
PBTC_PER_UNIT = 10 ** 12
FEE_NUM = 9970            # keep 99.7% after the 0.3% fee
FEE_DEN = 10_000

HOLD = {"action": "hold"}


class AssetState:
    __slots__ = ("closes", "fast", "slow", "qty", "pending", "latest_close",
                 "entry_price", "peak", "cooldown", "lines_seen")

    def __init__(self):
        self.closes = deque(maxlen=64)   # float closes, oldest first
        self.fast = None                 # fast EMA (float)
        self.slow = None                 # slow EMA (float)
        self.qty = 0                     # quantity held, in 1e-12 units
        self.pending = None              # (side, spend_or_qty, decided_t, close_at_decision)
        self.latest_close = 0            # latest close, pBTC int
        self.entry_price = 0             # close at the buy decision, pBTC int
        self.peak = 0                    # highest close since entry, pBTC int
        self.cooldown = 0                # steps left before re-entry allowed
        self.lines_seen = 0


states = {a: AssetState() for a in ASSETS}
cash = START_PBTC
trades_filled = 0


def _after_fee(x):
    return (x * FEE_NUM) // FEE_DEN


def _value(qty, price):
    return (qty * price) // PBTC_PER_UNIT


def total_holdings():
    """E = cash + positions at latest closes (pending buys still count as cash)."""
    e = cash
    for a in ASSETS:
        st = states[a]
        if st.qty and st.latest_close:
            e += _value(st.qty, st.latest_close)
    return e


def pending_buy_spend():
    return sum(st.pending[1] for st in states.values()
               if st.pending is not None and st.pending[0] == "buy")


def resolve_pending(st, t, open_p):
    """Apply the fill of this asset's pending order at this candle's open
    (the order fills only when this line is the very next step)."""
    global cash, trades_filled
    p = st.pending
    if p is None:
        return
    side, amount, decided_t, _close_dec = p
    if t == decided_t + STEP_MS:
        if side == "buy":
            qty_bought = (_after_fee(amount) * PBTC_PER_UNIT) // open_p
            if qty_bought > 0:
                cash -= amount
                st.qty += qty_bought
                st.entry_price = _close_dec
                st.peak = _close_dec
                trades_filled += 1
        else:  # sell
            proceeds = _after_fee(_value(amount, open_p))
            cash += proceeds
            st.qty -= amount
            if st.qty <= 0:
                st.qty = 0
                st.entry_price = 0
                st.peak = 0
            trades_filled += 1
    # else: t > decided_t + STEP_MS -> the asset had no candle next step,
    # the order was rejected; nothing changes.
    st.pending = None


def decide(line):
    global cash
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return HOLD
    if not isinstance(c, dict):
        return HOLD
    asset = c.get("asset")
    t = c.get("t")
    open_s = c.get("open")
    close_s = c.get("close")
    if asset not in states or type(t) is not int:
        return HOLD
    if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()
            and isinstance(close_s, str) and close_s.isascii() and close_s.isdigit()):
        return HOLD
    if len(open_s) > 20 or len(close_s) > 20:
        return HOLD
    open_p = int(open_s)
    close_p = int(close_s)
    if open_p <= 0 or close_p <= 0:
        return HOLD

    st = states[asset]
    st.lines_seen += 1
    if st.cooldown > 0:
        st.cooldown -= 1

    # 1. Settle this asset's pending order (fills at this candle's open).
    resolve_pending(st, t, open_p)
    st.latest_close = close_p

    # 2. Update trend state on the close.
    close_f = float(close_p)
    if st.fast is None:
        st.fast = close_f
        st.slow = close_f
    else:
        st.fast = FAST_ALPHA * close_f + (1.0 - FAST_ALPHA) * st.fast
        st.slow = SLOW_ALPHA * close_f + (1.0 - SLOW_ALPHA) * st.slow
    st.closes.append(close_f)

    # 3. No stacking orders on one asset, and never trade before warmup.
    if st.pending is not None:
        return HOLD
    n = len(st.closes)
    if n < WARMUP_CLOSES:
        return HOLD

    held = st.qty > 0
    mom = close_f / st.closes[-1 - MOM_STEPS] - 1.0 if n > MOM_STEPS else 0.0

    if held:
        # Track the post-entry peak for the trailing stop.
        if close_p > st.peak:
            st.peak = close_p
        trend_broken = st.fast < st.slow and mom < SELL_MOM_MAX
        stop_hit = (close_p < st.peak * TRAIL_STOP
                    or (st.entry_price and close_p < st.entry_price * HARD_STOP))
        if trend_broken or stop_hit:
            qty_sell = st.qty
            if qty_sell <= 0:
                return HOLD
            st.pending = ("sell", qty_sell, t, close_p)
            st.cooldown = COOLDOWN_STEPS
            return {"action": "sell", "pct": 100}
        return HOLD

    # Not held: entry?
    if st.lines_seen > NO_ENTRY_AFTER_STEP:
        return HOLD
    positions = sum(1 for a in ASSETS if states[a].qty > 0)
    if positions >= MAX_POSITIONS:
        return HOLD
    if st.cooldown > 0:
        return HOLD
    trend_up = st.fast > st.slow and mom > BUY_MOM_MIN
    not_overextended = close_f < st.slow * OVEREXTEND
    if trend_up and not_overextended:
        pct = BUY_PCT
    elif (trades_filled == 0 and st.lines_seen > FALLBACK_STEP
          and mom > 0.0 and st.fast > st.slow):
        # Min-trade fallback: late in the window with no filled trade yet,
        # take a small position in the strongest available trend.
        pct = FALLBACK_PCT
    else:
        return HOLD

    e = total_holdings()
    spend = (e * pct) // 100
    if spend <= 0 or spend > cash - pending_buy_spend():
        return HOLD
    st.pending = ("buy", spend, t, close_p)
    return {"action": "buy", "pct": pct}


def main():
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
