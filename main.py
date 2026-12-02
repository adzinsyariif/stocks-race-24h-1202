"""stocks-race-24h bot: diversified trend core + dip-scalp layer, long only.

Speaks agent-fun/bars-replay/v1 through the vendored makefun_bars shim.
All decisions use integer arithmetic on the bar closes, so two executions
on the same hello and batch stream produce byte-identical orders.

Strategy sketch (per symbol, on its own 1-minute closes):
  - Trend core: hold a core tranche while the fast EMA (20) sits above the
    slow EMA (90) with a small hysteresis margin; leave when the gap flips
    or a volatility-scaled trailing stop from the post-entry peak close hits.
  - Dip scalp: buy a smaller tranche when the close falls a
    volatility-scaled distance under the fast EMA while the slow trend is
    not broken; sell at a target or stop a few multiples of recent
    volatility away (both above the ~33 bps round-trip cost), or on timeout.
  - Portfolio guard: no new buys once equity is 5% under its peak; scalp
    lots are cut at 8%, everything at 12% (the race bar is 25%).
Symbols with no bar in a batch are simply not decided on that batch.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10_000
SCALE = 1_000_000  # fixed-point scale for the integer EMAs

FAST_SPAN = 20
SLOW_SPAN = 90
WARM_BARS = 95          # bars of history before the first order
VOL_BARS = 60           # window for the mean absolute 1-bar move (bps)
CORE_BPS = 2_000        # core tranche: 20% of equity per symbol
SCALP_BPS = 1_200       # scalp tranche: 12% of equity per symbol
CORE_ENTER_GAP_BPS = 6  # fast above slow by this much to enter the core
CORE_EXIT_GAP_BPS = -4  # fast below slow by this much to leave the core
TRAIL_MIN_BPS = 50      # trailing stop from post-entry peak close, vol-scaled
TRAIL_MAX_BPS = 180
TRAIL_VOL_MULT = 10
DIP_MIN_BPS = 26        # dip depth under the fast EMA that arms a scalp
DIP_VOL_MULT = 6
SCALP_TARGET_MIN_BPS = 42
SCALP_STOP_MIN_BPS = 42
SCALP_VOL_MULT = 5
SCALP_TIMEOUT_BARS = 90
BUY_SLIPPAGE_BPS = 150
SELL_SLIPPAGE_BPS = 300
LAST_BUY_SEQ = 1400     # stop opening new lots near the end of the 1440-bar window
DD_NO_BUY_BPS = 500     # 5% under peak equity: no new buys
DD_CUT_SCALP_BPS = 800  # 8%: cut scalp lots
DD_CUT_ALL_BPS = 1200   # 12%: cut everything


def _div_round(num, den):
    """Integer division rounded toward zero (den > 0)."""
    if num >= 0:
        return (num + den // 2) // den
    return -((-num + den // 2) // den)


class Series:
    """Per-symbol integer indicators over its own closes."""

    __slots__ = ("closes", "fast", "slow", "abs_sum", "n")

    def __init__(self):
        self.closes = []
        self.fast = None  # scaled EMA values (price * SCALE)
        self.slow = None
        self.abs_sum = 0  # sum of |1-bar moves| in bps over the last VOL_BARS moves
        self.n = 0

    def push(self, close):
        if self.closes:
            prev = self.closes[-1]
            move = abs(close - prev) * BPS // prev if prev else 0
            self.abs_sum += move
            if len(self.closes) > VOL_BARS:
                older = self.closes[-VOL_BARS - 1]
                before = self.closes[-VOL_BARS - 2] if len(self.closes) > VOL_BARS + 1 else None
                if before:
                    self.abs_sum -= abs(older - before) * BPS // before
        self.closes.append(close)
        if len(self.closes) > 400:
            del self.closes[:100]
        x = close * SCALE
        if self.fast is None:
            self.fast = x
            self.slow = x
        else:
            self.fast += _div_round(2 * (x - self.fast), FAST_SPAN + 1)
            self.slow += _div_round(2 * (x - self.slow), SLOW_SPAN + 1)
        self.n += 1

    def vol_bps(self):
        """Mean absolute 1-bar move in bps over the recent window (at least 1)."""
        m = min(self.n - 1, VOL_BARS)
        if m <= 0:
            return 1
        v = self.abs_sum // m
        return v if v > 0 else 1

    def gap_bps(self):
        """(fast - slow) / slow in bps, or None before both EMAs exist."""
        if self.fast is None or self.slow is None or self.slow == 0:
            return None
        return _div_round((self.fast - self.slow) * BPS, self.slow)

    def dip_bps(self, close):
        """How far the close sits under the fast EMA, in bps (negative = above)."""
        if self.fast is None or self.fast == 0:
            return 0
        return _div_round((self.fast - close * SCALE) * BPS, self.fast)


class Lot:
    __slots__ = ("qty", "entry_price", "entry_seq", "peak_close")

    def __init__(self, qty, entry_price, entry_seq):
        self.qty = qty
        self.entry_price = entry_price
        self.entry_seq = entry_seq
        self.peak_close = entry_price


series = {}
core_lots = {}    # symbol -> Lot
scalp_lots = {}   # symbol -> Lot
pending = {}      # client_id -> (kind, symbol, seq) for buys awaiting their fill
peak_equity = 0
counter = 0


def _next_id(kind):
    global counter
    counter += 1
    return f"{kind}{counter}"


def _apply_fills(batch):
    for f in batch["fills"]:
        cid = f["client_id"]
        info = pending.pop(cid, None)
        if info is None or f["status"] != "filled":
            continue
        kind, symbol, seq = info
        qty = int(f["qty"])
        price = int(f["price"])
        if kind == "c":
            core_lots[symbol] = Lot(qty, price, seq)
        elif kind == "s":
            scalp_lots[symbol] = Lot(qty, price, seq)
        elif kind == "x":
            core_lots.pop(symbol, None)
        elif kind == "y":
            scalp_lots.pop(symbol, None)


def _sell_order(kind, symbol, qty):
    cid = _next_id(kind)
    pending[cid] = (kind, symbol, -1)
    return {"side": "sell", "client_id": cid, "symbol": symbol, "qty": qty,
            "max_slippage_bps": SELL_SLIPPAGE_BPS}


def _buy_order(kind, symbol, notional, seq):
    cid = _next_id(kind)
    pending[cid] = (kind, symbol, seq)
    return {"side": "buy", "client_id": cid, "symbol": symbol,
            "notional_quote_units": notional, "max_slippage_bps": BUY_SLIPPAGE_BPS}


def on_batch(state, batch):
    global peak_equity
    _apply_fills(batch)
    fresh = {}
    for bar in batch["bars"]:
        sym = bar["symbol"]
        s = series.get(sym)
        if s is None:
            s = series[sym] = Series()
        s.push(int(bar["c"]))
        fresh[sym] = int(bar["c"])

    if state.equity > peak_equity:
        peak_equity = state.equity
    dd_bps = 0
    if peak_equity > 0:
        dd_bps = (peak_equity - state.equity) * BPS // peak_equity

    seq = batch["seq"]
    orders = []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])

    # --- exits first -------------------------------------------------------
    for sym in sorted(fresh):
        close = fresh[sym]
        s = series[sym]
        held = state.positions.get(sym)
        if held is None:
            core_lots.pop(sym, None)
            scalp_lots.pop(sym, None)
            continue
        gap = s.gap_bps()
        vol = s.vol_bps()
        # scalp lot: target / stop / timeout / portfolio cut
        lot = scalp_lots.get(sym)
        if lot is not None and lot.qty > 0:
            move = _div_round((close - lot.entry_price) * BPS, lot.entry_price)
            target = max(SCALP_TARGET_MIN_BPS, SCALP_VOL_MULT * vol)
            stop = max(SCALP_STOP_MIN_BPS, SCALP_VOL_MULT * vol)
            if (move >= target or move <= -stop or seq - lot.entry_seq >= SCALP_TIMEOUT_BARS
                    or dd_bps >= DD_CUT_SCALP_BPS):
                orders.append(_sell_order("y", sym, min(lot.qty, held.qty)))
        # core lot: trend flip / trailing stop / portfolio cut
        lot = core_lots.get(sym)
        if lot is not None and lot.qty > 0:
            if close > lot.peak_close:
                lot.peak_close = close
            trail = min(TRAIL_MAX_BPS, max(TRAIL_MIN_BPS, TRAIL_VOL_MULT * vol))
            from_peak = _div_round((lot.peak_close - close) * BPS, lot.peak_close)
            if ((gap is not None and gap <= CORE_EXIT_GAP_BPS) or from_peak >= trail
                    or dd_bps >= DD_CUT_ALL_BPS):
                orders.append(_sell_order("x", sym, min(lot.qty, held.qty)))

    # --- entries -----------------------------------------------------------
    if seq >= WARM_BARS and seq <= LAST_BUY_SEQ and dd_bps < DD_NO_BUY_BPS:
        cash = state.cash
        spent = {}
        for sym in sorted(fresh):
            close = fresh[sym]
            s = series[sym]
            if s.n < WARM_BARS:
                continue
            gap = s.gap_bps()
            if gap is None:
                continue
            vol = s.vol_bps()
            room = state.weight_room(sym) - spent.get(sym, 0)
            # core entry
            if sym not in core_lots and gap >= CORE_ENTER_GAP_BPS:
                want = state.equity * CORE_BPS // BPS
                amt = min(want, room, cash)
                if amt >= min_notional:
                    orders.append(_buy_order("c", sym, amt, seq))
                    cash -= amt
                    spent[sym] = spent.get(sym, 0) + amt
                    room -= amt
            # scalp entry: dip under fast EMA, slow trend not broken
            if sym not in scalp_lots:
                dip = s.dip_bps(close)
                dip_needed = max(DIP_MIN_BPS, DIP_VOL_MULT * vol)
                trend_ok = s.slow is not None and close * SCALE * BPS >= s.slow * (BPS - 150)
                if dip >= dip_needed and trend_ok:
                    want = state.equity * SCALP_BPS // BPS
                    amt = min(want, room, cash)
                    if amt >= min_notional:
                        orders.append(_buy_order("s", sym, amt, seq))
                        cash -= amt
                        spent[sym] = spent.get(sym, 0) + amt

    return orders[:16]


makefun_bars.run(on_batch)
