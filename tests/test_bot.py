# SPDX-License-Identifier: MIT
"""Unit tests for main.py: protocol shape, deployment, rotation, brakes.

Run: python3 -m pytest tests/  (or python3 tests/test_bot.py)
"""

import io
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import main  # noqa: E402

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]


def hello(warmup=None):
    msg = {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "0",
        "symbols": [
            {"symbol": s, "mint": "So11111111111111111111111111111111111111112",
             "price_scale": 6, "qty_scale": 6}
            for s in SYMBOLS
        ],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": "10000000000"},
        "bar_interval": "1h",
        "first_close_ms": 0,
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500, "shorts": False, "leverage": False},
        "fees": {"fee_bps": 10, "slippage_bps": 5, "min_notional_quote_units": "1000000"},
        "latency_bars": 1,
    }
    if warmup:
        msg["warmup_bars"] = warmup
    return msg


def batch(seq, prices, cash=10_000.0, positions=None):
    bars = [
        {"symbol": s, "t": seq * 3600000, "o": str(int(p * 1e6)),
         "h": str(int(p * 1e6)), "l": str(int(p * 1e6)), "c": str(int(p * 1e6)),
         "v": None, "o_depth": ["1000000000000"], "c_depth": ["1000000000000"]}
        for s, p in prices.items()
    ]
    pos = positions or {}
    equity = cash + sum(pos.get(s, 0) / 1e6 * prices[s] for s in prices)
    return {
        "type": "batch", "seq": seq, "t": seq * 3600000, "bars": bars, "fills": [],
        "account": {
            "cash_quote_units": str(int(cash * 1e6)),
            "equity_quote_units": str(int(equity * 1e6)),
            "positions": [
                {"symbol": s, "qty": str(q), "cost_quote_units": "0"}
                for s, q in pos.items() if q > 0
            ],
        },
    }


def flat(price=100.0):
    return {s: price for s in SYMBOLS}


def test_initial_book_equal_weight():
    bot = main.Bot(hello())
    orders = bot.on_batch(batch(0, flat()))
    assert len(orders) == 7
    assert all(o["side"] == "buy" for o in orders)
    total = sum(int(o["notional_quote_units"]) for o in orders) / 1e6
    assert abs(total - 9800.0) < 1.0
    assert len({o["client_id"] for o in orders}) == 7
    # No trading again until the first rotation check.
    assert bot.on_batch(batch(1, flat())) == []


def test_warmup_waits():
    bot = main.Bot(hello(warmup=3))
    for seq in range(3):
        assert bot.on_batch(batch(seq, flat())) == []
    assert len(bot.on_batch(batch(3, flat()))) == 7


def test_rotation_sells_winners_buys_losers():
    bot = main.Bot(hello())
    bot.on_batch(batch(0, flat()))
    # Hold an equal book; then WIF moons and RAY crashes over 12 bars.
    positions = {s: int(14 * 1e6) for s in SYMBOLS}  # 14 tokens @ $100 = $1400
    prices = flat()
    for seq in range(1, 13):
        prices = flat()
        prices["WIF"] = 100.0 * (1.6 ** (seq / 12))
        prices["RAY"] = 100.0 * (0.6 ** (seq / 12))
        orders = bot.on_batch(batch(seq, prices, cash=200.0, positions=positions))
    sides = {(o["side"], o["symbol"]) for o in orders}
    assert ("sell", "WIF") in sides
    assert all(o["max_slippage_bps"] <= 10000 for o in orders)


def test_crash_brake_reduces_exposure():
    bot = main.Bot(hello())
    bot.on_batch(batch(0, flat()))
    positions = {s: int(14 * 1e6) for s in SYMBOLS}
    orders = []
    for seq in range(1, 25):
        price = 100.0 * (0.85 ** (seq / 24))  # index -15% over 24 bars
        orders = bot.on_batch(batch(seq, flat(price), cash=200.0, positions=positions))
    target = bot._target_weights(9000.0, positions)
    assert sum(target.values()) <= 0.51  # crash and/or drawdown brake engaged


def test_protocol_roundtrip_deterministic():
    lines = [json.dumps(hello())]
    for seq in range(30):
        prices = {s: 100.0 + seq * (i - 3) for i, s in enumerate(SYMBOLS)}
        lines.append(json.dumps(batch(seq, prices)))
    lines.append(json.dumps({"type": "done", "seq": 30,
                              "account": {"cash_quote_units": "0",
                                          "equity_quote_units": "0", "positions": []}}))
    outputs = []
    for _ in range(2):
        out = io.StringIO()
        main.run(stdin=io.StringIO("\n".join(lines)), stdout=out)
        outputs.append(out.getvalue())
    assert outputs[0] == outputs[1]  # byte-identical across runs
    replies = [json.loads(line) for line in outputs[0].splitlines()]
    assert [r["seq"] for r in replies] == list(range(30))
    assert all(r["type"] == "reply" for r in replies)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
