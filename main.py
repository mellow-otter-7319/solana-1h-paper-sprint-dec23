"""Oversold-bounce bot for the Solana 1H bar paper sprint (bars-replay/v1).

Strategy (long only, deterministic, standard library only):
  - Track hourly closes for every symbol in the universe.
  - Entry: simple 14-bar RSI below 26 (deeply oversold). When several symbols
    qualify on the same bar, take the most oversold first, at most 4 open
    positions, each sized at 24% of equity (inside the 25% weight cap).
  - Exit (whole position): RSI back above 55, +3% take-profit, -3% stop-loss,
    or 18 bars held, whichever comes first. A symbol then cools down for
    3 bars before it can be bought again.
  - Sells are sent on their own bar; buys wait for the next bar so sale
    proceeds are actually in cash (the harness never funds a same-reply buy
    from a same-reply sell).
  - Inactivity fallback: if no buy has fired for 36 tradable bars, the entry
    threshold relaxes to RSI below 34 at half size, so a quiet tape still
    produces trades instead of sitting in cash for the whole window.

Rationale: on hourly Solana-ecosystem bars the round-trip cost (fees,
modelled slippage and pool impact) is a few dozen basis points, while
hourly volatility is around 1%. Chasing breakouts pays that cost repeatedly
for moves that often reverse within a day; buying only deep oversold
readings and selling into the bounce harvests the reversal with far fewer
trades. Parameters were sanity-checked on the kit's dev window and on a
return-mirrored copy of it (an uptrend of the same shape), not fitted to a
single path.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

RSI_BARS = 14
ENTRY_RSI = 26.0
RELAXED_ENTRY_RSI = 34.0
RELAX_AFTER_BARS = 36
EXIT_RSI = 55.0
TAKE_PROFIT = 0.03
STOP_LOSS = 0.03
MAX_HOLD_BARS = 18
COOLDOWN_BARS = 3
MAX_POSITIONS = 4
POSITION_FRACTION = 0.24
RELAXED_FRACTION = 0.12
BUY_MAX_SLIPPAGE_BPS = 300
SELL_MAX_SLIPPAGE_BPS = 1000

closes = {}        # symbol -> list of closes (ints at price_scale), one per batch
entry_close = {}   # symbol -> close on the bar the buy was decided
entry_seq = {}     # symbol -> seq the fill was expected (decision seq + 1)
cooldown_until = {}  # symbol -> first seq it may be bought again
bars_since_buy = 0


def rsi(symbol):
    """Simple-average RSI over the last RSI_BARS close-to-close changes."""
    xs = closes.get(symbol) or []
    if len(xs) <= RSI_BARS:
        return None
    gains = 0
    losses = 0
    for j in range(len(xs) - RSI_BARS, len(xs)):
        diff = xs[j] - xs[j - 1]
        if diff > 0:
            gains += diff
        else:
            losses -= diff
    if losses == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + gains / losses)


def on_batch(state, batch):
    global bars_since_buy
    seq = batch["seq"]
    for info in state.hello["symbols"]:
        symbol = info["symbol"]
        close = state.close(symbol)
        if close is not None:
            closes.setdefault(symbol, []).append(close)

    if state.warming_up:
        return []

    # Exits first, on their own bar.
    sells = []
    for symbol in sorted(state.positions):
        close = state.close(symbol)
        if close is None:
            continue
        reference = entry_close.get(symbol, close)
        change = close / reference - 1.0 if reference else 0.0
        age = seq - entry_seq.get(symbol, seq)
        reading = rsi(symbol)
        if (
            (reading is not None and reading > EXIT_RSI)
            or change > TAKE_PROFIT
            or change < -STOP_LOSS
            or age >= MAX_HOLD_BARS
        ):
            sells.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": state.positions[symbol].qty,
                    "max_slippage_bps": SELL_MAX_SLIPPAGE_BPS,
                }
            )
            cooldown_until[symbol] = seq + COOLDOWN_BARS
    if sells:
        return sells

    # Entries: most oversold first.
    relaxed = bars_since_buy >= RELAX_AFTER_BARS
    threshold = RELAXED_ENTRY_RSI if relaxed else ENTRY_RSI
    candidates = []
    for info in state.hello["symbols"]:
        symbol = info["symbol"]
        if symbol in state.positions or seq < cooldown_until.get(symbol, 0):
            continue
        reading = rsi(symbol)
        if reading is not None and reading < threshold:
            candidates.append((reading, symbol))
    candidates.sort()

    slots = min(MAX_POSITIONS, state.hello["caps"]["max_open_positions"]) - len(state.positions)
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    orders = []
    cash_left = state.cash
    for reading, symbol in candidates:
        if len(orders) >= slots:
            break
        fraction = POSITION_FRACTION if reading < ENTRY_RSI else RELAXED_FRACTION
        notional = int(state.equity * fraction)
        notional = min(notional, state.weight_room(symbol), cash_left)
        if notional < min_notional:
            continue
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": notional,
                "max_slippage_bps": BUY_MAX_SLIPPAGE_BPS,
            }
        )
        cash_left -= notional
        entry_close[symbol] = state.close(symbol)
        entry_seq[symbol] = seq + 1

    bars_since_buy = 0 if orders else bars_since_buy + 1
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
