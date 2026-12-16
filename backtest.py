# SPDX-License-Identifier: MIT
"""Offline backtest of main.py against a make.fun kit's dev dataset.

Usage: python3 backtest.py <kit-dir> [--bars 72]

Simulates the harness fill model in float: orders decided on bar k fill at
bar k+1's open, moved by 5bp slippage and constant-product price impact
against that bar's pool depths, with a 10bp fee; positions are flattened at
the last close under the same costs. Reports net PnL for the bot and for an
equal-weight buy-and-hold, over the first --bars bars and over every rolling
--bars window in the dev set. This script is for research only; the grader
runs main.py alone.
"""

import gzip
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from main import Bot  # noqa: E402

FEE = 0.0010
SLIP = 0.0005
CAPITAL = 10_000.0
QUOTE_SCALE = 6


def load_kit(kit_dir):
    manifest = json.load(open(os.path.join(kit_dir, "dataset", "manifest.json")))
    symbols = []
    bars = {}
    for entry in manifest["symbols"]:
        symbol = entry["symbol"]
        symbols.append(
            {
                "symbol": symbol,
                "mint": entry["mint"],
                "price_scale": entry["price_scale"],
                "qty_scale": entry["qty_scale"],
            }
        )
        path = os.path.join(kit_dir, "dataset", entry["file"])
        with gzip.open(path, "rt") as fh:
            bars[symbol] = [json.loads(line) for line in fh]
    symbols.sort(key=lambda s: s["symbol"])
    return symbols, bars


def hello(symbols):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "0",
        "symbols": symbols,
        "capital": {
            "quote": "USDC",
            "quote_scale": QUOTE_SCALE,
            "quote_units": str(int(CAPITAL * 10**QUOTE_SCALE)),
        },
        "bar_interval": "1h",
        "first_close_ms": 0,
        "caps": {
            "max_open_positions": 10,
            "max_orders_per_bar": 16,
            "max_weight_bps": 2500,
            "shorts": False,
            "leverage": False,
        },
        "fees": {"fee_bps": 10, "slippage_bps": 5, "min_notional_quote_units": "1000000"},
        "latency_bars": 1,
    }


class BuyAndHold:
    """Equal slice of every symbol on the first batch, then never trade."""

    def __init__(self, symbols):
        self.symbols = [s["symbol"] for s in symbols]
        self.done = False

    def on_batch(self, batch):
        if self.done:
            return []
        self.done = True
        cash = int(batch["account"]["cash_quote_units"])
        slice_units = cash // len(self.symbols)
        return [
            {
                "side": "buy",
                "client_id": "bh%d" % i,
                "symbol": symbol,
                "notional_quote_units": str(slice_units),
                "max_slippage_bps": 10000,
            }
            for i, symbol in enumerate(self.symbols)
        ]


def run_window(symbols, bars, start, count, make_bot):
    """Replay bars[start:start+count]; return (net_pnl_usd, trades, max_dd)."""
    meta = {s["symbol"]: s for s in symbols}
    bot = make_bot()
    cash = CAPITAL
    qty = {s["symbol"]: 0.0 for s in symbols}  # in whole tokens
    pending = []
    trades = 0
    peak = CAPITAL
    max_dd = 0.0

    def price(symbol, bar, key):
        return int(bar[key]) / 10 ** meta[symbol]["price_scale"]

    def impact(symbol, bar, usd):
        return usd * sum(1.0 / (int(d) / 1e6) for d in bar["o_depth"])

    for k in range(count):
        # Fill pending orders at this bar's open. Buys are limited to the
        # cash held before any of this bar's sells settle.
        cash_before = cash
        spent = 0.0
        for order in pending:
            symbol = order["symbol"]
            bar = bars[symbol][start + k]
            open_px = price(symbol, bar, "o")
            if order["side"] == "buy":
                usd = int(order["notional_quote_units"]) / 10**QUOTE_SCALE
                usd = min(usd, cash_before - spent, cash)
                if usd < 1.0:
                    continue
                net = usd * (1 - FEE)
                qty[symbol] += net / (open_px * (1 + SLIP + impact(symbol, bar, usd)))
                cash -= usd
                spent += usd
                trades += 1
            else:
                sell_qty = min(qty[symbol], int(order["qty"]) / 10 ** meta[symbol]["qty_scale"])
                if sell_qty <= 0:
                    continue
                gross = sell_qty * open_px
                cash += gross * (1 - FEE) * (1 - SLIP - impact(symbol, bar, gross))
                qty[symbol] -= sell_qty
                trades += 1
        pending = []

        batch_bars = []
        equity = cash
        for s in symbols:
            bar = dict(bars[s["symbol"]][start + k])
            bar["symbol"] = s["symbol"]
            batch_bars.append(bar)
            equity += qty[s["symbol"]] * price(s["symbol"], bar, "c")
        peak = max(peak, equity)
        max_dd = min(max_dd, equity / peak - 1)
        if k == count - 1:
            break
        account = {
            "cash_quote_units": str(int(cash * 10**QUOTE_SCALE)),
            "equity_quote_units": str(int(equity * 10**QUOTE_SCALE)),
            "positions": [
                {
                    "symbol": s["symbol"],
                    "qty": str(int(qty[s["symbol"]] * 10 ** s["qty_scale"])),
                    "cost_quote_units": "0",
                }
                for s in symbols
                if qty[s["symbol"]] > 0
            ],
        }
        pending = bot.on_batch(
            {"type": "batch", "seq": k, "t": batch_bars[0]["t"], "bars": batch_bars,
             "fills": [], "account": account}
        )

    final = cash
    for s in symbols:
        symbol = s["symbol"]
        if qty[symbol] > 0:
            bar = bars[symbol][start + count - 1]
            gross = qty[symbol] * price(symbol, bar, "c")
            final += gross * (1 - FEE) * (1 - SLIP - impact(symbol, bar, gross))
            trades += 1
    return final - CAPITAL, trades, max_dd


def main(argv):
    kit_dir = argv[1]
    count = int(argv[argv.index("--bars") + 1]) if "--bars" in argv else 72
    symbols, bars = load_kit(kit_dir)
    total = min(len(v) for v in bars.values())
    print("dev bars per symbol: %d, window: %d" % (total, count))

    for label, start, n in [("first window", 0, count), ("full dev", 0, total)]:
        bot = run_window(symbols, bars, start, n, lambda: Bot(hello(symbols)))
        bh = run_window(symbols, bars, start, n, lambda: BuyAndHold(symbols))
        print(
            "%s (%d bars): bot PnL $%.2f (%d trades, maxDD %.1f%%) | "
            "buy-and-hold $%.2f | margin $%.2f"
            % (label, n, bot[0], bot[1], bot[2] * 100, bh[0], bot[0] - bh[0])
        )

    margins, pnls, beats = [], [], 0
    for start in range(0, total - count + 1):
        bot = run_window(symbols, bars, start, count, lambda: Bot(hello(symbols)))
        bh = run_window(symbols, bars, start, count, lambda: BuyAndHold(symbols))
        margins.append(bot[0] - bh[0])
        pnls.append(bot[0])
        beats += bot[0] > bh[0]
    print(
        "rolling %d-bar windows: %d, bot beats buy-and-hold in %d, "
        "median margin $%.2f, median PnL $%.2f"
        % (count, len(margins), beats, statistics.median(margins), statistics.median(pnls))
    )


if __name__ == "__main__":
    main(sys.argv)
