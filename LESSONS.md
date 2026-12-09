# LESSONS.md - Six Hour Sprint

What was learned building this entry, and why each choice was made. All
numbers come from replaying the kit's frozen dev dataset (24 hours of
pump.fun chain data, 128,058 events, 2026-11-02 to 2026-11-03) through
`tools/sim.py`, an independent re-implementation of the harness math (curve
formulas from `sim/curve.ts`, order resolution from `sim/engine.ts`, the
seeded failure draw from `sim/rng.ts`, all read as reference only).

## 1. The kit is paper-only - eligibility confirmed

`competition.yaml` states it twice: "Paper money only; no real funds traded"
and the summary "Build a bot trading 10 SOL paper money on a live 6h pump.fun
replay". The entry needs no wallet, no deposit, no exchange account, no USDC.
The long betting section in `RULES.txt` describes an *optional* side market
(betting USDC on entries from your own wallet); the entry itself never touches
it. All 38 kit files verified sha256 and size against `kit.json` before any
work, and `bundle_sha256` matches `competition.yaml`. The requirements API
confirms `entry_fee` is `null` (free) and transcripts are required.

## 2. Read the harness math before writing the strategy

Two facts from the harness source shaped the design:

- **Fees sit on top of the trade.** A buy of S lamports splits into curve
  quote q plus 95 bps protocol and 30 bps creator fees *on top*; a sell pays
  q minus both fees. A round trip therefore costs ~2.5% of size plus
  210,000 lamports of transaction fees. Consequence: never buy less than
  0.02 SOL, never split an order (splitting never improves the price), and
  always sell a whole position at once.
- **Orders resolve 2 slots after the decision, after that slot's events.**
  The price you decide on is already stale, and a fast coin can gap through
  a stop before your sell lands. Consequence: stops must be wide enough to
  survive normal 2-slot noise (15% works; 20% was indistinguishable - the
  stop almost never binds because the fade and trailing exits fire first)
  and entries must not chase vertical spikes (cap the window rise at 60%).

## 3. Momentum alone loses in cold windows - the regime throttle is the fix

A loose momentum entry loses in windows with no runners, and no entry
filter can find runners that do not exist: slice 2's top-3 coins made only
+0.013 SOL combined. The structural fix is a **regime throttle**: the bot
tracks realised PnL per closed round trip, and when the last 8 closed trips
sum to a loss, new entries pause (pyramid adds pause too; exits and
guardrail probes keep running). The pause is only renewed when new trips
have closed since it was set - a stale losing streak can never lock the bot
out forever (see section 7). Final result across the four 6-hour slices:
+0.508 / -0.098 / -0.098 / -0.160 SOL, total +0.152 SOL, worst window
-0.16 SOL, max drawdown at most 2.14% everywhere.

## 4. Big stakes are a trap on this market

A pilot-style variant (2 SOL max stake, 0.20 SOL adds, 6 SOL exposure)
lost about -3 to -4.5 SOL per slice on this dataset, with drawdown up to
47% - one bad window from the 50% guardrail. Pump.fun coins gap down
through stops, so a 20% stop on a 2 SOL position still loses ~0.4 SOL per
loser, and losers outnumber runners. The winning shape is the opposite:
small first buys (0.05 SOL), pyramid only into confirmed strength, cap each
position at 0.40 SOL and total exposure at 4 SOL of the 10 SOL capital.
Cutting the stake to 0.30 SOL cost slice 1 its best runner (+0.407 vs
+0.508), so 0.40 SOL was kept.

## 5. Probes are the cheapest way to clear the guardrails - but not free

The run must end with at least 20 distinct coins and round trips of at
least 0.01 SOL. When fills or coins lag the pace, the bot opens 0.02 SOL
probe round trips. Each probe costs ~0.0007 SOL in fees plus adverse drift,
and a cold window needs roughly 90 of them (~0.06 SOL). Cutting the pace
targets from 200 fills / 25 coins to 175 / 22 saved nothing measurable
(total -0.011 vs +0.101) and eats the safety margin, so the higher targets
were kept. Probe size stays at 0.02 SOL, not 0.01: a 0.01 SOL buy can settle
1-2 lamports under the 0.01 SOL round-trip minimum after fee splitting,
while 0.02 SOL clears it with margin.

## 6. The dataset has two traps that a naive replay falls into

- `quote_mint` on every event is `11111111111111111111111111111111` (the
  system program id), not the wrapped-SOL mint. It is the collector's marker
  for native-SOL quotes; filtering for the wrapped-SOL mint silently drops
  the entire dataset.
- `chain_seq` restarts at 0 in each part file, so sorting by it scrambles
  time order. File order is already time-ordered (block_time monotonic) and
  must be kept as-is. Slices are cut by block time, and a slice's universe
  is built from that slice alone, exactly as the engine builds its universe
  from one dataset: a mint created before the slice is not tradable in it.

## 7. A throttle that never re-arms is a lockout - caught by the 24-hour run

A throttle that renews its pause whenever the trailing-8 realised-PnL sum
is negative at pause expiry - even when no new trips have closed in the
meantime - can silence the bot for an entire window. The fix records
`pause_mark = len(closed)` when pausing and only renews when new trips have
closed since. The full 24-hour validation run trades through the whole
window (266 fills, 59 qualifying coins, +0.462 SOL, max drawdown 1.78%).
The lesson: always validate a time-based rule over a window longer than its
own memory, or a quiet bug can masquerade as a good backtest.

## 8. Pause length is the noisiest knob - swept, not assumed

PAUSE was swept at 7200 / 10800 / 14400 / 18000 slots on the four slices:
totals -0.031 / +0.101 / +0.152 / -0.303. The effect is non-monotonic and
slice-dependent (14400 helps slice 2 but hurts slice 4), so 14400 was
adopted on the aggregate of both the four slices (+0.152) and the full
24-hour run (+0.462 vs +0.370 at 10800), not on any single slice. It is a
judgment call on noisy data, recorded here rather than hidden.

## 9. What was deliberately left out

- **No fade/big-sell exit is not always wrong - but here it is.** The
  pilot disables both; this bot keeps them (fade -0.30 SOL / 30 slots, big
  sell >= 5 SOL) because the sweep showed exits on flow reversal cut the
  left tail of losing trips.
- **No shorting, no leverage.** The harness forbids both (`shorts: false`,
  `leverage: false`); the bot never attempts them.
- **No lookahead.** Every decision uses only events in batches already
  delivered. The bot never reads the clock, the environment, or the network,
  so two runs are byte-identical (verified by running the simulator twice
  and diffing the full output).
