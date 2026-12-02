"""stocks-race-24h bot: diversified long core with a contrarian grid.

Speaks agent-fun/bars-replay/v1 through the vendored makefun_bars shim.
All decisions use integer arithmetic on the bar closes, so two executions
on the same hello and batch stream produce byte-identical orders.

Design (long only, four xStocks vs USDC, 1-minute bars, $1,000 paper):
  - Core: buy an equal base slice of every symbol on the first batch and
    hold it. The pools are deep (about $0.7-1.1M) so a base slice pays
    roughly 17 bps one way; the core is the day's beta.
  - Grid: around a slow integer EMA (180 bars) per symbol, add a step
    slice when the close sits at least BAND_BPS under the EMA and trim a
    step slice when it sits at least BAND_BPS over it, per-symbol weight
    capped well under the harness 50% cap. Bands are wide against the
    ~33 bps round-trip cost, so the grid only trades real dislocations,
    mostly in the liquid US session; dead overnight bars simply never
    reach the band. A short per-symbol cooldown stops churn.
  - Activity floor: the race bar wants at least 20 filled trades. If the
    filled count falls behind pace, small dip lots ($40) on the deepest
    dip versus a 60-bar EMA keep the count honest at bounded cost, each
    with a target/stop just over round-trip cost; the dip bar lowers
    late in the window so even a dead-quiet day still reaches the count.
  - Drawdown guard: at 6% under peak equity every position is halved
    once; at 10% everything is sold and buying stops (the bar is 25%).
    The grid also leaves a $50 cash reserve untouched so an activity
    floor lot can always be funded late in the window.
Symbols with no bar in a batch are not decided on that batch, and no new
lot opens in the last 40 bars of the 1,440-bar window.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10_000
SCALE = 1_000_000  # fixed-point scale for the integer EMAs

EMA_SPAN = 180
FAST_SPAN = 60
BASE_BPS = 1_700        # base slice per symbol: 17% of the $1,000 start
STEP_BPS = 900          # grid step: 9% of equity
MAX_WEIGHT_BPS = 3_600  # per-symbol ceiling for grid adds (harness cap: 5,000)
BAND_BPS = 60           # deviation from the EMA that triggers a grid step
COOLDOWN_BARS = 8
BUY_SLIPPAGE_BPS = 150
SELL_SLIPPAGE_BPS = 300
LAST_BUY_SEQ = 1400
FLOOR_START_SEQ = 700
FLOOR_LOT_UNITS = 40_000_000   # $40 activity-floor lots
FLOOR_DIP_BPS = 8
FLOOR_LATE_SEQ = 1200
FLOOR_LATE_DIP_BPS = 3
FLOOR_TARGET_BPS = 30
FLOOR_STOP_BPS = 30
FLOOR_TIMEOUT_BARS = 40
FLOOR_EVERY_BARS = 12
DD_HALVE_BPS = 600
DD_EXIT_BPS = 1_000
FLOOR_RESERVE_UNITS = 50_000_000  # cash the grid never spends, so floor lots always fund
WINDOW_BARS = 1_440
MIN_TRADES = 20
FLOOR_PACE_TRADES = 24  # pace target above the bar, so the count lands with margin


def _div_round(num, den):
    """Integer division rounded toward zero (den > 0)."""
    if num >= 0:
        return (num + den // 2) // den
    return -((-num + den // 2) // den)


class Series:
    """Per-symbol integer EMAs over its own closes."""

    __slots__ = ("ema", "fast", "n")

    def __init__(self):
        self.ema = None
        self.fast = None
        self.n = 0

    def push(self, close):
        x = close * SCALE
        if self.ema is None:
            self.ema = x
            self.fast = x
        else:
            self.ema += _div_round(2 * (x - self.ema), EMA_SPAN + 1)
            self.fast += _div_round(2 * (x - self.fast), FAST_SPAN + 1)
        self.n += 1

    def dev_bps(self, close):
        """(close - EMA) / EMA in bps."""
        if self.ema is None or self.ema == 0:
            return 0
        return _div_round((close * SCALE - self.ema) * BPS, self.ema)

    def dip_bps(self, close):
        """(fast EMA - close) / fast EMA in bps: positive when under it."""
        if self.fast is None or self.fast == 0:
            return 0
        return _div_round((self.fast - close * SCALE) * BPS, self.fast)


series = {}
last_action = {}   # symbol -> seq of its last grid action
floor_lots = {}    # symbol -> [qty, entry_price, entry_seq]
pending_floor = {}  # client_id -> (symbol, seq)
peak_equity = 0
filled_trades = 0
halved = False
exited = False
base_done = False
counter = 0
last_floor_seq = -999


def _next_id(prefix):
    global counter
    counter += 1
    return f"{prefix}{counter}"


def _weight_bps(state, symbol):
    held = state.positions.get(symbol)
    if held is None or state.equity == 0:
        return 0
    return state.value(symbol, held.qty) * BPS // state.equity


def on_batch(state, batch):
    global peak_equity, filled_trades, halved, exited, last_floor_seq, base_done
    seq = batch["seq"]
    for f in batch["fills"]:
        if f["status"] == "filled":
            filled_trades += 1
        info = pending_floor.pop(f["client_id"], None)
        if info is not None and f["status"] == "filled" and f["side"] == "buy":
            floor_lots[info[0]] = [int(f["qty"]), int(f["price"]), info[1]]

    fresh = {}
    for bar in batch["bars"]:
        sym = bar["symbol"]
        s = series.get(sym)
        if s is None:
            s = series[sym] = Series()
        s.push(int(bar["c"]))
        fresh[sym] = int(bar["c"])

    if state.warming_up:
        return []

    if state.equity > peak_equity:
        peak_equity = state.equity
    dd_bps = (peak_equity - state.equity) * BPS // peak_equity if peak_equity else 0

    orders = []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])

    def sell(symbol, qty):
        if qty > 0:
            orders.append({"side": "sell", "client_id": _next_id("x"), "symbol": symbol,
                           "qty": qty, "max_slippage_bps": SELL_SLIPPAGE_BPS})

    # --- drawdown guard ----------------------------------------------------
    if dd_bps >= DD_EXIT_BPS and not exited:
        exited = True
        for sym in sorted(state.positions):
            sell(sym, state.positions[sym].qty)
        floor_lots.clear()
        return orders[:16]
    if dd_bps >= DD_HALVE_BPS and not halved:
        halved = True
        for sym in sorted(state.positions):
            sell(sym, state.positions[sym].qty // 2)
        return orders[:16]

    # --- base core on the first tradable batch ------------------------------
    if not base_done and not exited:
        base_done = True
        start = int(state.hello["capital"]["quote_units"])
        slice_units = start * BASE_BPS // BPS
        cash = state.cash
        for sym in sorted(fresh):
            amt = min(slice_units, cash, state.weight_room(sym))
            if amt >= min_notional:
                orders.append({"side": "buy", "client_id": _next_id("b"), "symbol": sym,
                               "notional_quote_units": amt, "max_slippage_bps": BUY_SLIPPAGE_BPS})
                cash -= amt
        return orders[:16]

    # --- floor-lot exits -----------------------------------------------------
    for sym in sorted(fresh):
        lot = floor_lots.get(sym)
        if lot is None:
            continue
        held = state.positions.get(sym)
        if held is None:
            floor_lots.pop(sym, None)
            continue
        close = fresh[sym]
        move = _div_round((close - lot[1]) * BPS, lot[1]) if lot[1] else 0
        if move >= FLOOR_TARGET_BPS or move <= -FLOOR_STOP_BPS or seq - lot[2] >= FLOOR_TIMEOUT_BARS:
            sell(sym, min(lot[0], held.qty))
            floor_lots.pop(sym, None)

    # --- grid ----------------------------------------------------------------
    if not exited and seq <= LAST_BUY_SEQ:
        cash = state.cash - FLOOR_RESERVE_UNITS
        if cash < 0:
            cash = 0
        spent = {}
        for sym in sorted(fresh):
            s = series[sym]
            if s.n < 40 or seq - last_action.get(sym, -999) < COOLDOWN_BARS:
                continue
            dev = s.dev_bps(fresh[sym])
            weight = _weight_bps(state, sym)
            if dev <= -BAND_BPS and weight < MAX_WEIGHT_BPS:
                want = state.equity * STEP_BPS // BPS
                amt = min(want, cash, state.weight_room(sym) - spent.get(sym, 0))
                if amt >= min_notional:
                    orders.append({"side": "buy", "client_id": _next_id("g"), "symbol": sym,
                                   "notional_quote_units": amt, "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    cash -= amt
                    spent[sym] = spent.get(sym, 0) + amt
                    last_action[sym] = seq
            elif dev >= BAND_BPS and weight > BASE_BPS:
                held = state.positions.get(sym)
                if held is not None and weight > 0:
                    qty = held.qty * STEP_BPS // weight
                    if qty > 0 and state.value(sym, qty) >= min_notional:
                        sell(sym, qty)
                        last_action[sym] = seq

    # --- activity floor --------------------------------------------------------
    if (not exited and seq >= FLOOR_START_SEQ and seq <= LAST_BUY_SEQ - FLOOR_TIMEOUT_BARS
            and seq - last_floor_seq >= FLOOR_EVERY_BARS):
        pace = FLOOR_PACE_TRADES * seq // WINDOW_BARS
        if filled_trades < pace:
            dip_floor = FLOOR_LATE_DIP_BPS if seq >= FLOOR_LATE_SEQ else FLOOR_DIP_BPS
            best_sym = None
            best_dip = dip_floor - 1
            for sym in sorted(fresh):
                if sym in floor_lots:
                    continue
                dip = series[sym].dip_bps(fresh[sym])
                if dip > best_dip:
                    best_dip = dip
                    best_sym = sym
            if best_sym is not None:
                amt = min(FLOOR_LOT_UNITS, state.cash, state.weight_room(best_sym))
                if amt >= min_notional:
                    cid = _next_id("f")
                    pending_floor[cid] = (best_sym, seq)
                    orders.append({"side": "buy", "client_id": cid, "symbol": best_sym,
                                   "notional_quote_units": amt, "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    last_floor_seq = seq

    return orders[:16]


makefun_bars.run(on_batch)
