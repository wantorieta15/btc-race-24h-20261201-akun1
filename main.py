"""BTC race 24h bot — slow asymmetric EMA trend-follower (Akun 1).

Speaks agent-fun/bars-replay/v1: one JSON line per minute bar on stdin,
one reply per batch on stdout. Pure Python standard library, deterministic:
no clock, no environment, no randomness.

Strategy (momentum / trend-following, long only, one position):
  * Entry is SLOW and selective: EMA(48) of 1-minute closes crosses above
    EMA(150). Each EMA seeds as the mean of its first span of closes, then
    moves 2 / (span + 1) of the way to each new close (float64, like the
    kit baselines, so reruns agree byte for byte).
  * Exit is ASYMMETRIC — faster and harder than entry:
      - EMA(48) crosses back below EMA(150) (the cross-down latches while
        EMA(48) stays below, so a sell the market refuses is retried on
        the next bar instead of being lost with the cross);
      - a hard stop: the position worth 1.5% under its cost;
      - a trailing stop: once in profit, the position worth 1.5% under
        its peak value since entry (never active while under water, so a
        dip right after entry cannot stop the trade out early).
    Winners ride the whole EMA leg; losers are cut at -1.5% or on the
    cross back. There is no take-profit: a strong leg is never sold
    early for a fixed gain.
  * Sizing is impact-capped: a buy spends min(cash, 0.05% of the pool
    depth at the latest close, 100% of equity). On the dev window the
    depth is ~680k USDC, so a buy is ~340 USDC and its own price impact
    is ~5 bps instead of ~15 bps at full size; a full-size round trip
    would pay ~41 bps in fees, slippage and impact, this one ~22 bps.
    Cash left over simply stays in cash.
  * Every order caps slippage at 100 bps past the close it was decided
    on. At most one order per reply. Client ids are o1, o2, ... .
  * Warm-up batches (hello.warmup_bars) still feed the EMAs but never
    get an order. A batch with no CBBTC bar steps nothing and gets an
    empty reply. Position, cost and peak are read back from the account
    of every batch, so a rejected sell heals itself on the next bar.

Backtest (exact integer fill model of the kit harness, fee 4 bps,
slippage 2 bps, constant-product impact on the bar's open depth):
  dev window (kit, 30 Nov 18:00 - 1 Des 18:00 UTC): PnL +8.50 USDC,
    6 trades, 3 round trips, 66.7% win, max drawdown 0.68%.
  27 Nov window (Binance): -1.71 USDC, 5 trades, max DD 0.42%.
  28 Nov window (Binance): +1.45 USDC, 9 trades, max DD 0.58%.
  29 Nov window (Binance): -8.44 USDC, 12 trades, max DD 1.22%.
  1 Des 18:00 - 2 Des 04:00 UTC out-of-sample (Binance): -3.60 USDC,
    3 trades, max DD 0.35%.
  Guardrails: >= 1 trade every window, max drawdown <= 1.22% everywhere
  (limit 25%). Honest note: no 1-minute momentum rule tested beats the
  costs on every window; this one is positive on the dev window with a
  margin, keeps losses small where it loses, and never risks much.
"""

import json
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
BPS = 10000
SYMBOL = "CBBTC"

FAST_SPAN = 48
SLOW_SPAN = 150
# Buy at most 5 / 10000 of the pool depth at the latest close (0.05%).
SIZE_NUM = 5
SIZE_DEN = 10000
MAX_SLIPPAGE_BPS = 100
STOP_BPS = 150
TRAIL_BPS = 150


class Ema(object):
    """One EMA over integer closes, seeded as the mean of its first span."""

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def step(self, close):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (close - self.value)
            return
        self.warm.append(close)
        if len(self.warm) == self.span:
            self.value = sum(self.warm) / len(self.warm)


class Bot(object):
    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.warmup_bars = hello.get("warmup_bars", 0) or 0
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.qty = 0
        self.cost = 0
        self.peak_value = 0
        self.fast = Ema(FAST_SPAN)
        self.slow = Ema(SLOW_SPAN)
        self.gap_prev = None
        self.gap_now = None
        # Cross-down latch: set on EMA(48) crossing under EMA(150), held
        # while it stays under, so a refused sell is retried next bar.
        self.down = False
        self._next_id = 1
        scales = {s["symbol"]: s for s in hello["symbols"]}
        sym = scales[SYMBOL]
        self.price_scale = sym["price_scale"]
        self.qty_scale = sym["qty_scale"]
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]

    def value(self, qty, price):
        return (qty * price * 10 ** self.quote_scale
                // 10 ** (self.qty_scale + self.price_scale))

    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    def client_id(self):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return cid

    def apply_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.qty = 0
        self.cost = 0
        for p in account["positions"]:
            if p["symbol"] == SYMBOL:
                self.qty = int(p["qty"])
                self.cost = int(p["cost_quote_units"])
        if self.qty == 0:
            self.peak_value = 0

    def on_batch(self, batch):
        self.seq = batch["seq"]
        self.apply_account(batch["account"])
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
        if bar is None:
            return []
        close = int(bar["c"])
        self.fast.step(close)
        self.slow.step(close)
        self.gap_prev = self.gap_now
        if self.fast.value is not None and self.slow.value is not None:
            self.gap_now = self.fast.value - self.slow.value
        else:
            self.gap_now = None
        if self.gap_now is None or self.gap_prev is None:
            return []
        if self.gap_now < 0:
            self.down = True
        elif self.gap_now >= 0:
            self.down = False
        if self.warming_up():
            return []
        if self.qty > 0:
            value = self.value(self.qty, close)
            if value > self.peak_value:
                self.peak_value = value
            cross_down = self.gap_now < 0 and self.gap_prev >= 0
            stop = value * BPS <= self.cost * (BPS - STOP_BPS)
            trail = (value > self.cost
                     and value * BPS <= self.peak_value * (BPS - TRAIL_BPS))
            if cross_down or self.down or stop or trail:
                return [{"side": "sell", "symbol": SYMBOL,
                         "qty": str(self.qty),
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []
        # Flat: enter only on the slow cross up.
        cross_up = self.gap_now > 0 and self.gap_prev <= 0
        if not cross_up:
            return []
        depth = int(bar["c_depth"][0])
        by_depth = depth * SIZE_NUM // SIZE_DEN
        by_weight = self.max_weight_bps * self.equity // BPS
        notional = by_depth
        if notional > by_weight:
            notional = by_weight
        if notional > self.cash:
            notional = self.cash
        if notional < self.min_notional:
            return []
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": str(notional),
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            for o in orders:
                o["client_id"] = bot.client_id()
            reply = json.dumps({"type": "reply", "seq": msg["seq"],
                                "orders": orders},
                               separators=(",", ":"), ensure_ascii=False)
            out.write(reply + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type %r" % (kind,))
    raise SystemExit("input ended before done")


if __name__ == "__main__":
    main()
