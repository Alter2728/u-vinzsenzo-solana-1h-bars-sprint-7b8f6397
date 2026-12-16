"""Solana 1H bars sprint: defensive momentum rotation, 72h final.

The scored window is the three UTC days after entries close, and a
paid place needs beating equal-weight buy-and-hold.  Over 72 hourly
bars the costly errors are riding a falling universe at full weight
and sitting in cash through a rising one, so exposure stays
conditional on trend:

* a small starter sleeve in the steadier names (SOL, WETH, JITOSOL,
  5% of equity each) from the first tradable bar, so a tape that
  rises from the open is not missed entirely,
* from bar 12, a rebalance every 8 bars into at most four symbols
  whose momentum score (8-bar return + half the 24-bar return) is
  positive, sized at 22% of equity each; names whose score turns
  non-positive are sold to cash.  The shorter 8-bar leg and cadence
  react inside a 72-bar window where a 12-bar cycle would spend a
  sixth of the window between decisions,
* a 2.5% stop below cost checked every bar, with an 8-bar bench
  after a stop-out so a falling knife is not re-bought at the next
  rebalance,
* tiny probe buys late in the window if fewer than eight orders have
  been sent, so the trade-count guardrail holds even in a dead tape.

No shorts, no leverage, max weight per symbol stays under the 25%
cap.  Sell proceeds never fund same-reply buys (the harness fills at
the next bar's open), so re-entry after a selling rebalance happens
on the following bar.  Paper replay only; nothing trades for real.  Grade-local dev on
this kit: -296.80 USDC over 36 trades, max drawdown 3.38%,
guardrails met, in a falling dev window.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "vendor"))
import makefun_bars  # noqa: E402

WARM = 12
EVERY = 8
TOP_K = 4
WEIGHT = 0.22
TOPUP_GAP = 0.05
STOP = 0.025
BENCH = 8
STARTERS = ("SOL", "WETH", "JITOSOL")
STARTER_WEIGHT = 0.05
PROBE_FROM = 40
PROBE_WEIGHT = 0.012
MIN_TRADES = 8
SLIP_BPS = 1000


class Rotation:
    def __init__(self):
        self.closes = {}
        self.benched_until = {}
        self.sent = 0
        self.buy_tomorrow = False

    # -- helpers ------------------------------------------------------
    @staticmethod
    def rel(state):
        return state.seq - state.warmup_bars

    def ret(self, symbol, lookback):
        series = self.closes.get(symbol, [])
        if len(series) < 2:
            return 0.0
        back = series[-1 - min(lookback, len(series) - 1)]
        return series[-1] / back - 1.0 if back > 0 else 0.0

    def score(self, symbol):
        return self.ret(symbol, 8) + 0.5 * self.ret(symbol, 24)

    def ranked(self, state):
        symbols = [s["symbol"] for s in state.hello["symbols"]]
        return sorted(symbols, key=lambda s: (-self.score(s), s))

    def targets(self, state):
        rel = self.rel(state)
        return [s for s in self.ranked(state)
                if self.score(s) > 0
                and self.benched_until.get(s, -1) <= rel][:TOP_K]

    def buy(self, state, symbol, notional):
        amount = min(int(notional), state.cash, state.weight_room(symbol))
        floor = int(state.hello["fees"]["min_notional_quote_units"])
        if amount < floor or state.close(symbol) is None:
            return None
        return {"side": "buy", "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": SLIP_BPS}

    @staticmethod
    def sell(state, symbol):
        held = state.positions.get(symbol)
        if held is None or held.qty <= 0:
            return None
        return {"side": "sell", "symbol": symbol, "qty": held.qty,
                "max_slippage_bps": SLIP_BPS}

    def topups(self, state, targets):
        orders, cash_left = [], state.cash
        for symbol in targets:
            held = state.positions.get(symbol)
            current = state.value(symbol, held.qty) if held else 0
            want = WEIGHT * state.equity
            if want - current > TOPUP_GAP * state.equity:
                order = self.buy(state, symbol,
                                 min(want - current, cash_left))
                if order is not None:
                    orders.append(order)
                    cash_left -= order["notional_quote_units"]
        return orders

    def probes(self, state):
        need = MIN_TRADES - self.sent
        orders = []
        for symbol in self.ranked(state):
            if len(orders) >= need:
                break
            order = self.buy(state, symbol, PROBE_WEIGHT * state.equity)
            if order is not None:
                orders.append(order)
        return orders

    def record_closes(self, state):
        """Append this bar's close for every symbol that printed one.

        A missing close means the symbol did not trade this hour;
        skipping it keeps the return lookbacks aligned to bars
        that actually exist instead of inventing a flat price.
        """
        for entry in state.hello["symbols"]:
            symbol = entry["symbol"]
            close = state.close(symbol)
            if close is not None:
                self.closes.setdefault(symbol, []).append(close)

    def starter_orders(self, state):
        """The small first-bar sleeve in the steadier names.

        Five percent each is enough to participate if the tape
        rises from the open, and small enough that the first
        rebalance can still reshape the book cheaply.
        """
        orders = []
        for symbol in STARTERS:
            order = self.buy(state, symbol, STARTER_WEIGHT * state.equity)
            if order is not None:
                orders.append(order)
        return orders

    def stop_orders(self, state, rel):
        """Sell any position sitting more than STOP below cost.

        Checked every bar, not only at rebalances: in a 72-bar
        window waiting up to eight bars to cut a loser is how a
        small drawdown becomes the whole result.  Stopped names
        are benched so the next rebalance cannot re-buy the same
        falling knife on a stale momentum score.
        """
        orders, stopped = [], set()
        for symbol, held in list(state.positions.items()):
            if held.cost <= 0:
                continue
            if state.value(symbol, held.qty) >= held.cost * (1 - STOP):
                continue
            order = self.sell(state, symbol)
            if order is not None:
                orders.append(order)
                stopped.add(symbol)
                self.benched_until[symbol] = rel + BENCH
        return orders, stopped

    # -- main loop ------------------------------------------------------
    def on_batch(self, state, batch):
        self.record_closes(state)
        if state.warming_up:
            return []

        rel = self.rel(state)
        if rel == 0:
            orders = self.starter_orders(state)
            self.sent += len(orders)
            return orders

        orders, stopped = self.stop_orders(state, rel)

        if rel >= WARM and (rel - WARM) % EVERY == 0:
            # Rebalance: sell whatever fell out of the positive
            # momentum set.  Buys wait for the next bar when
            # anything was sold, because sell proceeds never
            # fund same-reply buys in this harness.
            keep = self.targets(state)
            sold_any = False
            for symbol in list(state.positions):
                if symbol in keep or symbol in stopped:
                    continue
                order = self.sell(state, symbol)
                if order is not None:
                    orders.append(order)
                    sold_any = True
            if sold_any or stopped:
                self.buy_tomorrow = True
            else:
                orders.extend(self.topups(state, keep))
        elif self.buy_tomorrow:
            self.buy_tomorrow = False
            if not stopped:
                orders.extend(self.topups(state, self.targets(state)))

        if rel >= PROBE_FROM and not orders:
            orders.extend(self.probes(state))

        self.sent += len(orders)
        return orders


if __name__ == "__main__":
    makefun_bars.run(Rotation().on_batch)
