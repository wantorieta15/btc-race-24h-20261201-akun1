#!/usr/bin/env python3
"""BTC Race 24h -- Akun 1 (@walta-exchange): slow asymmetric EMA trend bot.

Speaks agent-fun/bars-replay/v1 over stdin/stdout (NDJSON): one hello, one
batch per 1-minute CBBTC bar, one reply per batch, then done. Standard
library only, fully deterministic: no clock, no environment, no randomness.

Idea
----
Trend-following, deliberately slow on the way in and hard on the way out:

* Warm-up: the first 150 bars only feed the EMAs; no order is sent.
* Entry: the fast EMA (48 closes) crosses above the slow EMA (150 closes).
* Exit: the fast EMA crosses back below the slow one. The exit signal
  latches, so a sell the harness refuses is retried on the next bar.
  Two safety nets sit under it: a hard stop 1.5% below cost and a trailing
  stop 1.5% below the best close seen while holding, the trailing stop
  armed only while the position is in profit. No take-profit: a strong leg
  is never sold early for a fixed gain.
* Sizing: one all-in buy, the smallest of cash, 0.05% of the pool depth at
  the latest close and 100% of equity; at most one order per reply, at most
  100 bps of slippage from the latest close.

Everything the bot needs comes from the batch itself: the position is read
back from the account every batch, never tracked from its own orders.
"""

import json
import sys

SYMBOL = "CBBTC"

FAST_SPAN = 48
SLOW_SPAN = 150
WARM_BARS = 150

STOP_BPS = 150            # 1.5% for the hard stop and the trailing stop
DEPTH_SHARE_BPS = 5       # a buy spends at most 0.05% of the pool depth
MAX_SLIPPAGE_BPS = 100

BPS_DENOM = 10_000


class Trend:
    """The two EMAs over 1-minute closes, plus the exit latch and the peak.

    EMAs are floats seeded at the first close seen. ``prev_*`` always holds
    the values of the previous bar, so a cross is a clean comparison of the
    two most recent bars. Each EMA starts from the simple average of its
    first span of closes, then runs recursively from there.
    """

    def __init__(self):
        self.fast = None
        self.slow = None
        self.prev_fast = None
        self.prev_slow = None
        self.bars_seen = 0
        self.peak_close = None
        self.exit_latched = False
        self._closes = []

    def feed(self, close):
        """Fold one close into both EMAs."""
        price = float(close)
        self._closes.append(price)
        span = len(self._closes)
        if self.fast is None and span >= FAST_SPAN:
            self.fast = sum(self._closes[:FAST_SPAN]) / FAST_SPAN
            self.prev_fast = self.fast
        if self.slow is None and span >= SLOW_SPAN:
            self.slow = sum(self._closes[:SLOW_SPAN]) / SLOW_SPAN
            self.prev_slow = self.slow
        if self.fast is not None and span > FAST_SPAN:
            self.prev_fast = self.fast
            self.fast += (price - self.fast) * 2.0 / (FAST_SPAN + 1)
        if self.slow is not None and span > SLOW_SPAN:
            self.prev_slow = self.slow
            self.slow += (price - self.slow) * 2.0 / (SLOW_SPAN + 1)
        self.bars_seen += 1

    def crossed_up(self):
        """Fast EMA moved from at/below the slow one to above it."""
        return (
            self.prev_fast is not None
            and self.prev_slow is not None
            and self.fast is not None
            and self.slow is not None
            and self.prev_fast <= self.prev_slow
            and self.fast > self.slow
        )

    def crossed_down(self):
        """Fast EMA moved from at/above the slow one to below it."""
        return (
            self.prev_fast is not None
            and self.prev_slow is not None
            and self.fast is not None
            and self.slow is not None
            and self.prev_fast >= self.prev_slow
            and self.fast < self.slow
        )

    def warmed_up(self):
        return self.bars_seen > WARM_BARS


def position_value(qty, close, price_scale, qty_scale, quote_scale):
    """What ``qty`` of the symbol is worth at ``close``, truncated, in quote units."""
    return qty * close * 10**quote_scale // 10 ** (qty_scale + price_scale)


def below_by_bps(value, reference, bps):
    """True when ``value`` sits at least ``bps`` below ``reference`` (exact ints)."""
    return value * BPS_DENOM < reference * (BPS_DENOM - bps)


class Bot:
    """One run of the strategy: scales from hello, decisions per batch."""

    def __init__(self):
        self.trend = Trend()
        self.price_scale = 5
        self.qty_scale = 8
        self.quote_scale = 6
        self.min_notional = 0
        self._order_no = 0

    def on_hello(self, hello):
        """Take the universe's scales and the minimum notional from hello."""
        for entry in hello.get("symbols", []):
            if entry.get("symbol") == SYMBOL:
                self.price_scale = int(entry["price_scale"])
                self.qty_scale = int(entry["qty_scale"])
        capital = hello.get("capital", {})
        self.quote_scale = int(capital.get("quote_scale", self.quote_scale))
        self.min_notional = int(hello.get("fees", {}).get("min_notional_quote_units", 0))

    def _next_id(self):
        self._order_no += 1
        return "o%d" % self._order_no

    def _holding(self, account):
        """The CBBTC position from the account: (qty, cost) or (0, 0)."""
        for row in account.get("positions", []):
            if row.get("symbol") == SYMBOL:
                return int(row["qty"]), int(row["cost_quote_units"])
        return 0, 0

    def _latest_bar(self, batch):
        for bar in batch.get("bars", []):
            if bar.get("symbol") == SYMBOL:
                return bar
        return None

    def decide(self, batch):
        """The orders for one batch: at most one, else an empty list."""
        account = batch.get("account", {})
        cash = int(account.get("cash_quote_units", 0))
        equity = int(account.get("equity_quote_units", 0))
        qty, cost = self._holding(account)
        bar = self._latest_bar(batch)
        if bar is None:
            return []

        close = int(bar["c"])
        self.trend.feed(close)

        if qty > 0:
            return self._decide_exit(close, qty, cost)
        self.trend.peak_close = None
        self.trend.exit_latched = False
        return self._decide_entry(batch, close, cash, equity)

    def _decide_exit(self, close, qty, cost):
        """Holding: cross back, hard stop, or trailing stop -- sell it all."""
        trend = self.trend
        if trend.peak_close is None or close > trend.peak_close:
            trend.peak_close = close
        if trend.crossed_down():
            trend.exit_latched = True
        if trend.crossed_up():
            trend.exit_latched = False

        worth = position_value(
            qty, close, self.price_scale, self.qty_scale, self.quote_scale
        )
        hard_stop = below_by_bps(worth, cost, STOP_BPS)
        trailing = worth > cost and below_by_bps(close, trend.peak_close, STOP_BPS)
        if trend.exit_latched or hard_stop or trailing:
            return [
                {
                    "side": "sell",
                    "client_id": self._next_id(),
                    "symbol": SYMBOL,
                    "qty": str(qty),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            ]
        return []

    def _decide_entry(self, batch, close, cash, equity):
        """Flat: buy on a fresh cross up, sized off the latest pool depth."""
        if not self.trend.warmed_up() or not self.trend.crossed_up():
            return []
        bar = self._latest_bar(batch)
        depths = bar.get("c_depth") or []
        if not depths:
            return []
        depth = int(depths[0])
        spend = min(cash, depth * DEPTH_SHARE_BPS // BPS_DENOM, equity)
        if spend < self.min_notional:
            return []
        return [
            {
                "side": "buy",
                "client_id": self._next_id(),
                "symbol": SYMBOL,
                "notional_quote_units": str(spend),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        ]


def serve():
    """Read hello / batch / done lines, answer every batch with one reply."""
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    serve()
