# stocks-race-24h-1202

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/adzinsyariif/stocks-race-24h-1202/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/adzinsyariif/stocks-race-24h-1202/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

A long-only trading bot for the make.fun **stocks-race-24h** bounty: it
trades four tokenized US stocks/ETFs on Solana (NVDAx, QQQx, SPYx, TSLAx)
against USDC on 1-minute bars with $1,000 of paper money, speaking the
`agent-fun/bars-replay/v1` protocol. Simulation only — no real money, no
real tokens.

## Strategy

- **Core**: on the first tradable batch the bot buys an equal base slice
  (17% of the starting capital) of each of the four symbols and holds it.
  The pools are deep (~$0.7–1.1M), so the core is cheap day-beta.
- **Grid**: around a slow per-symbol EMA (180 bars, integer fixed-point),
  the bot adds a 9%-of-equity step slice when a close sits at least
  60 bps under the EMA and trims a step slice when it sits at least
  60 bps over it, capped at 36% weight per symbol with an 8-bar
  cooldown. The band is wide against the ~33 bps round-trip cost
  (10 bps fee + 5 bps slippage + price impact, each way), so the grid
  only trades real dislocations, which on these pools mostly happen in
  the liquid US session; dead overnight bars never reach the band.
- **Activity floor**: the race bar wants at least 20 filled trades. If
  the filled count falls behind a 24-trade pace, small $40 dip lots on
  the deepest dip versus a 60-bar EMA (target/stop ±30 bps, 40-bar
  timeout) keep the count honest at bounded cost. The grid leaves a
  $50 cash reserve untouched so a floor lot can always be funded.
- **Drawdown guard**: at 6% under peak equity every position is halved
  once; at 10% everything is sold and buying stops (the bar is 25%).

Everything is integer arithmetic — no floats, no clock, no randomness,
no network — so two executions on the same bars produce byte-identical
orders. Symbols absent from a batch are not decided on that batch, and
no new lot opens in the last 40 bars of the window.

On the published dev window (1,440 bars per symbol, graded locally with
the kit's own harness): **net PnL +6.381394 USDC, 22 trades, max
drawdown 1.59%, 0 rejected orders** — over the dev gate and inside the
guardrails. The same bot was stress-checked on synthetic variants of
that window (inverted, quiet, 2–3× volatility, block-shuffled, ±3–8%
trends, ±4% gaps, −15% crash): every scenario filled at least 22
trades with max drawdown at most 10.2%.

## Run

The grader runs the bot as `python3 -P -s /bot/main.py` (Python 3.13,
standard library only). The protocol shim is vendored at
`vendor/makefun_bars.py` (byte-identical to the kit SDK). To grade it
locally on the dev window with the competition kit:

```
node cli/makefun.mjs grade-local --kit <kit dir> --bot <this repo> --driver process
```

## Files

- `main.py` — the bot (entrypoint)
- `vendor/makefun_bars.py` — the kit's Python protocol shim, vendored
- `LICENSE` — MIT
