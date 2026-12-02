import json
import math
import sys

# Multi-asset trend bot for the tokenized-stocks 1-minute replay
# (agent-fun/bars-replay/v1): NVDAX, QQQX, SPYX, TSLAX against USDC.
# Long only, fully deterministic: decisions depend only on bar closes and
# the account state the harness reports. No clock, no randomness, no I/O
# beyond stdin/stdout.
#
# Each asset runs the same trend state machine on its 85-bar return, with
# entry/exit/trailing thresholds scaled by its own trailing 1-minute
# volatility (so quiet ETFs need smaller moves than NVDA to trigger, but
# never below a floor that keeps round trips ahead of the ~30-40 bps
# round-trip cost). Assets in the long state share the equity equally,
# each capped at the 50% position limit, and the bot walks toward the
# target in bounded steps with a deadband so small weight shifts do not
# churn fees. A trailing brake exits a long whose close falls too far
# from its peak since entry, an 18% equity drawdown halts new buys, and
# small pullback buys run while an asset's core is flat but not in a
# downtrend. A trade-insurance module guarantees the 20-trade guardrail:
# if fills are still short late in the window it forces small round
# trips on the strongest flat asset.

CORE_LEN = 85        # bars in the core trend return
VOL_WIN = 240        # bars of 1-minute returns in the volatility estimate
VOL_MIN_N = 20       # minimum returns before the estimate is used
K_ENTER = 1.6        # enter long when core return > K_ENTER * vol * sqrt(CORE_LEN)
ENTER_MIN = 80.0     # ...but never below this many bps
ENTER_MAX = 200.0    # ...and never above this
K_EXIT = 0.7         # exit when core return < -K_EXIT * vol * sqrt(CORE_LEN)
EXIT_MIN = 35.0
EXIT_MAX = 140.0
K_TRAIL = 1.8        # trailing brake distance in the same vol units
TRAIL_MIN = 80.0
TRAIL_MAX = 320.0
STEP_USDC = 150.0    # max position change per bar per asset
DEADBAND = 40.0      # ignore target gaps smaller than this (USDC)
MAX_WEIGHT = 0.5     # per-position cap as a share of equity
BRAKE_DD = 0.18      # halt new buys if equity draws down this far from peak
DIP_LEN = 15         # bars in the pullback return
K_DIP = 3.0          # pullback trigger in vol units of DIP_LEN
DIP_MIN = 35.0
DIP_MAX = 100.0
DIP_GUARD = 50.0     # buy pullbacks only while core return is above -this
DIP_SIZE = 60.0      # pullback buy size in USDC
DIP_EXIT = 12.0      # sell the pullback when its return recovers above this
DIP_HOLD = 40        # ...or after this many bars
INS_BAR = 1000       # if fills < 20 at this bar index, force round trips
INS_SIZE = 60.0      # forced-trade size in USDC
INS_EXIT = 15.0      # sell the forced trade when its 5-bar return beats this
INS_HOLD = 120       # ...or this many bars after INS_BAR
SLIP_BPS = 1000      # max_slippage_bps on ordinary orders
INS_SLIP_BPS = 2000  # max_slippage_bps on forced trades


def bps_ret(closes, n):
    if len(closes) <= n:
        return None
    return (closes[-1] / closes[-1 - n] - 1.0) * 10000.0


def trailing_vol(closes):
    """Population stdev of the last up-to-VOL_WIN 1-bar returns (bps)."""
    i = len(closes) - 1
    if i < 1:
        return None
    lo = max(1, i - (VOL_WIN - 1))
    seg = [(closes[k] / closes[k - 1] - 1.0) * 10000.0 for k in range(lo, i + 1)]
    if len(seg) < VOL_MIN_N:
        return None
    mean = sum(seg) / len(seg)
    var = sum((x - mean) ** 2 for x in seg) / len(seg)
    return math.sqrt(var)


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class Bot:
    def __init__(self):
        self.symbols = []          # universe order from hello
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.first_close_ms = 0
        self.warmup = 0
        self.closes = {}           # symbol -> [close, ...] in arrival order
        self.last_close = {}       # symbol -> latest close seen
        self.batches = 0
        self.long = {}
        self.peak_close = {}
        self.dip_at = {}
        self.peak_equity = 0.0
        self.halted = False
        self.ins_at = None
        self.ins_sym = None
        self.filled = 0
        self.order_no = 0

    def on_hello(self, msg):
        for item in msg.get("symbols") or []:
            sym = item.get("symbol")
            if not sym:
                continue
            self.symbols.append(sym)
            self.price_scale[sym] = int(item.get("price_scale", 7))
            self.qty_scale[sym] = int(item.get("qty_scale", 8))
            self.closes[sym] = []
            self.long[sym] = False
            self.peak_close[sym] = 0.0
            self.dip_at[sym] = None
        capital = msg.get("capital") or {}
        self.quote_scale = int(capital.get("quote_scale", self.quote_scale))
        self.first_close_ms = int(msg.get("first_close_ms", 0) or 0)
        self.warmup = int(msg.get("warmup_bars", 0) or 0)

    def price(self, sym, raw):
        return int(raw) / (10 ** self.price_scale[sym])

    def quote(self, raw):
        return int(raw) / (10 ** self.quote_scale)

    def next_id(self, seq):
        self.order_no += 1
        return "o%d-%d" % (seq, self.order_no)

    def buy_order(self, seq, sym, spend_usdc, slip_bps):
        units = int(spend_usdc * (10 ** self.quote_scale))
        return {
            "side": "buy",
            "client_id": self.next_id(seq),
            "symbol": sym,
            "notional_quote_units": str(units),
            "max_slippage_bps": slip_bps,
        }

    def sell_order(self, seq, sym, qty_units, slip_bps):
        return {
            "side": "sell",
            "client_id": self.next_id(seq),
            "symbol": sym,
            "qty": str(int(qty_units)),
            "max_slippage_bps": slip_bps,
        }

    def sell_value_order(self, seq, sym, sell_value, qty_units, pos_value):
        """Sell roughly sell_value USDC of sym; empty the position when the
        remainder would be dust. Returns an order dict or None."""
        if qty_units <= 0 or pos_value <= 0:
            return None
        close = self.last_close[sym]
        if pos_value - sell_value < 1.5:
            return self.sell_order(seq, sym, qty_units, SLIP_BPS)
        units = int(sell_value / close * (10 ** self.qty_scale[sym]))
        if units <= 0:
            return None
        if units > qty_units:
            units = qty_units
        return self.sell_order(seq, sym, units, SLIP_BPS)

    def decide(self, seq, bar_index, present, cash, qty_units, equity):
        orders = []
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity > 0 and equity < self.peak_equity * (1.0 - BRAKE_DD):
            self.halted = True
        pos_value = {}
        for sym in self.symbols:
            close = self.last_close.get(sym, 0.0)
            pos_value[sym] = qty_units[sym] / (10 ** self.qty_scale[sym]) * close
        core_ret = {}
        for sym in self.symbols:
            closes = self.closes[sym]
            cr = bps_ret(closes, CORE_LEN)
            core_ret[sym] = cr
            if cr is None or sym not in present:
                continue
            vol = trailing_vol(closes)
            if vol is None:
                continue
            scale = vol * math.sqrt(CORE_LEN)
            enter = clamp(K_ENTER * scale, ENTER_MIN, ENTER_MAX)
            exit_ = clamp(K_EXIT * scale, EXIT_MIN, EXIT_MAX)
            if cr > enter:
                self.long[sym] = True
            elif cr < -exit_:
                self.long[sym] = False
            close = closes[-1]
            if self.long[sym]:
                if close > self.peak_close[sym]:
                    self.peak_close[sym] = close
                trail = clamp(K_TRAIL * scale, TRAIL_MIN, TRAIL_MAX)
                if (close / self.peak_close[sym] - 1.0) * 10000.0 < -trail:
                    self.long[sym] = False
                    self.peak_close[sym] = 0.0
            else:
                self.peak_close[sym] = 0.0
        longs = [s for s in self.symbols if self.long[s] and core_ret[s] is not None]
        target = {s: 0.0 for s in self.symbols}
        if longs and not self.halted:
            weight = min(MAX_WEIGHT, 1.0 / len(longs))
            for sym in longs:
                target[sym] = equity * weight
        cash_left = cash
        for sym in self.symbols:
            if core_ret[sym] is None or sym not in present:
                continue
            diff = target[sym] - pos_value[sym]
            if diff > DEADBAND:
                room = MAX_WEIGHT * equity - pos_value[sym]
                spend = min(diff, STEP_USDC, cash_left, room)
                if spend >= 1.0:
                    orders.append(self.buy_order(seq, sym, spend, SLIP_BPS))
                    cash_left -= spend
            elif diff < -DEADBAND:
                order = self.sell_value_order(seq, sym, min(-diff, STEP_USDC),
                                              qty_units[sym], pos_value[sym])
                if order is not None:
                    orders.append(order)
        if orders or self.halted:
            return orders
        for sym in self.symbols:
            if core_ret[sym] is None or sym not in present or self.long[sym]:
                continue
            dip_ret = bps_ret(self.closes[sym], DIP_LEN)
            if self.dip_at[sym] is not None and qty_units[sym] > 0:
                held = bar_index - self.dip_at[sym]
                if ((dip_ret is not None and dip_ret > DIP_EXIT)
                        or held >= DIP_HOLD or core_ret[sym] < -DIP_GUARD):
                    self.dip_at[sym] = None
                    orders.append(self.sell_order(seq, sym, qty_units[sym], SLIP_BPS))
                return orders
            if qty_units[sym] == 0 and dip_ret is not None:
                vol = trailing_vol(self.closes[sym]) or 0.0
                trig = clamp(K_DIP * vol * math.sqrt(DIP_LEN), DIP_MIN, DIP_MAX)
                if dip_ret < -trig and core_ret[sym] > -DIP_GUARD:
                    spend = min(DIP_SIZE, cash_left, MAX_WEIGHT * equity)
                    if spend >= 1.0:
                        self.dip_at[sym] = bar_index
                        orders.append(self.buy_order(seq, sym, spend, SLIP_BPS))
                        return orders
        if self.filled < 20 and INS_BAR <= bar_index < 1420:
            if self.ins_at is not None and qty_units[self.ins_sym] > 0:
                ret5 = bps_ret(self.closes[self.ins_sym], 5)
                if (ret5 is not None and ret5 > INS_EXIT) or bar_index >= INS_BAR + INS_HOLD:
                    orders.append(self.sell_order(seq, self.ins_sym,
                                                  qty_units[self.ins_sym], INS_SLIP_BPS))
                    self.ins_at = None
                    self.ins_sym = None
                return orders
            if self.ins_at is None:
                best = None
                best_ret = None
                for sym in self.symbols:
                    if qty_units[sym] > 0 or sym not in present:
                        continue
                    ret30 = bps_ret(self.closes[sym], 30)
                    if ret30 is not None and (best_ret is None or ret30 > best_ret):
                        best = sym
                        best_ret = ret30
                if best is not None and (best_ret >= 0.0 or bar_index >= 1300):
                    spend = min(INS_SIZE, cash_left)
                    if spend >= 1.0:
                        self.ins_at = bar_index
                        self.ins_sym = best
                        orders.append(self.buy_order(seq, best, spend, INS_SLIP_BPS))
        return orders


    def on_batch(self, msg):
        seq = int(msg.get("seq", 0))
        self.batches += 1
        for fill in msg.get("fills") or []:
            if fill.get("status") == "filled":
                self.filled += 1
        account = msg.get("account") or {}
        cash = self.quote(account.get("cash_quote_units", "0"))
        equity = self.quote(account.get("equity_quote_units", "0"))
        qty_units = {sym: 0 for sym in self.symbols}
        for pos in account.get("positions") or []:
            sym = pos.get("symbol")
            if sym in qty_units:
                qty_units[sym] = int(pos.get("qty", "0"))
        present = set()
        for item in msg.get("bars") or []:
            sym = item.get("symbol")
            if sym not in self.closes:
                continue
            close = self.price(sym, item.get("c", "0"))
            self.closes[sym].append(close)
            self.last_close[sym] = close
            present.add(sym)
        orders = []
        if present:
            bar_t = int(msg.get("t", 0) or 0)
            if self.first_close_ms and bar_t:
                bar_index = (bar_t - self.first_close_ms) // 60000
            else:
                bar_index = self.batches - self.warmup - 1
            if self.batches > self.warmup and 0 <= bar_index <= 1438:
                orders = self.decide(seq, bar_index, present, cash, qty_units, equity)
        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
