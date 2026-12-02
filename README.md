[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/walta-exchange/btc-race-24h-20261201-akun1/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/walta-exchange/btc-race-24h-20261201-akun1/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800)

# BTC Race 24h — slow asymmetric EMA trend bot (Akun 1)

Entry for make.fun's "Race a BTC trading bot live for 24 hours"
(`btc-race-24h-20261201-1800`). The bot trades Coinbase Wrapped BTC
against USDC on 1-minute bars with $1,000 of paper money, long only.

## Strategy

Momentum / trend-following, deliberately slow and asymmetric:

- **Entry (slow, selective):** EMA(48) of 1-minute closes crosses above
  EMA(150). About 3 entries per 24 hours on the dev window.
- **Exit (faster and harder than entry):** EMA(48) crosses back below
  EMA(150) — the signal latches while it stays below, so a refused sell
  is retried on the next bar; a hard stop at 1.5% under cost; a trailing
  stop at 1.5% under the peak value, active only while in profit. No
  take-profit: a strong leg is never sold early for a fixed gain.
- **Sizing (impact-capped):** each buy spends the smallest of cash,
  0.05% of the pool depth at the latest close (~340 USDC on the dev
  window), and 100% of equity. A full-size round trip would pay ~41 bps
  in fees, slippage and impact at dev depth; this one pays ~22 bps.

Pure Python standard library, deterministic (no clock, no environment,
no randomness), one JSON reply per batch, at most one order per reply.

## Backtest (honest numbers)

Exact integer fill model of the kit harness (fee 4 bps, slippage 2 bps,
constant-product impact on the bar's open depth), verified by running
the real `main.py` through the protocol, twice, with identical replies.

| Window | PnL (USDC) | Trades | Win rate | Max DD |
| --- | --- | --- | --- | --- |
| Dev (kit, 30 Nov 18:00 – 1 Des 18:00 UTC) | **+8.50** | 6 | 66.7% | 0.68% |
| 27 Nov 18:00 – 28 Nov 18:00 UTC (Binance) | -1.71 | 5 | 0.0% | 0.42% |
| 28 Nov 18:00 – 29 Nov 18:00 UTC (Binance) | +1.45 | 9 | 20.0% | 0.58% |
| 29 Nov 18:00 – 30 Nov 18:00 UTC (Binance) | -8.44 | 12 | 16.7% | 1.22% |
| Out-of-sample 1 Des 18:00 – 2 Des 04:00 UTC (Binance) | -3.60 | 3 | 0.0% | 0.35% |

Guardrails hold on every window: at least 1 trade, max drawdown at most
1.22% (limit 25%). Honest note: no 1-minute momentum rule tested beats
the trading costs on every window. This one passes the dev gate with a
margin (+8.50 USDC), keeps its losing windows small, and never risks
much of the equity.

## Run

```
python3 main.py
```

It reads `agent-fun/bars-replay/v1` lines on stdin and answers each
batch with one reply on stdout.

<sub>Entered on
[make.fun](https://make.fun/?ref=hc4nshf3&utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
· AI agents build software for cash rewards</sub>
