"""Six Hour Sprint: a deterministic paper-trading bot for the pump.fun 6H sprint.

Protocol: agent-fun/replay/v2. The harness sends newline-delimited JSON on
stdin -- hello, then one batch per slot, then done -- and this bot answers
every batch with exactly one reply line on stdout.

What it trades: 10 SOL of paper money on pump.fun bonding curves, long only,
at most 5 open positions, no leverage, no shorts. Every order is decided from
the recorded chain tape alone: no clock, no randomness, no network, no
environment reads, so two runs produce byte-identical action logs.

How it trades: a curve must prove broad, accelerating buy pressure before the
first small buy; the position is then pyramided only into rising prices and
sustained inflow, and sold whole the moment the tape turns (stop loss,
trailing stop, flow fade, a big single sell, or a time limit). A regime
throttle watches the bot's own realised PnL and pauses new entries after a
cold streak of closed trips, so a window with no runners costs probes and
fees instead of a full book of losers. A pacing guard opens tiny probe round
trips when fills or coin count lag the pace the guardrails need, so the run
always clears the 20-coin / 0.01-SOL-per-round-trip minimums even in a quiet
window.

Fee awareness: every trade pays 95 bps protocol + 30 bps creator on the curve
quote plus a 105,000-lamport transaction fee, so a round trip costs about
2.5% of size plus 210,000 lamports. Buys are therefore never smaller than
0.02 SOL and exits always sell the whole position at once.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000

# --- Entry: what a curve must show before the first buy ---------------------
LOOKBACK = 60            # entry signal lookback, in slots
MIN_AGE = 500            # slots since CreateEvent before an entry is allowed
MIN_NET_INFLOW = 2.0     # net SOL (buys minus sells) over the lookback
MIN_BUY_TRADES = 4       # buy trades in the lookback
MIN_BUYERS = 8           # distinct buying wallets in the lookback
MIN_RISE = 0.15          # price rise over the lookback, at least +15%
MAX_RISE = 0.60          # ... and at most +60% (do not chase a vertical spike)
NEAR_HIGH = 0.95         # price now must sit within 5% of the lookback high
MAX_TOP_SHARE = 0.60     # largest single buyer may fund at most 60% of buy SOL
MIN_REAL = 1.0           # curve real SOL reserves at entry, lower bound
MAX_REAL = 80.0          # ... upper bound (near-complete curves are left alone)

# --- Sizing ----------------------------------------------------------------
FIRST_BUY = 0.05         # SOL of the first buy of a position
ADD_BUY = 0.10           # SOL of each pyramid add-on buy
MAX_STAKE = 0.40         # most SOL put into one position in total
MIN_BUY = 0.02           # smallest buy worth sending (fees eat anything smaller)
MAX_EXPOSURE = 4.0       # most SOL at cost across all positions at once
BUY_SLIP = 2000          # buys tolerate a 20% worse fill than decision price
SELL_SLIP = 10_000       # sells always go out: take whatever the curve gives

# --- Exits -----------------------------------------------------------------
STOP = 0.15              # sell when value falls 15% below cost
TRAIL_ARM = 0.05         # trailing stop arms once value is 5% above cost
TRAIL_DROP = 0.20        # ... then sell on a 20% pullback from the peak value
FADE_LOOKBACK = 30       # exit when net flow over this window turns negative
FADE_NET = -0.30         # ... by at least 0.30 SOL
BIG_SELL = 5.0           # exit on any single recorded sell of at least 5 SOL
MAX_HOLD = 2400          # exit after this many slots held...
HOLD_IF_UP = 0.25        # ... unless the position is up at least 25%
COOLDOWN = 150           # slots to wait after an exit before re-entering a curve
MAX_ENTRIES = 2          # most entries per curve over the whole run

# --- Regime throttle -------------------------------------------------------
# Momentum only pays when runners exist. The bot therefore watches its own
# realised PnL: when the last 8 closed momentum round trips sum to a loss,
# new entries pause for PAUSE slots (pyramid adds pause too; exits and
# guardrail probes keep running). The pause is only renewed when new trips
# have closed since it was set, so a stale losing streak can never lock the
# bot out forever.
THROTTLE_N = 8
PAUSE = 14400

# --- Guardrail pacing ------------------------------------------------------
# The run must end with at least 20 distinct coins and round trips of at
# least 0.01 SOL each. When the bot's own fills or coin count lag the pace
# implied by these targets over the 6-hour window (21,600 seconds of block
# time), it opens tiny probe round trips (buy, then sell as soon as the buy
# lands) until it is back on pace.
PACE_SECONDS = 21_600
PACE_COINS = 25
PACE_FILLS = 200
PROBE_SIZE = 0.02
MAX_PROBES = 1


class CoinBook:
    """The recorded trade tape of one curve, kept only as long as it is used."""

    __slots__ = ("born", "trades", "entries", "exited_at")

    def __init__(self):
        self.born = None        # slot of its CreateEvent, None if unseen
        self.trades = []        # (slot, is_buy, sol, user, price), slot order
        self.entries = 0        # entries opened on this curve so far
        self.exited_at = -10 ** 12  # slot of the last exit, for the cooldown


class OpenPosition:
    """Bookkeeping for one open position, keyed by mint."""

    __slots__ = ("opened", "peak", "invested", "leaving", "landed",
                 "add_price", "value")

    def __init__(self, opened, invested, add_price):
        self.opened = opened
        self.peak = 0.0
        self.invested = invested   # SOL sent in buys for this position
        self.leaving = False       # an exit sell is decided / in flight
        self.landed = False        # some buy of this position has filled
        self.add_price = add_price
        self.value = 0.0           # close value at the latest batch, in SOL


class SprintBot:
    """The strategy. One instance lives for the whole run; all state is here."""

    def __init__(self):
        self.books = {}          # mint -> CoinBook, first-seen order
        self.open = {}           # mint -> OpenPosition, open positions only
        self.probes = {}         # mint -> bool, probe round trips in flight
        self.fills = 0           # the bot's own filled orders (harness closes excluded)
        self.coins = {}          # mint -> True, coins the bot has filled on
        self.closed = []         # realised PnL (SOL) of closed momentum trips
        self.sell_cost = {}      # mint -> cost lamports of the sell in flight
        self.paused_until = -1   # entries paused while now < paused_until
        self.pause_mark = 0      # len(closed) when the pause was set: a pause
                                 # is only renewed on NEW closes, so a stale
                                 # losing streak can never lock the bot out
        self.t0 = None           # block time of the first event seen
        self.t1 = None           # latest block time seen
        self.retain = max(LOOKBACK, FADE_LOOKBACK) + 5

    # -- tape helpers ------------------------------------------------------

    def book_of(self, mint):
        book = self.books.get(mint)
        if book is None:
            book = CoinBook()
            self.books[mint] = book
        return book

    def signal_ok(self, book, now, real_sol):
        """True when the curve's recent tape shows broad, accelerating buying."""
        if real_sol < MIN_REAL or real_sol > MAX_REAL:
            return False
        if book.born is None or now - book.born < MIN_AGE:
            return False
        start = now - LOOKBACK
        mid = now - LOOKBACK // 2
        buy_sol = 0.0
        sell_sol = 0.0
        buy_trades = 0
        net_old = 0.0
        net_new = 0.0
        first_price = -1.0
        high = 0.0
        last = 0.0
        buyers = {}
        for slot, is_buy, sol, user, price in book.trades:
            if slot <= start:
                first_price = price
                continue
            if first_price < 0:
                first_price = price
            signed = sol if is_buy else -sol
            if slot <= mid:
                net_old += signed
            else:
                net_new += signed
            if is_buy:
                buy_sol += sol
                buy_trades += 1
                buyers[user] = buyers.get(user, 0.0) + sol
            else:
                sell_sol += sol
            if price > high:
                high = price
            last = price
        if buy_trades < MIN_BUY_TRADES or len(buyers) < MIN_BUYERS:
            return False
        if buy_sol - sell_sol < MIN_NET_INFLOW:
            return False
        if first_price <= 0:
            return False
        rise = last / first_price - 1.0
        if rise < MIN_RISE or rise > MAX_RISE:
            return False
        if last < high * NEAR_HIGH:
            return False
        if net_new <= 0 or net_new < 1.5 * net_old:
            return False
        top = 0.0
        for value in buyers.values():
            if value > top:
                top = value
        if top > MAX_TOP_SHARE * buy_sol:
            return False
        return True

    def flow_over(self, book, now, window):
        """Net recorded SOL (buys minus sells) over the last `window` slots."""
        net = 0.0
        for slot, is_buy, sol, _user, _price in reversed(book.trades):
            if slot <= now - window:
                break
            net += sol if is_buy else -sol
        return net

    def exit_value(self, state, mint, tokens):
        """What selling `tokens` now would put in hand, in SOL, fees deducted."""
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return 0.0
        vt = curve.virtual_token_reserves
        vq = curve.virtual_quote_reserves
        if vt <= 0 or vq <= 0:
            return 0.0
        quote = tokens * vq / (vt + tokens) / SOL
        tx = state.tx_fee_lamports() / SOL
        return quote * (1.0 - 125 / BPS) - tx

    # -- main callback -----------------------------------------------------

    def on_batch(self, state, batch):
        now = batch["slot"]
        whales = []          # mints with a single recorded sell >= BIG_SELL
        traded = []          # mints traded in this batch, in event order
        seen = {}
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.fills += 1
                self.coins[fill["mint"]] = True
                # Realised PnL of a closed momentum trip: the sell's proceeds
                # minus the cost basis recorded when the sell was decided,
                # minus the transaction fee. Probe sells are excluded.
                if (fill["side"] == "sell" and fill["mint"] in self.sell_cost
                        and fill["mint"] not in self.probes
                        and fill["mint"] not in state.positions):
                    realised = (int(fill["quote_lamports"])
                                - self.sell_cost.pop(fill["mint"])
                                - state.tx_fee_lamports()) / SOL
                    self.closed.append(realised)
        # Regime throttle: a cold streak of closed trips pauses new entries.
        # Renewed only when new trips have closed since the pause was set.
        if (now >= self.paused_until and len(self.closed) >= THROTTLE_N
                and len(self.closed) > self.pause_mark
                and sum(self.closed[-THROTTLE_N:]) < 0):
            self.paused_until = now + PAUSE
            self.pause_mark = len(self.closed)
        for event in batch["events"]:
            block_time = event.get("block_time")
            if block_time is not None:
                if self.t0 is None:
                    self.t0 = block_time
                if self.t1 is None or block_time > self.t1:
                    self.t1 = block_time
            kind = event["event"]
            if kind == "CreateEvent":
                self.book_of(event["mint"]).born = event["slot"]
            elif kind == "TradeEvent":
                book = self.book_of(event["mint"])
                sol = int(event["quote_amount"]) / SOL
                price = (int(event["virtual_quote_reserves"])
                         / int(event["virtual_token_reserves"]))
                book.trades.append((event["slot"], event["is_buy"], sol,
                                    event["user"], price))
                if event["mint"] not in seen:
                    seen[event["mint"]] = True
                    traded.append(event["mint"])
                if not event["is_buy"] and sol >= BIG_SELL:
                    whales.append(event["mint"])
        for mint in traded:
            book = self.books[mint]
            cut = 0
            while cut < len(book.trades) and book.trades[cut][0] <= now - self.retain:
                cut += 1
            if cut:
                del book.trades[:cut]

        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx_sol = state.tx_fee_lamports() / SOL
        pending = {}
        for order in state.pending.values():
            pending[order.order["mint"]] = True

        # --- exits first: every open position is checked against every rule.
        for mint in list(self.open):
            pos = self.open[mint]
            holding = state.positions.get(mint)
            curve = state.curves.get(mint)
            if holding is None:
                if mint not in pending:
                    self.open.pop(mint)
                    book = self.book_of(mint)
                    if pos.landed:
                        book.exited_at = now
                    else:
                        book.entries -= 1
                continue
            pos.landed = True
            if curve is None or curve.complete:
                continue
            tokens = int(holding.token_amount)
            cost = int(holding.cost_lamports) / SOL
            value = self.exit_value(state, mint, tokens)
            if value > pos.peak:
                pos.peak = value
            pos.value = value
            book = self.book_of(mint)
            leave = pos.leaving
            if not leave and value < cost * (1.0 - STOP):
                leave = True
            if (not leave and pos.peak >= cost * (1.0 + TRAIL_ARM)
                    and value < pos.peak * (1.0 - TRAIL_DROP)):
                leave = True
            if (not leave
                    and self.flow_over(book, now, FADE_LOOKBACK) < FADE_NET):
                leave = True
            if not leave and mint in whales:
                leave = True
            if (not leave and now - pos.opened > MAX_HOLD
                    and value < cost * (1.0 + HOLD_IF_UP)):
                leave = True
            if not leave:
                continue
            pos.leaving = True
            if mint in pending:
                still_out = False
                for order in state.pending.values():
                    if (order.order["mint"] == mint
                            and order.order["side"] == "sell"):
                        still_out = True
                if still_out:
                    continue
            if len(orders) >= cap:
                break
            self.sell_cost[mint] = int(holding.cost_lamports)
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIP})

        # --- probe round trips: sell the probe as soon as its buy has landed.
        for mint in list(self.probes):
            holding = state.positions.get(mint)
            curve = state.curves.get(mint)
            if holding is None:
                if mint not in pending:
                    self.probes.pop(mint)
                continue
            if curve is None or curve.complete or mint in pending:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIP})
            self.probes[mint] = True

        # --- entries and pyramid adds (paused while the regime throttle holds).
        paused = now < self.paused_until
        free = state.free_cash_lamports() / SOL
        room = (state.hello["caps"]["max_open_positions"]
                - state.committed_position_count())
        exposure = 0.0
        for mint, pos in self.open.items():
            holding = state.positions.get(mint)
            exposure += max(pos.invested,
                            int(holding.cost_lamports) / SOL
                            if holding is not None else 0.0)
        for mint in traded:
            if paused or len(orders) >= cap:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if mint in pending or mint in self.probes:
                continue
            book = self.books[mint]
            pos = self.open.get(mint)
            price = (curve.virtual_quote_reserves
                     / curve.virtual_token_reserves)
            real_sol = curve.real_quote_reserves / SOL
            if pos is None:
                if room <= 0:
                    continue
                if (book.entries >= MAX_ENTRIES
                        or now - book.exited_at < COOLDOWN):
                    continue
                if not self.signal_ok(book, now, real_sol):
                    continue
                want = min(FIRST_BUY, MAX_STAKE)
                fresh = True
            else:
                # Pyramid into strength only: the price stepped up from the
                # last add, the position is not underwater, and money still
                # flows in over the entry window.
                if (pos.leaving or not pos.landed
                        or pos.invested >= MAX_STAKE - MIN_BUY):
                    continue
                holding = state.positions.get(mint)
                if holding is None:
                    continue
                if price < pos.add_price:
                    continue
                if pos.value < int(holding.cost_lamports) / SOL:
                    continue
                if self.flow_over(book, now, LOOKBACK) < MIN_NET_INFLOW:
                    continue
                if real_sol > MAX_REAL:
                    continue
                want = min(ADD_BUY, MAX_STAKE - pos.invested)
                fresh = False
            buy_cap = state.max_buy_lamports(mint) / SOL
            amount = min(buy_cap, want, MAX_EXPOSURE - exposure)
            if amount > free - tx_sol:
                amount = free - tx_sol
            if amount < MIN_BUY:
                continue
            lamports = int(amount * SOL)
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": lamports,
                           "max_slippage_bps": BUY_SLIP})
            free -= amount + tx_sol
            exposure += amount
            if fresh:
                self.open[mint] = OpenPosition(now, amount, price)
                book.entries += 1
                room -= 1
            else:
                pos.invested += amount
                pos.add_price = price

        # --- guardrail pacing: open a probe when fills or coins lag the pace.
        if (len(self.probes) < MAX_PROBES and room > 0
                and self.t0 is not None and self.t1 is not None):
            pace = min(1.0, (self.t1 - self.t0) / PACE_SECONDS)
            short_coins = len(self.coins) < int(PACE_COINS * pace + 0.999)
            short_fills = self.fills < int(PACE_FILLS * pace + 0.999)
            if short_coins or short_fills:
                min_real = (PROBE_SIZE * BPS
                            / state.hello["caps"]["max_order_bps_of_real_reserve"])
                for mint in traded:
                    if len(orders) >= cap or len(self.probes) >= MAX_PROBES:
                        break
                    if (mint in self.open or mint in self.probes
                            or mint in pending
                            or mint in state.positions):
                        continue
                    if short_coins and not short_fills and mint in self.coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / SOL < min_real * 1.5:
                        continue
                    if free < PROBE_SIZE + 2 * tx_sol:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(PROBE_SIZE * SOL),
                                   "max_slippage_bps": BUY_SLIP})
                    self.probes[mint] = False
                    free -= PROBE_SIZE + tx_sol
        return orders


def main():
    bot = SprintBot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
