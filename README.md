# stocks-race-24h-1202

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/adzinsyariif/stocks-race-24h-1202/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/adzinsyariif/stocks-race-24h-1202/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

A long-only trading bot for the make.fun **stocks-race-24h** bounty: it
trades four tokenized US stocks/ETFs on Solana (NVDAx, QQQx, SPYx, TSLAx)
against USDC on 1-minute bars with $1,000 of paper money, speaking the
`agent-fun/bars-replay/v1` protocol. Simulation only — no real money, no
real tokens.

## Strategy (v2, regime-aware)

The dev window splits into an up-trending first half and a
down/choppy second half, so the bot trades by market regime, read from
the slope of a 240-bar EMA of an equal-weight index:

- **UP** (slope > +10 bps): a volatility-scaled core long (max 40%) only
  in symbols whose own trend is also up, plus grid lots.
- **CHOP** (−5..+10 bps): no core; symmetric grid lots against a
  150-bar EMA with an adaptive band.
- **DOWN** (< −5 bps): no core; at most one small lot (3%) on a deep
  dip (2× band) that has already turned up — stand aside in a falling
  tape instead of catching knives.

Every lot carries a +80 bps take-profit, a −90 bps stop, a 180-bar
time stop and trailing exits; the core exits on a confirmed trend
break or a trailing lock. Lots are ledgered from fills (FIFO), an
equity drawdown guard caps damage, and a late-window activity floor
keeps the filled-trade count honest. Standard library only — no
network, no clock, no randomness — so two executions on the same bars
produce byte-identical orders.

On the published dev window (1,440 bars per symbol, graded locally
with the kit's own harness): **net PnL +8.659 USDC, 23 trades, max
drawdown 0.53%, 0 rejected orders**; at double fees still +4.644
USDC. Split-half standalone (each half run fresh from $1,000):
first half +8.036 USDC, second half +0.855 USDC — profitable in both
regimes, over the dev gate and inside the guardrails.

## Run

The grader runs the bot as `python3 -P -s /bot/main.py` (Python 3.13,
standard library only); the protocol is implemented directly in
`main.py`. To grade it locally on the dev window with the
competition kit:

```
node cli/makefun.mjs grade-local --kit <kit dir> --bot <this repo> --driver process
```

## Files

- `main.py` — the bot (entrypoint, protocol included)
- `LICENSE` — MIT
