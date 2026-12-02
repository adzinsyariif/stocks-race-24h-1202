"""stocks-race bot v5: regime-gated core + lot grid, bars-replay/v1.

Self-contained implementation of the agent-fun/bars-replay/v1 wire protocol
(newline JSON on stdin/stdout) plus the trading strategy. Standard library
only, deterministic: no clock, no environment, no randomness, no network.

Design (regime first, unlike an always-on core):
- The market regime is read off the slope of an equal-weight index EMA and
  has three states. UP (index slope strongly positive): a core long is held
  in symbols whose own trend also points up, plus grid lots. CHOP (index
  slope near zero): no core; grid lots harvest the oscillation around a
  slower EMA with symmetric buy/sell bands. DOWN (index slope negative):
  no core and almost no grid — only a single small lot on a deep dip that
  has already turned up, so the bot stands aside instead of bleeding into
  a downtrend or catching a falling knife.
- Every lot carries its own stop, time stop and trailing exit, so a lot
  bought in chop cannot ride a fresh downtrend to the end. The core exits
  on a confirmed trend break (wide buffer plus a streak, so shallow dips
  inside an uptrend do not shake it out) or a trailing profit lock.
- Sizes scale down as a symbol's realised deviation grows, and an equity
  drawdown guard halves then halts buying.
"""

import json
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
BPS = 10000

# Indicators
EMA_FAST_N = 150
EMA_SLOW_N = 240
IDX_N = 240
SLOPE_LOOK = 60
MIN_SEQ = 150
HIST = 320

# Regime thresholds (bps of index EMA slope over SLOPE_LOOK bars)
REGIME_UP_BPS = 10.0
REGIME_DOWN_BPS = -5.0
IDX_NO_BUY_BPS = -40.0
SYM_BREAK_BPS = -40.0
CORE_BREAK_BUF_BPS = 60.0

# Core position (fraction of equity)
CORE_W = 0.35
CORE_MIN = 0.10
CORE_MAX = 0.40
CORE_REF_DEV = 22.0
# No spike cap on core entry: the regime + streak gates already confirm the
# trend, and capping the entry deviation only delays the core past the move.
CORE_ENTRY_DEV_MAX = 1000.0
CORE_UP_STREAK = 5
CORE_SLOPE_MIN = 10.0
CORE_BREAK_STREAK = 20
CORE_HARD_BREAK_BPS = -60.0
MAX_HELD_W_FOR_CORE = 0.75

# Grid lots
LOT_W = 0.08
LOT_W_DOWN = 0.03
MAX_LOTS = 3
MAX_LOTS_CHOP = 2
MAX_LOTS_DOWN = 1
MAX_TOTAL_W = 0.45
BAND_MULT = 2.0
BAND_MIN = 20.0
BAND_MAX = 60.0
DOWN_LOT_DEPTH = 2.0
SYM_FREEFALL_BPS = -40.0
LOT_TP_BPS = 80.0
LOT_DEV_EXIT_MIN_RET = 20.0
LOT_MIN_MEAN_DEV = 12.0
LOT_SL_BPS = 90.0
LOT_MIN_HOLD = 12
LOT_TIME = 180
LOT_TRAIL_BPS = 35.0
LOT_TRAIL_ARM = 40.0
TURN_BARS = 5

# Whole-position exits
POS_TRAIL_ARM = 150.0
POS_TRAIL_BPS = 60.0

# Risk guards
COOLDOWN = 30
DD_HALVE = 0.06
DD_EXIT = 0.10
DD_COOLDOWN = 120
MAX_SLIP_BPS = 250
MIN_TRADE = 5_000_000

# Activity floor (late window, only if fills are scarce)
FLOOR_SEQ = 950
FLOOR_TRADES = 16
FLOOR_W = 0.04
FLOOR_DEV = 30.0
FLOOR_SL_BPS = 50.0
FLOOR_TIME = 120
FLOOR_IDX_MIN = -10.0


class Lot:
    __slots__ = ("qty", "price", "seq", "peak")

    def __init__(self, qty, price, seq):
        self.qty = qty
        self.price = price
        self.seq = seq
        self.peak = price


class SymState:
    __slots__ = (
        "ema_fast", "ema_slow", "slow_hist", "closes", "dev_hist",
        "lots", "core_qty", "last_trade_seq", "pending", "pos_peak_value",
        "up_streak", "break_streak",
    )

    def __init__(self):
        self.ema_fast = None
        self.ema_slow = None
        self.slow_hist = []
        self.closes = []
        self.dev_hist = []
        self.lots = []
        self.core_qty = 0
        self.last_trade_seq = -10**9
        self.pending = False
        self.pos_peak_value = 0
        self.up_streak = 0
        self.break_streak = 0


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.state = {sym: SymState() for sym in self.symbols}
        self.latest_close = {}
        self.first_close = {}
        self.idx_ema = None
        self.idx_hist = []
        self.peak_equity = int(hello["capital"]["quote_units"])
        self.dd_no_buy_until = -1
        self.next_id = 1
        self.filled = 0
        self.pending_kind = {}  # client_id -> (kind, symbol) kind in core/lot/floor/sell

    def value(self, symbol, qty, price):
        s = self.scales[symbol]
        return qty * price * 10**self.quote_scale // 10 ** (s["qty_scale"] + s["price_scale"])

    def qty_for_value(self, symbol, quote_units, price):
        s = self.scales[symbol]
        return quote_units * 10 ** (s["qty_scale"] + s["price_scale"]) // (price * 10**self.quote_scale)

    def cid(self):
        c = "o%d" % self.next_id
        self.next_id += 1
        return c

    def slope_bps(self, hist):
        if len(hist) <= SLOPE_LOOK or hist[-1 - SLOPE_LOOK] <= 0:
            return 0.0
        return (hist[-1] / hist[-1 - SLOPE_LOOK] - 1.0) * BPS

    def on_batch(self, batch):
        seq = batch["seq"]
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: p for p in account["positions"]}

        # Book fills into the lot ledger.
        for fill in batch.get("fills", []):
            kind_sym = self.pending_kind.pop(fill.get("client_id"), None)
            if kind_sym is not None:
                self.state[kind_sym[1]].pending = False
            if fill.get("status") != "filled":
                continue
            self.filled += 1
            sym = fill["symbol"]
            st = self.state.get(sym)
            if st is None:
                continue
            qty = int(fill["qty"])
            price = int(fill["price"])
            if fill["side"] == "buy":
                kind = kind_sym[0] if kind_sym else "lot"
                if kind == "core":
                    st.core_qty += qty
                else:
                    st.lots.append(Lot(qty, price, seq))
            else:
                # Sells consume lots first (FIFO), then core.
                left = qty
                while left > 0 and st.lots:
                    lot = st.lots[0]
                    take = min(left, lot.qty)
                    lot.qty -= take
                    left -= take
                    if lot.qty == 0:
                        st.lots.pop(0)
                if left > 0:
                    st.core_qty = max(0, st.core_qty - left)

        for bar in batch["bars"]:
            sym = bar["symbol"]
            close = int(bar["c"])
            self.latest_close[sym] = close
            if sym not in self.first_close:
                self.first_close[sym] = close
            st = self.state.get(sym)
            if st is None:
                continue
            if st.ema_fast is None:
                st.ema_fast = float(close)
                st.ema_slow = float(close)
            else:
                st.ema_fast += (close - st.ema_fast) * (2.0 / (EMA_FAST_N + 1))
                st.ema_slow += (close - st.ema_slow) * (2.0 / (EMA_SLOW_N + 1))
            st.slow_hist.append(st.ema_slow)
            if len(st.slow_hist) > HIST:
                st.slow_hist.pop(0)
            dev = abs(close / st.ema_fast - 1.0) * BPS
            st.dev_hist.append(dev)
            if len(st.dev_hist) > 240:
                st.dev_hist.pop(0)
            st.closes.append(close)
            if len(st.closes) > HIST:
                st.closes.pop(0)
            for lot in st.lots:
                if close > lot.peak:
                    lot.peak = close

        # Equal-weight index (normalised closes) and its slow EMA.
        if len(self.first_close) == len(self.symbols) and all(
            s in self.latest_close for s in self.symbols
        ):
            idx = sum(
                self.latest_close[s] / self.first_close[s] for s in self.symbols
            ) / len(self.symbols)
            if self.idx_ema is None:
                self.idx_ema = idx
            else:
                self.idx_ema += (idx - self.idx_ema) * (2.0 / (IDX_N + 1))
            self.idx_hist.append(self.idx_ema)
            if len(self.idx_hist) > HIST:
                self.idx_hist.pop(0)
        idx_slope = self.slope_bps(self.idx_hist)

        if equity > self.peak_equity:
            self.peak_equity = equity
        dd = 0.0
        if self.peak_equity > 0:
            dd = 1.0 - equity / self.peak_equity

        orders = []
        if seq < MIN_SEQ or seq < self.warmup_bars:
            return orders
        if dd > DD_EXIT and seq > self.dd_no_buy_until:
            self.dd_no_buy_until = seq + DD_COOLDOWN
        scale = 0.5 if dd > DD_HALVE else 1.0
        no_buy = seq <= self.dd_no_buy_until
        cash_left = cash
        floor_active = seq >= FLOOR_SEQ and self.filled < FLOOR_TRADES

        for sym in self.symbols:
            if len(orders) >= self.max_orders:
                break
            close = self.latest_close.get(sym)
            if close is None or close <= 0:
                continue
            st = self.state[sym]
            if st.ema_fast is None or st.ema_slow is None or st.pending:
                continue
            pos = positions.get(sym)
            held_qty = int(pos["qty"]) if pos else 0
            held_cost = int(pos["cost_quote_units"]) if pos else 0
            held_value = self.value(sym, held_qty, close) if held_qty else 0
            cur_w = held_value / equity if equity > 0 else 0.0

            dev_bps = (close / st.ema_fast - 1.0) * BPS
            sym_slope = self.slope_bps(st.slow_hist)
            regime_up = idx_slope > REGIME_UP_BPS
            regime_down = idx_slope < REGIME_DOWN_BPS
            trend_up = close > st.ema_slow and sym_slope > CORE_SLOPE_MIN and regime_up
            trend_break = (
                close < st.ema_slow * (1.0 - CORE_BREAK_BUF_BPS / BPS)
                or sym_slope < SYM_BREAK_BPS
                or regime_down
            )
            st.up_streak = st.up_streak + 1 if trend_up else 0
            st.break_streak = st.break_streak + 1 if trend_break else 0
            core_exit = (
                st.break_streak >= CORE_BREAK_STREAK
                or idx_slope < CORE_HARD_BREAK_BPS
            )
            # Adaptive grid band from recent mean absolute deviation.
            if st.dev_hist:
                band = BAND_MULT * (sum(st.dev_hist) / len(st.dev_hist))
            else:
                band = 40.0
            band = max(BAND_MIN, min(BAND_MAX, band))

            # Reconcile ledger with the account (flatten/rejects can drift it).
            ledger_qty = st.core_qty + sum(lot.qty for lot in st.lots)
            if ledger_qty != held_qty:
                if held_qty == 0:
                    st.core_qty = 0
                    st.lots = []
                elif ledger_qty > held_qty:
                    excess = ledger_qty - held_qty
                    while excess > 0 and st.lots:
                        lot = st.lots[-1]
                        take = min(excess, lot.qty)
                        lot.qty -= take
                        excess -= take
                        if lot.qty == 0:
                            st.lots.pop()
                    st.core_qty = max(0, st.core_qty - excess)
                else:
                    st.core_qty += held_qty - ledger_qty

            def send_sell(qty, kind="sell"):
                cid = self.cid()
                orders.append({
                    "side": "sell",
                    "client_id": cid,
                    "symbol": sym,
                    "qty": str(qty),
                    "max_slippage_bps": MAX_SLIP_BPS,
                })
                self.pending_kind[cid] = (kind, sym)
                st.pending = True
                st.last_trade_seq = seq

            def send_buy(spend, kind):
                nonlocal cash_left
                cid = self.cid()
                orders.append({
                    "side": "buy",
                    "client_id": cid,
                    "symbol": sym,
                    "notional_quote_units": str(spend),
                    "max_slippage_bps": MAX_SLIP_BPS,
                })
                self.pending_kind[cid] = (kind, sym)
                st.pending = True
                st.last_trade_seq = seq
                cash_left -= spend

            # Core exits: trend break or trailing profit lock. Lots are NOT
            # sold here; they live and die by their own per-lot rules below.
            if st.core_qty > 0 and held_qty > 0 and held_cost > 0:
                if held_value > st.pos_peak_value:
                    st.pos_peak_value = held_value
                pos_ret_bps = (held_value / held_cost - 1.0) * BPS
                peak_ret_bps = (st.pos_peak_value / held_cost - 1.0) * BPS
                trail_exit = (
                    peak_ret_bps > POS_TRAIL_ARM
                    and (peak_ret_bps - pos_ret_bps) > POS_TRAIL_BPS
                )
                if core_exit or trail_exit:
                    send_sell(min(st.core_qty, held_qty))
                    st.pos_peak_value = 0
                    continue
            elif held_qty == 0:
                st.pos_peak_value = 0

            # Per-lot exits (oldest lot first, one action per symbol per bar).
            if st.lots and held_qty > 0:
                lot = st.lots[0]
                lot_ret = (close / lot.price - 1.0) * BPS
                lot_peak_ret = (lot.peak / lot.price - 1.0) * BPS
                lot_trail = (
                    lot_peak_ret > LOT_TRAIL_ARM
                    and (lot_peak_ret - lot_ret) > LOT_TRAIL_BPS
                )
                held_bars = seq - lot.seq
                dev_exit = dev_bps > band and lot_ret > LOT_DEV_EXIT_MIN_RET
                if (
                    lot_ret < -LOT_SL_BPS
                    or held_bars >= LOT_TIME
                    or (held_bars >= LOT_MIN_HOLD and (lot_ret > LOT_TP_BPS or dev_exit or lot_trail))
                ):
                    send_sell(min(lot.qty, held_qty))
                    continue

            if seq - st.last_trade_seq < COOLDOWN or no_buy:
                continue
            if idx_slope < IDX_NO_BUY_BPS:
                continue

            turned_up = (
                len(st.closes) > TURN_BARS and close > st.closes[-1 - TURN_BARS]
            )

            # Core entry: only in a confirmed up trend, and not chasing a spike.
            total_held_value = sum(
                self.value(s2, int(positions[s2]["qty"]), self.latest_close[s2])
                for s2 in positions
                if s2 in self.latest_close
            )
            if (
                trend_up
                and st.up_streak >= CORE_UP_STREAK
                and st.core_qty == 0
                and dev_bps <= CORE_ENTRY_DEV_MAX
                and total_held_value <= MAX_HELD_W_FOR_CORE * equity
            ):
                mean_dev = sum(st.dev_hist) / len(st.dev_hist) if st.dev_hist else CORE_REF_DEV
                core_w = max(CORE_MIN, min(CORE_MAX, CORE_W * CORE_REF_DEV / max(mean_dev, 8.0)))
                spend = int(core_w * scale * equity)
                spend = min(spend, cash_left)
                if spend >= max(self.min_notional, MIN_TRADE):
                    send_buy(spend, "core")
                    continue

            # Grid lot entry.
            if regime_down:
                max_lots = MAX_LOTS_DOWN
                lot_w = LOT_W_DOWN
                depth = DOWN_LOT_DEPTH
            elif regime_up:
                max_lots = MAX_LOTS
                lot_w = LOT_W
                depth = 1.0
            else:
                max_lots = MAX_LOTS_CHOP
                lot_w = LOT_W
                depth = 1.0
            mean_dev = sum(st.dev_hist) / len(st.dev_hist) if st.dev_hist else 0.0
            if len(st.lots) < max_lots and dev_bps < -band * depth * (len(st.lots) + 1):
                if mean_dev < LOT_MIN_MEAN_DEV:
                    pass
                elif regime_down and not turned_up:
                    pass
                elif sym_slope < SYM_FREEFALL_BPS and not (turned_up and dev_bps < -2.0 * band):
                    pass
                elif cur_w + lot_w <= MAX_TOTAL_W:
                    spend = int(lot_w * scale * equity)
                    spend = min(spend, cash_left)
                    if spend >= max(self.min_notional, MIN_TRADE):
                        send_buy(spend, "lot")
                        continue

            # Activity floor: small confirmed dip scalps late in the window.
            if (
                floor_active
                and not regime_down
                and not st.lots
                and dev_bps < -FLOOR_DEV
                and turned_up
                and idx_slope > FLOOR_IDX_MIN
            ):
                spend = int(FLOOR_W * equity)
                spend = min(spend, cash_left)
                if spend >= max(self.min_notional, MIN_TRADE):
                    send_buy(spend, "floor")
                    continue
        return orders


def main():
    src = sys.stdin.buffer
    out = sys.stdout
    bot = None
    while True:
        raw = src.readline(1_048_577)
        if not raw:
            return
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                return
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                return
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":"), ensure_ascii=False) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
