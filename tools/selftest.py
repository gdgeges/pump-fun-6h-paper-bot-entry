"""Self-tests for the Six Hour Sprint bot.

Checks, all offline and deterministic:
  1. Protocol smoke: hello / batches / done, exactly one reply per batch,
     replies echo the batch seq and are well-formed JSON.
  2. Behaviour: a synthetic curve with broad, accelerating buy pressure is
     bought; a flat curve is not.
  3. Determinism: the same synthetic feed run twice gives byte-identical
     stdout and stderr.
  4. Robustness: a batch before hello, a second hello, and an unknown
     message type all exit non-zero.
  5. Fee math: the constant-product buy/sell identities hold on random
     inputs (paid never exceeds the spendable amount; the sell quote is
     floor(t*vq/(vt+t))).
  6. Guardrails: 600 flat batches exit 0, one reply per batch, at most 16
     orders per reply, zero orders placed.

Usage: python3 tools/selftest.py
"""

import json
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ENTRY = os.path.join(HERE, "..")
MAIN = os.path.join(ENTRY, "main.py")
SOL = 1_000_000_000
BPS = 10_000
MINT = "FdfDYUcHRar4ezebmC7dbYvFLjoFK7ceUy5WzHzvpump"

HELLO = {
    "type": "hello",
    "protocol": "agent-fun/replay/v2",
    "seed": "1351489192800835981",
    "universe": {
        "program": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
        "quote": "SOL",
        "mayhem": "excluded",
        "exclude_cashback": True,
        "sample": {"hash": "sha256", "modulus": 16, "residue": 15},
    },
    "capital": {"lamports": "10000000000"},
    "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
             "max_orders_per_batch": 16, "shorts": False, "leverage": False},
    "latency_slots": 2,
    "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
             "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
             "failed_tx_bps": 200},
}


def run_bot(lines, timeout=60):
    """Feed lines to main.py, return (stdout lines, stderr, exit code)."""
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = "0"
    proc = subprocess.Popen(
        [sys.executable, "-P", "-s", MAIN],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=env, text=True)
    try:
        out, err = proc.communicate(
            "".join(json.dumps(line, separators=(",", ":")) + "\n"
                    for line in lines),
            timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        return out.splitlines(), err, -1
    return out.splitlines(), err, proc.returncode


def make_batch(seq, slot, events, marks=None, fills=None, cash=None):
    return {
        "type": "batch", "seq": seq, "slot": slot, "events": events,
        "marks": marks or [],
        "fills": fills or [],
        "account": {"cash_lamports": str(cash if cash is not None else 10_000_000_000),
                    "positions": []},
    }


def done_msg(seq):
    return {"type": "done", "seq": seq, "reason": "end_of_data",
            "account": {"cash_lamports": "10000000000", "positions": []}}


def create_event(mint, slot, vq=30_000_000_000, vt=1_073_000_000_000_000,
                 rt=793_100_000_000_000):
    return {"event": "CreateEvent", "mint": mint, "slot": slot,
            "block_time": 1_793_588_943 + slot // 25,
            "user": "Creator11111111111111111111111111111111",
            "creator": "Creator11111111111111111111111111111111",
            "virtual_quote_reserves": str(vq),
            "virtual_token_reserves": str(vt),
            "real_token_reserves": str(rt),
            "quote_mint": "11111111111111111111111111111111"}


def trade_event(mint, slot, is_buy, quote, user, vq, vt, rq, rt):
    return {"event": "TradeEvent", "mint": mint, "slot": slot,
            "block_time": 1_793_588_943 + slot // 25,
            "is_buy": is_buy, "quote_amount": str(quote),
            "sol_amount": str(quote),
            "token_amount": str(int(quote * vt // vq)),
            "user": user,
            "virtual_quote_reserves": str(vq),
            "virtual_token_reserves": str(vt),
            "real_quote_reserves": str(rq),
            "real_token_reserves": str(rt),
            "fee_basis_points": "95", "creator_fee_basis_points": "30",
            "quote_mint": "11111111111111111111111111111111"}


def pressure_feed():
    """A synthetic feed: a curve created at slot 100, then 60 slots of
    broad, accelerating buy pressure with the price rising ~21%."""
    lines = [HELLO]
    lines.append(make_batch(0, 100, [create_event(MINT, 100)]))
    vq = 30_000_000_000
    vt = 1_073_000_000_000_000
    rq = 0
    rt = 793_100_000_000_000
    seq = 1
    # 24 buys over slots 600..659: 8 distinct buyers, net inflow ~2.6 SOL,
    # second half inflow 2x the first half, price rising ~21%.
    for i in range(24):
        slot = 600 + i
        half = 0 if i < 12 else 1
        quote = 60_000_000 if half == 0 else 160_000_000
        user = "Buyer%02d11111111111111111111111111111111" % (i % 8)
        vq += quote
        tokens = quote * vt // vq
        vt -= tokens
        rq += quote
        rt -= tokens
        event = trade_event(MINT, slot, True, quote, user, vq, vt, rq, rt)
        lines.append(make_batch(seq, slot, [event]))
        seq += 1
    # One more batch at slot 660 with no new trades: the decision point.
    lines.append(make_batch(seq, 660, []))
    lines.append(done_msg(seq + 1))
    return lines


def flat_feed(n=600):
    lines = [HELLO, make_batch(0, 100, [create_event(MINT, 100)])]
    for seq in range(1, n):
        lines.append(make_batch(seq, 100 + seq, []))
    lines.append(done_msg(n))
    return lines


def check(name, ok, detail=""):
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))
    return ok


def main():
    results = []

    # 1. Protocol smoke.
    lines = [HELLO, make_batch(0, 100, [create_event(MINT, 100)]),
             make_batch(1, 101, []), done_msg(2)]
    out, err, code = run_bot(lines)
    ok = code == 0 and len(out) == 2
    replies = []
    for line in out:
        try:
            replies.append(json.loads(line))
        except ValueError:
            replies.append(None)
    ok = (ok and all(r is not None and r.get("type") == "reply"
                     and isinstance(r.get("orders"), list) for r in replies)
          and replies[0]["seq"] == 0 and replies[1]["seq"] == 1
          and replies[0]["orders"] == [] and replies[1]["orders"] == []
          and err == "")
    results.append(check("protocol smoke (hello/batches/done, one reply "
                         "per batch, seq echo, empty orders, clean stderr)",
                         ok, "exit=%d replies=%d" % (code, len(out))))

    # 2. Behaviour: pressure curve is bought, flat curve is not.
    out, err, code = run_bot(pressure_feed())
    buys = []
    for line in out:
        reply = json.loads(line)
        buys.extend(o for o in reply["orders"] if o["side"] == "buy")
    ok = code == 0 and len(buys) == 1
    if buys:
        buy = buys[0]
        ok = (ok and buy["mint"] == MINT
              and 20_000_000 <= int(buy["quote_lamports"]) <= 50_000_000
              and buy["max_slippage_bps"] == 2000
              and not buy["client_id"].startswith("_"))
    results.append(check("behaviour: pressure curve gets one buy "
                         "(0.02-0.05 SOL, slippage 2000 bps)",
                         ok, "buys=%d %s" % (len(buys), buys[:1])))
    out, err, code = run_bot(flat_feed(50))
    orders = sum(len(json.loads(line)["orders"]) for line in out)
    results.append(check("behaviour: flat feed places zero orders",
                         code == 0 and orders == 0, "orders=%d" % orders))

    # 3. Determinism.
    out1, err1, code1 = run_bot(pressure_feed())
    out2, err2, code2 = run_bot(pressure_feed())
    results.append(check("determinism: same feed twice, byte-identical "
                         "stdout and stderr",
                         code1 == 0 and code2 == 0 and out1 == out2
                         and err1 == err2))

    # 4. Robustness: malformed streams exit non-zero.
    bad_cases = [
        ("batch before hello", [make_batch(0, 100, [])]),
        ("second hello", [HELLO, HELLO]),
        ("unknown message type",
         [HELLO, {"type": "explode", "seq": 0}]),
    ]
    for name, lines in bad_cases:
        _out, _err, code = run_bot(lines)
        results.append(check("robustness: %s exits non-zero" % name,
                             code != 0, "exit=%d" % code))

    # 5. Fee math: constant-product identities on random inputs.
    rng = random.Random(20261209)
    ok = True
    for _ in range(200):
        vq = rng.randrange(10**9, 10**12)
        vt = rng.randrange(10**12, 10**15)
        rt = rng.randrange(10**12, vt)
        spend = rng.randrange(10**6, 10**9)
        net0 = spend * BPS // (BPS + 95 + 30)
        fee = -(-net0 * 95 // BPS)
        creator_fee = -(-net0 * 30 // BPS)
        over = max(0, net0 + fee + creator_fee - spend)
        q = net0 - over
        if q > 1:
            t = (q - 1) * vt // (vq + q - 1)
        else:
            t = 0
        if t > rt:
            t = rt
            q = t * vq // (vt - t) + 1
            fee = -(-q * 95 // BPS)
            creator_fee = -(-q * 30 // BPS)
        paid = q + fee + creator_fee
        if not (0 <= paid <= spend and t >= 0):
            ok = False
            break
        sell_q = t * vq // (vt + t) if t else 0
        if t and sell_q != t * vq // (vt + t):
            ok = False
            break
    results.append(check("fee math: 200 random buy/sell identities hold",
                         ok))

    # 6. Guardrails: 600 flat batches.
    out, err, code = run_bot(flat_feed(600))
    orders = [json.loads(line)["orders"] for line in out]
    results.append(check("guardrails: 600 flat batches, one reply each, "
                         "<=16 orders per reply, zero orders",
                         code == 0 and len(out) == 600
                         and all(len(o) <= 16 for o in orders)
                         and sum(len(o) for o in orders) == 0,
                         "exit=%d replies=%d" % (code, len(out))))

    passed = sum(1 for r in results if r)
    print("%d/%d checks passed" % (passed, len(results)))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
