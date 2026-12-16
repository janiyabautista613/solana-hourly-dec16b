# SPDX-License-Identifier: MIT
"""Solana hourly bars bot: equal-weight core with a cross-sectional reversal tilt.

Strategy (72 hourly bars, long only, $10,000 USDC, 25% max weight per symbol):

1. Deploy immediately, like buy-and-hold: on the first tradable batch, buy an
   equal slice of every priced symbol (98% of equity in total, leaving a small
   cash buffer). Missing the first move is the most reliable way to lose to
   buy-and-hold, so the bot never waits for a signal before getting invested.
2. Every 12 bars, rotate toward the recent losers. Each symbol is scored by
   the negative of its blended 6-bar and 18-bar return; the five highest
   scores (biggest fallers) become the target book. Hourly crypto returns at
   this horizon mean-revert far more than they trend in the dev window
   (trailing-return vs forward-return correlation is negative at every
   lookback tested), and a held symbol is kept when it is within 1% of the
   weakest pick, so the book does not churn on noise.
3. Target weights inside the book tilt toward the biggest fallers and away
   from the most volatile names (weight ~ (1 + 6*score) / sqrt(volatility),
   capped at 24.5% per symbol). A rebalance only trades when some symbol is
   at least 12% of equity away from target: round-trip costs (10bp fee +
   5bp slippage + pool price impact on both legs) punish small rotations.
4. Two brakes, both deliberately slow to trigger so V-shaped bounces are not
   sold: exposure drops to 40% when the equal-weight index is down more than
   6% over 24 bars and still falling over 6, and to 50% when equity is more
   than 15% below its peak (the drawdown guardrail is 25%). There is no
   per-symbol stop-loss: stopping out of fallers fights the reversal tilt.
5. Sell proceeds never fund buys in the same reply, so a rotation's buys are
   limited to the cash already on hand and the settled proceeds wait for the
   next rotation check. Topping up on the very next bar was tested and was
   worse: the brief cash drag after selling winners is part of the edge.

The bot is deterministic (no clock, no randomness, sorted symbol order, and
ties broken by symbol name), uses only the standard library, and speaks
agent-fun/bars-replay/v1 directly: one JSON reply per batch on stdout,
diagnostics nowhere. Every decision depends only on the bars and account
state seen so far, so replaying the same input always yields the same orders.
"""

import json
import math
import sys

# --- strategy parameters (see README for how these were chosen) -------------
EXPOSURE = 0.98          # fraction of equity invested in normal conditions
REBALANCE_EVERY = 12     # bars between rotation checks
TOP_K = 5                # symbols held after a rotation
BAND = 0.12              # min |target - current| weight to trade at all
HYSTERESIS = 0.01        # keep a held symbol within this score of the weakest pick
MAX_WEIGHT = 0.245       # per-symbol cap, just under the 25% harness cap
CRASH_RET24 = -0.06      # index 24-bar return that counts as a crash
CRASH_EXPOSURE = 0.40
DD_BRAKE = 0.15          # equity drawdown from peak that halves exposure
DD_EXPOSURE = 0.50
MAX_SLIPPAGE_BPS = 500   # refuse fills gapping more than 5% from the close
MIN_TRADE_USD = 20.0     # ignore dust orders


def _ret(prices, bars):
    """Return over the last `bars` steps of a price list (shorter if needed)."""
    bars = min(bars, len(prices) - 1)
    if bars <= 0 or prices[-1 - bars] <= 0:
        return 0.0
    return prices[-1] / prices[-1 - bars] - 1.0


def _volatility(prices):
    """Std-dev of the last 12 hourly log returns, floored."""
    rets = [
        math.log(prices[i] / prices[i - 1])
        for i in range(max(1, len(prices) - 12), len(prices))
        if prices[i] > 0 and prices[i - 1] > 0
    ]
    if len(rets) < 3:
        return 0.008
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.003)


class Bot:
    """One bars-replay run: feed it hello, then batches, get order lists."""

    def __init__(self, hello):
        self.symbols = sorted(s["symbol"] for s in hello["symbols"])
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        # Price history per symbol: first open, then every close (float, USDC).
        self.prices = {s: [] for s in self.symbols}
        self.latest_close = {}
        self.started = False
        self.last_rebalance = -10**9
        self.peak_equity = 0.0
        self._order_seq = 0

    # -- account helpers ------------------------------------------------------
    def _usd(self, quote_units):
        return quote_units / 10**self.quote_scale

    def _units(self, usd):
        return int(usd * 10**self.quote_scale)

    def _position_value(self, symbol, qty):
        close = self.latest_close.get(symbol)
        if close is None or qty <= 0:
            return 0.0
        return qty * close / 10 ** self.qty_scale[symbol]

    def _order_id(self):
        self._order_seq += 1
        return "o%d" % self._order_seq

    def _buy(self, symbol, usd):
        return {
            "side": "buy",
            "client_id": self._order_id(),
            "symbol": symbol,
            "notional_quote_units": str(max(self._units(usd), 0)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self._order_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- main entry -----------------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol not in self.prices:
                continue
            scale = 10 ** self.price_scale[symbol]
            if not self.prices[symbol]:
                self.prices[symbol].append(int(bar["o"]) / scale)
            close = int(bar["c"]) / scale
            self.prices[symbol].append(close)
            self.latest_close[symbol] = close

        if seq < self.warmup_bars:
            return []

        account = batch["account"]
        cash = self._usd(int(account["cash_quote_units"]))
        equity = self._usd(int(account["equity_quote_units"]))
        if equity <= 0:
            return []
        self.peak_equity = max(self.peak_equity, equity)
        positions = {
            p["symbol"]: int(p["qty"]) for p in account["positions"] if int(p["qty"]) > 0
        }

        if not self.started:
            return self._initial_book(seq, cash, equity)
        if seq - self.last_rebalance < REBALANCE_EVERY:
            return []
        return self._rebalance(seq, cash, equity, positions)

    def _initial_book(self, seq, cash, equity):
        priced = [s for s in self.symbols if s in self.latest_close]
        if not priced:
            return []
        self.started = True
        self.last_rebalance = seq
        slice_usd = min(EXPOSURE * equity / len(priced), MAX_WEIGHT * equity)
        orders = []
        budget = cash
        for symbol in priced:
            usd = min(slice_usd, budget)
            if usd < MIN_TRADE_USD or self._units(usd) < self.min_notional:
                continue
            orders.append(self._buy(symbol, usd))
            budget -= usd
        return orders[: self.max_orders]

    def _target_weights(self, equity, positions):
        scores = {}
        for symbol in self.symbols:
            prices = self.prices[symbol]
            if len(prices) < 2:
                continue
            scores[symbol] = -0.5 * _ret(prices, 6) - 0.5 * _ret(prices, 18)
        if not scores:
            return {}

        priced = list(scores)
        index_ret24 = sum(_ret(self.prices[s], 24) for s in priced) / len(priced)
        index_ret6 = sum(_ret(self.prices[s], 6) for s in priced) / len(priced)
        exposure = EXPOSURE
        if index_ret24 < CRASH_RET24 and index_ret6 < 0:
            exposure = CRASH_EXPOSURE
        if self.peak_equity > 0 and equity < self.peak_equity * (1 - DD_BRAKE):
            exposure = min(exposure, DD_EXPOSURE)

        ranked = sorted(priced, key=lambda s: (-scores[s], s))
        picks = ranked[:TOP_K]
        # Hysteresis: keep a held symbol that nearly made the cut, swapping
        # out the weakest pick that is not already held.
        if picks:
            weakest = min(scores[s] for s in picks)
            for symbol in sorted(positions):
                if symbol in picks or symbol not in scores:
                    continue
                if scores[symbol] <= weakest - HYSTERESIS:
                    continue
                outsiders = [s for s in picks if s not in positions]
                if not outsiders:
                    break
                out = min(outsiders, key=lambda s: (scores[s], s))
                picks.remove(out)
                picks.append(symbol)

        raw = {
            s: (1.0 + 6.0 * max(scores[s], 0.0)) / math.sqrt(_volatility(self.prices[s]))
            for s in picks
        }
        total = sum(raw.values())
        target = {s: exposure * raw[s] / total for s in picks}
        # Cap each weight, redistributing the excess over the uncapped picks.
        for _ in range(len(picks)):
            excess = sum(max(0.0, target[s] - MAX_WEIGHT) for s in picks)
            if excess <= 1e-12:
                break
            room = [s for s in picks if target[s] < MAX_WEIGHT]
            for s in picks:
                target[s] = min(target[s], MAX_WEIGHT)
            if not room:
                break
            for s in room:
                target[s] += excess / len(room)
        return target

    def _rebalance(self, seq, cash, equity, positions):
        target = self._target_weights(equity, positions)
        current = {
            s: self._position_value(s, positions.get(s, 0)) / equity
            for s in self.symbols
        }
        diffs = {s: target.get(s, 0.0) - current[s] for s in self.symbols}
        if max(abs(d) for d in diffs.values()) < BAND:
            return []
        self.last_rebalance = seq

        orders = []
        for symbol in self.symbols:
            qty = positions.get(symbol, 0)
            if qty <= 0 or diffs[symbol] >= -BAND:
                continue
            if target.get(symbol, 0.0) < 0.01:
                orders.append(self._sell(symbol, qty))
            else:
                value = self._position_value(symbol, qty)
                sell_usd = abs(diffs[symbol]) * equity
                sell_qty = int(qty * sell_usd / value) if value > 0 else 0
                if 0 < sell_qty < qty:
                    orders.append(self._sell(symbol, sell_qty))
        budget = cash
        for symbol in self.symbols:
            if diffs[symbol] <= BAND or budget < MIN_TRADE_USD:
                continue
            usd = min(diffs[symbol] * equity, budget)
            if usd < MIN_TRADE_USD or self._units(usd) < self.min_notional:
                continue
            orders.append(self._buy(symbol, usd))
            budget -= usd
        return orders[: self.max_orders]


def run(stdin=None, stdout=None):
    """Speak bars-replay/v1 until the done message."""
    src = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    bot = None
    for line in src:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    run()
