# Pump.fun 6H Paper Trading — Filtered Launch Flip

[![make.fun · u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/kkker-yeran/makefun-pump-dec16/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/kkker-yeran/makefun-pump-dec16/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)


Entry for make.fun competition
`u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5`
(harness `pumpfun-replay/v2`, protocol `agent-fun/replay/v2`).

## Run

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

`main.py` is self-contained (Python 3.13 standard library only, no network,
no files). It speaks newline-delimited JSON on stdin/stdout: it reads one
`hello`, then `batch` messages (events / marks / fills / account; u64 values
as decimal strings), answers every batch with exactly one
`{"type":"reply","seq":<batch seq>,"orders":[...]}` line, and stops on
`done`. Buy orders carry `quote_lamports`, sell orders carry `token_amount`;
both carry a unique `client_id` and `max_slippage_bps`.

## Strategy

Deterministic filtered launch flip — no clock, environment, or randomness, so
both verification executions produce identical action logs.

**Main flip.** Buy only very early launches:

- created ≤ 4 slots ago, real quote reserves ≥ 8 SOL;
- creator has not sold; ≤ 4 non-creator wallets bought in the creation slot
  (bundle filter); sell flow ≤ 25% of buy flow; at least 3 trades seen;
- size 0.15 SOL, capped by the harness per-order cap
  (`max_order_bps_of_real_reserve` of real reserves — 1% in this competition,
  so ≈0.08–0.15 SOL in practice), skipped if the cap shrinks it below
  0.05 SOL;
- total exposure (open + pending buys) ≤ 0.75 SOL, ≤ 5 open positions
  (also respecting the caps announced in `hello`);
- exit the full position at +25% take profit, −15% stop loss, creator sell,
  or 9 slots after the buy decision (≈6 slots after the latency-delayed
  fill), whichever comes first. Buy slippage limit 1500 bps, sell 2500 bps.

**Probe trades (guardrail insurance).** The minimum bar needs a round trip of
≥ 0.01 SOL on ≥ 20 distinct coins. Main flips alone can be scarce, so while
fewer than 26 distinct mints have been bought, the bot also places one
0.012 SOL probe at a time on launches already past the main window
(age 5–20 slots, so a probe never cannibalises a main candidate) with real
reserves ≥ 3 SOL, ≤ 8 bundled wallets, creator not sold, sell flow ≤ 40% of
buy flow. Probe exits: +18% / −12% / creator sell / 9 slots.

**Risk controls.** A mint is never rebought. New main flips stop if marked
equity falls below 92% of starting capital; with ≤ 0.75 SOL exposure on
10 SOL capital, drawdown stays far below the 50% guardrail. Completed curves
are left to the harness to close.

## Local validation

- Syntax check and a synthetic stdin smoke test (hello → batches → done)
  covering a main-flip buy and its timed exit.
- Approximate offline replay over the kit's published dev dataset
  (sampled universe, 2-slot latency, 1.25% curve fees, 0.000105 SOL tx fee,
  1%-of-real-reserves order cap): 25–36 distinct-mint round trips per 6-hour
  window (guardrail ≥ 20 met in all four windows of the 24-hour dev set),
  max drawdown well under 1%. Net PnL in that approximation was mixed across
  windows (roughly −0.13 to +0.07 SOL per 6 hours), so profitability on the
  unseen final window is not guaranteed; the filters above were kept close to
  the proven launch-flip parameters, with probe breadth and hold length
  adjusted so the distinct-mints bar is met without pre-empting main flips.

## License

MIT — see `LICENSE`.
