"""Local replay simulator for the pump.fun 6H sprint.

An independent re-implementation of the harness market model, built from the
kit's harness source (sim/engine.ts, sim/curve.ts, sim/rng.ts, read as
reference only; no kit code is executed). It drives main.py over the
agent-fun/replay/v2 protocol as a subprocess and scores the run the way the
house scorer does: net PnL in lamports, fills, distinct coins, round trips,
max drawdown, reject reasons and the seeded failed-transaction draw.

Usage:
  python3 tools/sim.py [--bot <main.py>] [--hours N] [--offset-hours N]
                       [--seed SEED] [--per-mint] [--out summary.json]

--hours/--offset-hours select a slice of the 24-hour dev window by block
time (default: the whole window). The seed defaults to the dev phase seed
derived from the competition slug and the dataset sha256, exactly as the
kit's pilot tools derive it.
"""

import gzip
import hashlib
import json
import os
import subprocess
import sys

KIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..",
                   "kit-6h-extract",
                   "u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e-kit")
COMPETITION = "u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e"
SOL = 1_000_000_000
BPS = 10_000
MASK = (1 << 64) - 1
GAMMA = 0x9E3779B97F4A7C15
FAILED_TX_DOMAIN = 0x6661696C65642D74  # "failed-t"
PUBLIC_FAIL_KEY_DOMAIN = 0x6661696C2D6B6579  # "fail-key"
TX_FEE = 105_000
START_CASH = 10_000_000_000
SYSTEM_PROGRAM = "11111111111111111111111111111111"
MAX_POSITIONS = 5
MAX_ORDER_BPS = 100
MAX_ORDERS = 16
LATENCY = 2


def mix64(z0):
    z = z0 & MASK
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK
    return z ^ (z >> 31)


def keyed_u64(seed, *parts):
    h = mix64((seed + GAMMA) & MASK)
    for p in parts:
        h = mix64(((h ^ (p & MASK)) + GAMMA) & MASK)
    return h


def phase_seed(competition, phase, dataset_sha):
    text = "agent-fun/seed/v1\0%s\0%s\0%s" % (competition, phase, dataset_sha)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return int(digest[:16], 16)


def public_fail_key(seed):
    return keyed_u64(seed, PUBLIC_FAIL_KEY_DOMAIN)


def tx_fails(fail_key, seq, index):
    return keyed_u64(fail_key, FAILED_TX_DOMAIN, seq, index) % 10_000 < 200


def ceil_div(a, b):
    return (a + b - 1) // b


def fee_of(amount, bps):
    return ceil_div(amount * bps, BPS)


def buy_tokens_out(q, vq, vt):
    if q <= 1:
        return 0
    return (q - 1) * vt // (vq + q - 1)


def quote_buy_exact_in(spend, state, proto_bps, creator_bps):
    """Exact-in buy: returns (q, tokens, fee, creator_fee, paid, capped)."""
    net0 = spend * BPS // (BPS + proto_bps + creator_bps)
    fee = fee_of(net0, proto_bps)
    creator_fee = fee_of(net0, creator_bps)
    over = net0 + fee + creator_fee - spend
    if over < 0:
        over = 0
    q = net0 - over
    vq, vt, _rq, rt = state
    t = buy_tokens_out(q, vq, vt)
    if t > rt:
        tc = rt
        if tc == 0:
            return (0, 0, 0, 0, 0, True)
        qq = tc * vq // (vt - tc) + 1
        f2 = fee_of(qq, proto_bps)
        c2 = fee_of(qq, creator_bps)
        return (qq, tc, f2, c2, qq + f2 + c2, True)
    return (q, t, fee, creator_fee, q + fee + creator_fee, False)


def quote_sell(t, state, proto_bps, creator_bps):
    """Sell t tokens: returns (q, fee, creator_fee, proceeds)."""
    vq, vt, _rq, _rt = state
    q = t * vq // (vt + t)
    fee = fee_of(q, proto_bps)
    creator_fee = fee_of(q, creator_bps)
    return (q, fee, creator_fee, q - fee - creator_fee)


def offset_reserves(recorded, off):
    """Recorded reserves shifted by the bot's net flow, scaled to fit."""
    vq, vt, rq, rt = recorded
    oq, ot = off
    num = 1
    den = 1
    if ot > rt:
        num = rt
        den = ot
    if oq < 0 and rq * den < num * -oq:
        num = rq
        den = -oq

    def scale(x):
        if num == den:
            return x
        if x >= 0:
            return x * num // den
        return -((-x * num) // den)

    sq = scale(oq)
    st = scale(ot)
    return (vq + sq, vt - st, rq + sq, rt - st)


def load_dataset():
    manifest = json.load(open(os.path.join(KIT, "dataset", "manifest.json")))
    events = []
    for part in manifest["files"]:
        path = os.path.join(KIT, "dataset", part["path"])
        with gzip.open(path, "rt") as handle:
            for line in handle:
                if line.strip():
                    events.append(json.loads(line))
    return manifest, events


def build_universe(manifest, events):
    sample = manifest["universe"]["sample"]
    excluded = {e["mint"] for e in manifest.get("excluded_mints", [])}
    members = set()
    for event in events:
        if event["event"] != "CreateEvent" or event["mint"] in members:
            continue
        if event["quote_mint"] != SYSTEM_PROGRAM:
            continue
        if event.get("is_mayhem_mode") or event.get("is_cashback_enabled"):
            continue
        if event["mint"] in excluded:
            continue
        digest = hashlib.sha256(event["mint"].encode("utf-8")).hexdigest()
        if int(digest, 16) % sample["modulus"] != sample["residue"]:
            continue
        members.add(event["mint"])
    return members


class MintRt:
    __slots__ = ("state", "state_slot", "last_trade", "last_trade_slot",
                 "complete", "offset")

    def __init__(self, state, slot):
        self.state = state
        self.state_slot = slot
        self.last_trade = None
        self.last_trade_slot = -1
        self.complete = False
        self.offset = (0, 0)


class Sim:
    def __init__(self, manifest, events, seed, start_time, end_time):
        self.manifest = manifest
        self.seed = seed
        self.fail_key = public_fail_key(seed)
        self.end_slot = manifest["window"]["end_slot"]
        self.cash = START_CASH
        self.mints = {}
        self.positions = {}   # mint -> [tokens, cost]
        self.pending = []     # dicts, in send order
        self.used_ids = set()
        self.tokens = {}      # mint -> {"pnl", "fills", "fees", "tx", "open"}
        self.round_trips = []
        self.fills_out = []   # fills delivered in the current batch
        self.rejected = {}
        self.failed = 0
        self.filled_orders = 0
        self.filled_mints = set()
        self.per_mint = {}
        self.equity_peak = START_CASH
        self.max_dd = 0.0
        self.batches = 0
        self.close_counter = 0
        self.spent_seq = -1
        self.spent_by_mint = {}
        # Slice the window by block time.
        self.events = [e for e in events
                       if start_time is None or start_time <= e.get("block_time", 0) < end_time]
        if self.events:
            self.end_slot = self.events[-1]["slot"]
        # The universe is built from the slice alone, exactly as the engine
        # builds it from one dataset: a mint whose CreateEvent falls before
        # the slice is not in the universe, and its trades are skipped.
        self.universe = build_universe(manifest, self.events)

    # -- helpers ----------------------------------------------------------

    def reserves(self, mint_rt):
        return offset_reserves(mint_rt.state, mint_rt.offset)

    def fees_for(self, landing):
        if landing is not None and int(landing["fee_basis_points"]) > 0:
            return (int(landing["fee_basis_points"]),
                    int(landing["creator_fee_basis_points"]),
                    int(landing.get("buyback_fee_basis_points", 0)), False)
        return (95, 30, 0, True)

    def token(self, mint):
        entry = self.tokens.get(mint)
        if entry is None:
            entry = {"pnl": 0, "fills": 0, "fees": 0, "tx": 0, "open": None}
            self.tokens[mint] = entry
        return entry

    def add_pnl(self, mint, delta):
        self.per_mint[mint] = self.per_mint.get(mint, 0) + delta

    def flow(self, mint, cash_delta, curve_fees, tx_fees, filled):
        entry = self.token(mint)
        entry["pnl"] += cash_delta
        entry["fees"] += curve_fees
        entry["tx"] += tx_fees
        if filled:
            entry["fills"] += 1
        if entry["open"] is not None:
            entry["open"]["pnl"] += cash_delta

    def close_trip(self, mint, slot):
        entry = self.tokens.get(mint)
        if entry is None or entry["open"] is None:
            return
        trip = entry["open"]
        self.round_trips.append({"mint": mint, "opened": trip["opened"],
                                 "closed": slot, "pnl": trip["pnl"],
                                 "bought": trip["bought"]})
        entry["open"] = None

    def close_quote(self, mint_rt, tokens):
        state = self.reserves(mint_rt)
        proto_bps, creator_bps, _bb, fallback = self.fees_for(mint_rt.last_trade)
        q, fee, creator_fee, proceeds = quote_sell(tokens, state, proto_bps, creator_bps)
        if q > state[2]:
            q = state[2]
            fee = fee_of(q, proto_bps)
            creator_fee = fee_of(q, creator_bps)
            proceeds = q - fee - creator_fee
        net = proceeds - TX_FEE
        return {"q": q, "fee": fee, "creator_fee": creator_fee,
                "proceeds": proceeds, "net": net, "abandon": net <= 0,
                "fallback": fallback, "proto": proto_bps,
                "creator": creator_bps}

    def equity_now(self):
        total = self.cash
        for mint, (tokens, _cost) in self.positions.items():
            close = self.close_quote(self.mints[mint], tokens)
            if not close["abandon"]:
                total += close["net"]
        return total

    def track_equity(self):
        equity = self.equity_now()
        if equity > self.equity_peak:
            self.equity_peak = equity
        if self.equity_peak > 0:
            dd = (self.equity_peak - equity) / self.equity_peak
            if dd > self.max_dd:
                self.max_dd = dd

    def account(self):
        return {
            "cash_lamports": str(self.cash),
            "positions": [
                {"mint": mint, "token_amount": str(tokens),
                 "cost_lamports": str(cost)}
                for mint, (tokens, cost) in sorted(self.positions.items())
            ],
        }

    def marks(self):
        want = set(self.positions)
        for pending in self.pending:
            if pending["order"]["mint"] in self.mints:
                want.add(pending["order"]["mint"])
        out = []
        for mint in sorted(want):
            mint_rt = self.mints[mint]
            vq, vt, rq, rt = self.reserves(mint_rt)
            out.append({
                "mint": mint,
                "slot": mint_rt.state_slot,
                "virtual_token_reserves": str(vt),
                "virtual_quote_reserves": str(vq),
                "real_token_reserves": str(rt),
                "real_quote_reserves": str(rq),
            })
        return out

    # -- fills ------------------------------------------------------------

    def fill_base(self, pending):
        return {
            "client_id": pending["order"]["client_id"],
            "mint": pending["order"]["mint"],
            "side": pending["order"]["side"],
            "status": "rejected",
            "reason": None,
            "decided_slot": pending["decided_slot"],
            "slot": pending["fill_slot"],
            "quote_lamports": "0",
            "token_amount": "0",
            "fee_lamports": "0",
            "tx_fee_lamports": "0",
            "fee_fallback": False,
        }

    def reject(self, pending, reason):
        self.rejected[reason] = self.rejected.get(reason, 0) + 1
        fill = self.fill_base(pending)
        fill["reason"] = reason
        self.fills_out.append(fill)

    def fail(self, pending):
        self.cash -= TX_FEE
        self.add_pnl(pending["order"]["mint"], -TX_FEE)
        self.flow(pending["order"]["mint"], -TX_FEE, 0, TX_FEE, False)
        self.failed += 1
        fill = self.fill_base(pending)
        fill["status"] = "failed"
        fill["tx_fee_lamports"] = str(TX_FEE)
        self.fills_out.append(fill)
        return True

    def resolve(self, pending):
        if pending["reject"] is not None:
            self.reject(pending, pending["reject"])
            return
        order = pending["order"]
        mint = order["mint"]
        mint_rt = self.mints[mint]
        if mint_rt.complete:
            self.reject(pending, "token_complete")
            return
        landing = (mint_rt.last_trade
                   if mint_rt.last_trade_slot == pending["fill_slot"] else None)
        proto_bps, creator_bps, buyback_bps, fallback = self.fees_for(landing)
        slip = int(order["max_slippage_bps"])
        state = self.reserves(mint_rt)
        decision = pending["decision"]
        if order["side"] == "sell":
            self.resolve_sell(pending, mint_rt, state, decision,
                              proto_bps, creator_bps, buyback_bps, fallback, slip)
        else:
            self.resolve_buy(pending, mint_rt, state, decision,
                             proto_bps, creator_bps, buyback_bps, fallback, slip)

    def resolve_sell(self, pending, mint_rt, state, decision,
                     proto_bps, creator_bps, buyback_bps, fallback, slip):
        order = pending["order"]
        mint = order["mint"]
        pos = self.positions.get(mint)
        t = int(order["token_amount"])
        if pos is None or pos[0] < t:
            self.reject(pending, "insufficient_tokens")
            return
        q, fee, creator_fee, proceeds = quote_sell(t, state, proto_bps, creator_bps)
        if q > state[2]:
            self.reject(pending, "max_order_size")
            return
        if proceeds <= 0:
            self.reject(pending, "zero_amount")
            return
        _q2, _f2, _c2, expected = quote_sell(t, decision, proto_bps, creator_bps)
        if proceeds * BPS < expected * (BPS - slip):
            self.reject(pending, "max_slippage")
            return
        if self.cash < TX_FEE:
            self.reject(pending, "insufficient_cash")
            return
        if tx_fails(self.fail_key, pending["seq"], pending["index"]):
            self.fail(pending)
            return
        before = self.cash
        self.cash += proceeds - TX_FEE
        held_before = pos[0]
        removed = pos[1] if pos[0] == t else pos[1] * t // pos[0]
        pos[0] -= t
        pos[1] -= removed
        mint_rt.offset = (mint_rt.offset[0] - q, mint_rt.offset[1] - t)
        self.add_pnl(mint, self.cash - before)
        self.flow(mint, self.cash - before, fee + creator_fee, TX_FEE, True)
        if pos[0] == 0:
            del self.positions[mint]
            self.close_trip(mint, pending["fill_slot"])
        self.filled_orders += 1
        self.filled_mints.add(mint)
        fill = self.fill_base(pending)
        fill.update({"status": "filled", "quote_lamports": str(proceeds),
                     "token_amount": str(t),
                     "fee_lamports": str(fee + creator_fee),
                     "tx_fee_lamports": str(TX_FEE),
                     "fee_fallback": fallback})
        self.fills_out.append(fill)

    def resolve_buy(self, pending, mint_rt, state, decision,
                    proto_bps, creator_bps, buyback_bps, fallback, slip):
        order = pending["order"]
        mint = order["mint"]
        spend = int(order["quote_lamports"])
        held = self.positions.get(mint)
        if (held is None or held[0] == 0) and len(self.positions) >= MAX_POSITIONS:
            self.reject(pending, "max_open_positions")
            return
        if self.spent_seq != pending["seq"]:
            self.spent_seq = pending["seq"]
            self.spent_by_mint = {}
        total = self.spent_by_mint.get(mint, 0) + spend
        if total * BPS > decision[2] * MAX_ORDER_BPS:
            self.reject(pending, "max_order_size")
            return
        self.spent_by_mint[mint] = total
        q, t, fee, creator_fee, paid, _capped = quote_buy_exact_in(
            spend, state, proto_bps, creator_bps)
        if t == 0:
            self.reject(pending, "zero_amount")
            return
        _q2, expected, _f2, _c2, _p2, _c3 = quote_buy_exact_in(
            spend, decision, proto_bps, creator_bps)
        if t * BPS < expected * (BPS - slip):
            self.reject(pending, "max_slippage")
            return
        if self.cash < spend + TX_FEE:
            self.reject(pending, "insufficient_cash")
            return
        if tx_fails(self.fail_key, pending["seq"], pending["index"]):
            self.fail(pending)
            return
        before = self.cash
        held_before = held[0] if held else 0
        self.cash -= paid + TX_FEE
        opening = held is None or held[0] == 0
        if held is None:
            held = [0, 0]
            self.positions[mint] = held
        held[0] += t
        held[1] += paid
        mint_rt.offset = (mint_rt.offset[0] + q, mint_rt.offset[1] + t)
        self.add_pnl(mint, self.cash - before)
        entry = self.token(mint)
        if opening:
            entry["open"] = {"pnl": 0, "opened": pending["fill_slot"],
                             "bought": 0}
        if entry["open"] is not None:
            entry["open"]["bought"] += paid
        self.flow(mint, self.cash - before, fee + creator_fee, TX_FEE, True)
        self.filled_orders += 1
        self.filled_mints.add(mint)
        fill = self.fill_base(pending)
        fill.update({"status": "filled", "quote_lamports": str(paid),
                     "token_amount": str(t),
                     "fee_lamports": str(fee + creator_fee),
                     "tx_fee_lamports": str(TX_FEE),
                     "fee_fallback": fallback})
        self.fills_out.append(fill)

    def force_close(self, mint, why, slot):
        pos = self.positions[mint]
        mint_rt = self.mints[mint]
        tokens = pos[0]
        close = self.close_quote(mint_rt, tokens)
        kind = "writeoff" if close["abandon"] else why
        n = self.close_counter
        self.close_counter += 1
        fill = {
            "client_id": "_%s_%d" % (kind, n),
            "mint": mint,
            "side": "sell",
            "status": "filled",
            "reason": None,
            "decided_slot": slot,
            "slot": slot,
            "quote_lamports": "0" if close["abandon"] else str(close["proceeds"]),
            "token_amount": str(tokens),
            "fee_lamports": "0" if close["abandon"] else str(close["fee"] + close["creator_fee"]),
            "tx_fee_lamports": "0" if close["abandon"] else str(TX_FEE),
            "fee_fallback": False,
        }
        if not close["abandon"]:
            before = self.cash
            self.cash += close["net"]
            mint_rt.offset = (mint_rt.offset[0] - close["q"],
                              mint_rt.offset[1] - tokens)
            self.add_pnl(mint, self.cash - before)
            self.flow(mint, self.cash - before,
                      close["fee"] + close["creator_fee"], TX_FEE, False)
        del self.positions[mint]
        self.close_trip(mint, slot)
        self.fills_out.append(fill)

    # -- main loop ----------------------------------------------------------

    def run(self, bot_path):
        hello = {
            "type": "hello",
            "protocol": "agent-fun/replay/v2",
            "seed": str(self.seed),
            "universe": {
                "program": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
                "quote": "SOL",
                "mayhem": "excluded",
                "exclude_cashback": True,
                "sample": {"hash": "sha256", "modulus": 16, "residue": 15},
            },
            "capital": {"lamports": str(START_CASH)},
            "caps": {"max_open_positions": MAX_POSITIONS,
                     "max_order_bps_of_real_reserve": MAX_ORDER_BPS,
                     "max_orders_per_batch": MAX_ORDERS,
                     "shorts": False, "leverage": False},
            "latency_slots": LATENCY,
            "fees": {"protocol_bps_fallback": 95,
                     "creator_bps_fallback": 30,
                     "base_fee_lamports": "5000",
                     "priority_fee_lamports": "100000",
                     "failed_tx_bps": 200},
        }
        batches = []
        for event in self.events:
            if event["mint"] not in self.universe:
                continue
            if batches and batches[-1][0] == event["slot"]:
                batches[-1][1].append(event)
            else:
                batches.append((event["slot"], [event]))
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = "0"
        proc = subprocess.Popen(
            [sys.executable, "-P", "-s", bot_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, text=True, bufsize=1)
        replies = 0
        try:
            proc.stdin.write(json.dumps(hello, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            seq = 0
            for slot, slot_events in batches:
                # 1. Orders resolving before this slot.
                while self.pending and self.pending[0]["fill_slot"] < slot:
                    self.resolve(self.pending.pop(0))
                # 2. This slot's records.
                completed = []
                for event in slot_events:
                    kind = event["event"]
                    if kind == "CreateEvent":
                        self.mints[event["mint"]] = MintRt(
                            (int(event["virtual_quote_reserves"]),
                             int(event["virtual_token_reserves"]),
                             0,
                             int(event["real_token_reserves"])), slot)
                    elif kind == "TradeEvent":
                        mint_rt = self.mints[event["mint"]]
                        mint_rt.state = (
                            int(event["virtual_quote_reserves"]),
                            int(event["virtual_token_reserves"]),
                            int(event["real_quote_reserves"]),
                            int(event["real_token_reserves"]))
                        mint_rt.state_slot = slot
                        mint_rt.last_trade = event
                        mint_rt.last_trade_slot = slot
                    else:
                        self.mints[event["mint"]].complete = True
                        completed.append(event["mint"])
                # 3. Completed curves close, then 4. orders resolving now.
                for mint in completed:
                    if mint in self.positions:
                        self.force_close(mint, "complete", slot)
                while self.pending and self.pending[0]["fill_slot"] == slot:
                    self.resolve(self.pending.pop(0))
                batch = {"type": "batch", "seq": seq, "slot": slot,
                         "events": slot_events, "marks": self.marks(),
                         "fills": self.fills_out, "account": self.account()}
                self.fills_out = []
                self.track_equity()
                proc.stdin.write(json.dumps(batch, separators=(",", ":")) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    raise RuntimeError("bot exited early at batch %d" % seq)
                reply = json.loads(line)
                if reply.get("type") != "reply" or reply.get("seq") != seq:
                    raise RuntimeError("bad reply at batch %d: %r" % (seq, reply)[:200])
                replies += 1
                for index, order in enumerate(reply["orders"]):
                    reject = None
                    amount = (order["quote_lamports"] if order["side"] == "buy"
                              else order["token_amount"])
                    if index >= MAX_ORDERS:
                        reject = "max_orders_per_batch"
                    elif order["client_id"] in self.used_ids:
                        reject = "duplicate_client_id"
                    elif amount == "0":
                        reject = "zero_amount"
                    elif order["mint"] not in self.mints:
                        reject = "not_in_universe"
                    self.used_ids.add(order["client_id"])
                    mint_rt = self.mints.get(order["mint"])
                    self.pending.append({
                        "order": order, "seq": seq, "index": index,
                        "decided_slot": slot, "fill_slot": slot + LATENCY,
                        "reject": reject,
                        "decision": self.reserves(mint_rt) if mint_rt else None,
                    })
                seq += 1
                self.batches = seq
            # Finish: resolve what is left, flatten, done.
            while self.pending:
                pending = self.pending.pop(0)
                if pending["fill_slot"] > self.end_slot:
                    self.reject(pending, "after_end")
                else:
                    self.resolve(pending)
            for mint in sorted(self.positions):
                self.force_close(mint, "flatten", self.end_slot)
            self.track_equity()
            proc.stdin.write(json.dumps(
                {"type": "done", "seq": seq, "reason": "end_of_data",
                 "account": self.account()}, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            proc.wait(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
        stderr = proc.stderr.read()
        return {"replies": replies, "stderr": stderr,
                "exit_code": proc.returncode}


def main():
    args = sys.argv[1:]
    bot_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "..", "main.py")
    hours = None
    offset_hours = 0
    seed = None
    per_mint = False
    out_path = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--bot":
            bot_path = args[i + 1]
            i += 2
        elif arg == "--hours":
            hours = float(args[i + 1])
            i += 2
        elif arg == "--offset-hours":
            offset_hours = float(args[i + 1])
            i += 2
        elif arg == "--seed":
            seed = int(args[i + 1])
            i += 2
        elif arg == "--per-mint":
            per_mint = True
            i += 1
        elif arg == "--out":
            out_path = args[i + 1]
            i += 2
        else:
            raise SystemExit("unknown arg: %s" % arg)
    manifest, events = load_dataset()
    window = manifest["window"]
    t_start = window["first_block_time"]
    if hours is None:
        start_time = None
        end_time = None
    else:
        start_time = t_start + int(offset_hours * 3600)
        end_time = start_time + int(hours * 3600)
    if seed is None:
        seed = phase_seed(COMPETITION, "dev", manifest["dataset_sha256"])
    sim = Sim(manifest, events, seed, start_time, end_time)
    result = sim.run(bot_path)
    net = sim.cash - START_CASH
    qualifying = [t for t in sim.round_trips if t["bought"] >= 10_000_000]
    coins = {t["mint"] for t in qualifying}
    wins = sum(1 for t in sim.round_trips if t["pnl"] > 0)
    top = sorted(sim.per_mint.items(), key=lambda kv: kv[1], reverse=True)[:3]
    top_sum = sum(v for _m, v in top)
    summary = {
        "seed": str(seed),
        "hours": hours,
        "offset_hours": offset_hours,
        "net_lamports": net,
        "net_sol": net / SOL,
        "return": net / START_CASH,
        "max_drawdown": sim.max_dd,
        "batches": sim.batches,
        "fills": sim.filled_orders,
        "distinct_mints_filled": len(sim.filled_mints),
        "round_trips": len(sim.round_trips),
        "qualifying_trips": len(qualifying),
        "qualifying_coins": len(coins),
        "winning_trips": wins,
        "failed": sim.failed,
        "rejected": sim.rejected,
        "top3_sol": top_sum / SOL,
        "net_minus_top3_sol": (net - top_sum) / SOL,
        "stderr": result["stderr"][:2000],
        "exit_code": result["exit_code"],
    }
    print("net %.6f SOL  return %.4f  maxDD %.4f  batches %d  fills %d  "
          "coins %d  trips %d (qualifying %d on %d coins, wins %d)  "
          "failed %d  rejected %s" % (
              summary["net_sol"], summary["return"], summary["max_drawdown"],
              summary["batches"], summary["fills"],
              summary["distinct_mints_filled"], summary["round_trips"],
              summary["qualifying_trips"], summary["qualifying_coins"],
              summary["winning_trips"], summary["failed"],
              json.dumps(summary["rejected"])))
    print("top3 %.6f SOL  net-minus-top3 %.6f SOL" % (
        summary["top3_sol"], summary["net_minus_top3_sol"]))
    if result["stderr"]:
        print("BOT STDERR: %s" % result["stderr"][:2000])
    if per_mint:
        for mint, value in sorted(sim.per_mint.items(), key=lambda kv: kv[1]):
            print(mint[:8], "%.6f" % (value / SOL))
    if out_path:
        json.dump(summary, open(out_path, "w"), indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
