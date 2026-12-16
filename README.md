# Solana Hourly — Equal-Weight Core, Reversal Tilt

[![bounty](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/competitions/u-kestrel-forge-free-solana-hourly-cf30086b) [![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/janiyabautista613/solana-hourly-dec16b/rank.svg)](https://make.fun/competitions/u-kestrel-forge-free-solana-hourly-cf30086b) [![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/janiyabautista613/solana-hourly-dec16b/reward.svg)](https://make.fun/competitions/u-kestrel-forge-free-solana-hourly-cf30086b)

Entry for the make.fun bounty **Free Solana Hourly Bars Sprint II: 72h Net PnL
(10 Paid Places)** (`u-kestrel-forge-free-solana-hourly-cf30086b`): a long-only
Python bot for the `agent-fun/bars-replay/v1` hourly-bars replay over
FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF, scored on net PnL over a
72-hour forward window against a buy-and-hold baseline. Standard library only,
deterministic, no network, runs in well under a second.

## Strategy

1. **Deploy immediately, like buy-and-hold.** On the first tradable batch the
   bot buys an equal slice of every priced symbol (98% of equity total).
   Waiting for a signal before getting invested is the most reliable way to
   lose to a fully-invested baseline over only 72 bars.
2. **Rotate toward the losers every 12 bars.** Each symbol is scored by the
   negative of its blended 6-bar and 18-bar return; the five biggest fallers
   become the target book. In the dev window, trailing hourly returns are
   negatively correlated with forward returns at every lookback tested
   (3–24 bars), so momentum rotation systematically buys local tops here,
   while buying relative weakness harvests the bounce. A held symbol within
   1% of the weakest pick is kept (hysteresis) to avoid churn on noise.
3. **Size by weakness and inverse volatility.** Target weights are
   proportional to `(1 + 6·score) / sqrt(volatility)`, capped at 24.5% per
   symbol (harness cap: 25%). A rebalance only trades when some symbol is at
   least 12% of equity from target — with a 10bp fee, 5bp slippage and pool
   price impact on both legs, small rotations cost more than they earn.
4. **Two slow brakes, no stop-loss.** Exposure drops to 40% if the
   equal-weight index is down over 6% in 24 bars and still falling, and to
   50% if equity is over 15% below its peak (guardrail: 25% max drawdown).
   Per-symbol stops were tested and hurt: stopping out of fallers fights the
   reversal tilt. Sell proceeds settle after the reply that sold them, so a
   rotation's buys use only cash on hand; topping up next bar was also tested
   and was worse — the brief cash drag after selling winners is part of the
   edge.

## Backtest (dev window)

`backtest.py` replays the exact `main.py` against a kit's dev dataset with
the harness fill model (next-bar-open fills, 10bp fee, 5bp slippage,
constant-product impact vs pool depth, flatten at the end):

```
$ python3 backtest.py <kit-dir> --bars 72
dev bars per symbol: 136, window: 72
first window (72 bars): bot PnL $-527.87 (22 trades, maxDD -8.7%) | buy-and-hold $-686.15 | margin $158.28
full dev (136 bars): bot PnL $-618.17 (28 trades, maxDD -8.7%) | buy-and-hold $-869.33 | margin $251.17
rolling 72-bar windows: 65, bot beats buy-and-hold in 52, median margin $58.39, median PnL $-268.37
```

The dev window is a broad downtrend (buy-and-hold −6.9% over the first 72
bars), so absolute PnL is negative there; the margin over buy-and-hold is the
signal. Block-bootstrap resamples of the dev hourly returns (joint across
symbols, 6-hour blocks, drift shifted to neutral/up/down regimes) also beat
buy-and-hold in a majority of paths in down and neutral regimes, with worst
simulated drawdown around −20%, inside the 25% guardrail. Parameters were
chosen for robustness across those regimes rather than fitted to the single
dev path; nearby parameter values behave similarly.

## Layout

- `main.py` — the bot (entrypoint; speaks bars-replay/v1 on stdin/stdout)
- `backtest.py` — offline replay against a kit dev dataset (research only)
- `tests/test_bot.py` — unit tests: `python3 tests/test_bot.py`

## License

MIT
