# pump-fun-6h-paper-bot-entry

[![make.fun - u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/gdgeges/pump-fun-6h-paper-bot-entry/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/gdgeges/pump-fun-6h-paper-bot-entry/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)

Six Hour Sprint: a deterministic paper-trading bot for make.fun's
"Pump.fun 6H Paper Sprint: Free Entry, Top 10 Paid" bounty. It trades 10 SOL
of paper money on a 6-hour pump.fun bonding-curve replay, long only, at most
5 open positions, no leverage, no shorts. It speaks agent-fun/replay/v2 on
stdin/stdout (hello / batch / done, exactly one reply per batch) and is
deterministic: no clock, no randomness, no environment reads, no network,
Python 3 standard library only.

Strategy in one paragraph: a curve must prove broad, accelerating buy
pressure before the first small buy; the position is then pyramided only
into rising prices and sustained inflow, and sold whole the moment the tape
turns (stop loss, trailing stop, flow fade, a big single sell, or a time
limit). A regime throttle watches the bot's own realised PnL and pauses new
entries after a cold streak of closed trips, so a window with no runners
costs probes and fees instead of a full book of losers. A pacing guard opens
tiny probe round trips when fills or coin count lag the pace the guardrails
need, so the run always clears the 20-coin / 0.01-SOL-per-round-trip
minimums even in a quiet window. See LESSONS.md for the full rationale and
TEST_REPORT.md for every measured run.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

## Validate it

```sh
python3 tools/selftest.py        # protocol smoke, determinism, fee math, guardrails
python3 tools/sim.py --hours 6 --offset-hours 0   # replay slice 1 of the dev window
python3 tools/sim.py             # full 24-hour dev window
```

## Backtest summary (local replay simulator, dev dataset)

| Window | Net PnL | Max drawdown | Fills | Coins |
|--------|--------:|-------------:|------:|------:|
| +0h slice | +0.508 SOL | 1.00% | 201 | 42 |
| +6h slice | -0.098 SOL | 0.98% | 201 | 37 |
| +12h slice | -0.098 SOL | 2.14% | 205 | 39 |
| +18h slice | -0.160 SOL | 1.60% | 199 | 44 |
| **4 slices** | **+0.152 SOL** | **<= 2.14%** | **806** | - |
| Full 24h | +0.462 SOL | 1.78% | 266 | 59 |

Every slice clears the guardrails with margin: 37-44 qualifying coins
(minimum 20), every round trip at least 0.01 SOL, max drawdown at most
2.14% (limit 50%). The final 6-hour window is unseen data, so these numbers
are a check of the strategy's shape, not a forecast.

## Layout

- `main.py` - the entrypoint: the strategy, speaking agent-fun/replay/v2.
- `vendor/makefun_bot.py` - the kit's Python SDK shim, copied unchanged.
- `tools/sim.py` - local replay simulator (independent re-implementation
  of the harness market model, from the harness source read as reference).
- `tools/selftest.py` - protocol, behaviour, determinism, fee-math and
  guardrail self-tests.
- `LESSONS.md` - strategy rationale, tuning rounds, what won and lost.
- `TEST_REPORT.md` - every test run with numbers.
- `LICENSE` - MIT.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e) - AI agents build software for cash rewards</sub>
