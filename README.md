# Tokenized-stocks 24-hour race trading bot

[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/somanybaby/stocks-race-24h-20261202/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/somanybaby/stocks-race-24h-20261202/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)

Entry for the make.fun bounty [Race a tokenized stock trading bot live for 24 hours](https://make.fun/bounty/stocks-race-24h-20261202-0400).

## What it does

`main.py` is a long-only, deterministic trading bot for the
agent-fun/bars-replay/v1 protocol. It reads one JSON batch per minute
(hello, then batch messages carrying the closed 1-minute bars of NVDAX,
QQQX, SPYX and TSLAX, fills and account), and answers each batch with
orders. It starts with 1,000 USDC of paper money and trades the four
xStocks against the replay's next-open fills.

## Strategy

- **Volatility-scaled trend core.** Each asset runs the same state
  machine on its 85-bar return: go long when the return exceeds
  1.6 times the asset's trailing 1-minute volatility scaled to the
  window (floored at 80 bps, capped at 200), go flat when it falls
  below the matching exit band, hold the state in between. Assets in
  the long state share the equity equally, each capped at the 50%
  position limit; the bot walks toward its target in steps of at most
  $150 per bar and ignores gaps under $40, so weight shifts between
  assets do not churn fees.
- **Trailing brake and drawdown halt.** A long whose close falls more
  than its volatility-scaled trailing distance (80-320 bps) from the
  peak close since entry exits. If equity ever draws down 18% from
  its peak, new buys halt for the rest of the window.
- **Pullback buys.** While an asset's core is flat but not in a
  downtrend, a 15-bar dip deeper than its volatility-scaled trigger
  buys $60, sold when the 15-bar return recovers above +12 bps, after
  40 bars, or when the core turns down.
- **Trade insurance.** The race guardrail needs at least 20 filled
  trades. If fills are still short at bar 1000, the bot forces small
  $60 round trips on the strongest flat asset until the count is met.

No network, no wall clock, no randomness: two runs on the same bars
produce byte-identical replies. Python 3.13 standard library only.

## Local verification

Graded with the kit's `grade-local` on the frozen dev window before
submission; the bot clears the dev gate (net PnL above $0 after fees)
with a wide margin and stays profitable at doubled fees.
