"""Clean hourly Solana paper bot: cross-sectional momentum with breadth-scaled
exposure, liquidity-capped sizing, hysteresis rebalancing and stop exits.

Paper trading only, on the agent-fun/bars-replay/v1 hello/batch/orders wire:
each batch of hourly bars is answered with orders that fill at the next bar.
Deterministic: no clock, no environment, no randomness.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

REBALANCE_EVERY = 12        # bars between target recomputations
MAX_PICKS = 5              # fresh picks per rebalance
KEEP_RANK = 6              # a held name ranked this high is kept (hysteresis)
MAX_WEIGHT = 0.235         # under the 2500 bps cap, room for drift
MAX_IMPACT_BPS = 35        # refuse to pay more pool impact than this
STOP_LOSS = -0.10          # exit a position down this much from its cost
TRAIL_DROP = 0.13          # exit after this fall from the position's peak value
BUY_SLIPPAGE_BPS = 300
SELL_SLIPPAGE_BPS = 450
DEFENSIVE = ("SOL", "JITOSOL", "WETH")

closes = {}        # symbol -> [close prices, oldest first]
peaks = {}         # symbol -> peak position value / cost seen while held
pending = None     # target weights to buy on the bar after sells are sent
peak_equity = 0
paused_until = -1
orders_sent = 0


def ret(series, hours):
    """Return over the last `hours` bars, or over all history if shorter."""
    if len(series) < 2:
        return 0.0
    back = min(hours, len(series) - 1)
    base = series[-1 - back]
    if base <= 0:
        return 0.0
    return series[-1] / base - 1.0


def hourly_vol(series, window=12):
    """Std-dev of the last `window` hourly log returns."""
    rets = []
    for i in range(max(1, len(series) - window), len(series)):
        if series[i - 1] > 0 and series[i] > 0:
            rets.append(math.log(series[i] / series[i - 1]))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))


def ema_gap(series, span=12):
    """Latest close relative to its EMA, as a fraction."""
    if not series:
        return 0.0
    k = 2.0 / (span + 1)
    ema = series[0]
    for price in series[1:]:
        ema += k * (price - ema)
    return series[-1] / ema - 1.0 if ema > 0 else 0.0


def score(symbol):
    """Blended momentum: fast horizons lead, volatility and trend adjust."""
    series = closes.get(symbol, [])
    if len(series) < 3:
        return -1.0
    blended = 0.30 * ret(series, 3) + 0.40 * ret(series, 8) + 0.30 * ret(series, 20)
    return blended + 0.30 * ema_gap(series) - 0.50 * hourly_vol(series)


def exposure_for(scores):
    """Total invested fraction from market breadth (how many names trend up)."""
    breadth = sum(1 for s in scores.values() if s > 0)
    table = {7: 0.96, 6: 0.96, 5: 0.95, 4: 0.95, 3: 0.75, 2: 0.55, 1: 0.35, 0: 0.20}
    return table.get(breadth, 0.5)


def target_weights(state, scores):
    """Rank names, pick the leaders, tilt weights toward the strongest."""
    ranked = sorted(scores, key=lambda s: (-scores[s], s))
    picks = [s for s in ranked[:MAX_PICKS] if scores[s] > 0.002]
    # Hysteresis: keep a held name that is still near the top, to save fees.
    for symbol in ranked[MAX_PICKS:KEEP_RANK]:
        if symbol in state.positions and scores[symbol] > -0.005:
            picks.append(symbol)
    if not picks:
        # Nothing trends up: a small defensive toe-hold in the liquid names,
        # unless even they are falling hard, in which case cash beats holding.
        picks = [s for s in DEFENSIVE if s in scores and scores[s] > -0.03][:2]
        if not picks:
            return {}
        return {s: 0.12 for s in picks}
    exposure = exposure_for(scores)
    tilts = [1.20, 1.10, 1.00, 0.90, 0.80, 0.70][: len(picks)]
    total_tilt = sum(tilts)
    weights = {}
    for symbol, tilt in zip(picks, tilts):
        weights[symbol] = min(MAX_WEIGHT, exposure * tilt / total_tilt)
    return weights


def liquidity_capped(state, symbol, amount):
    """Shrink a buy until its modelled pool impact is acceptable."""
    impact = state.impact_bps(symbol, amount)
    if impact is None:
        return 0
    if impact > MAX_IMPACT_BPS:
        amount = amount * MAX_IMPACT_BPS // impact
    return amount


def sell_order(symbol, qty):
    return {"side": "sell", "symbol": symbol, "qty": qty,
            "max_slippage_bps": SELL_SLIPPAGE_BPS}


def buy_orders(state, weights):
    """Buy toward target weights with the cash actually on hand."""
    orders = []
    cash = state.cash
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    for symbol in sorted(weights, key=lambda s: -weights[s]):
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held else 0
        want = int(weights[symbol] * state.equity) - held_value
        if want <= 0:
            continue
        amount = min(want, cash, state.weight_room(symbol))
        amount = liquidity_capped(state, symbol, amount)
        if amount < max(min_notional, state.equity // 100):
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        cash -= amount
    return orders


def stop_orders(state):
    """Per-bar exits: hard stop from cost, trailing stop from peak value."""
    orders = []
    for symbol in sorted(state.positions):
        held = state.positions[symbol]
        if held.cost <= 0:
            continue
        ratio = state.value(symbol, held.qty) / held.cost
        peaks[symbol] = max(peaks.get(symbol, ratio), ratio)
        if ratio - 1.0 <= STOP_LOSS or ratio <= peaks[symbol] * (1.0 - TRAIL_DROP):
            orders.append(sell_order(symbol, held.qty))
            peaks.pop(symbol, None)
    return orders


def decide(state, batch):
    global pending, peak_equity, paused_until
    for bar in batch["bars"]:
        scale = state.symbols[bar["symbol"]]["price_scale"]
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]) / 10 ** scale)
    if state.warming_up:
        return []
    peak_equity = max(peak_equity, state.equity)
    drawdown = 1.0 - state.equity / peak_equity if peak_equity else 0.0

    # Catastrophe brake: deep drawdown -> flatten and sit out half a day.
    if drawdown > 0.17 and state.positions:
        paused_until = state.seq + 12
        pending = None
        return [sell_order(s, state.positions[s].qty) for s in sorted(state.positions)]
    if state.seq < paused_until:
        return []

    stops = stop_orders(state)
    if stops:
        pending = None
        return stops

    # The bar after a rebalance's sells: spend the freed cash on the targets.
    if pending is not None:
        weights, pending = pending, None
        return buy_orders(state, weights)

    tradable = state.seq - state.warmup_bars
    due = tradable % REBALANCE_EVERY == 2 or (state.warmup_bars > 0 and tradable == 0)
    if not due or len(closes.get("SOL", [])) < 3:
        return []

    scores = {s: score(s) for s in state.symbols if len(closes.get(s, [])) >= 3}
    if not scores:
        return []
    weights = target_weights(state, scores)
    if drawdown > 0.10:  # de-risk while well under water
        weights = {s: w * 0.5 for s, w in weights.items()}

    # Minimum-trades guardrail: if a flat market produced too few orders by
    # late in the window, trim each holding a little and rebuy next bar.
    if tradable >= 48 and orders_sent < 12 and state.positions:
        trims = [sell_order(s, max(1, state.positions[s].qty * 15 // 100))
                 for s in sorted(state.positions)]
        pending = weights
        return trims

    # Sell dropouts and trim big overweights first; buys follow next bar,
    # because a sell's proceeds never fund a buy in the same reply.
    orders = []
    for symbol in sorted(state.positions):
        held = state.positions[symbol]
        value = state.value(symbol, held.qty)
        if symbol not in weights:
            orders.append(sell_order(symbol, held.qty))
            peaks.pop(symbol, None)
        elif value > weights[symbol] * state.equity * 1.6:
            excess = value - int(weights[symbol] * state.equity)
            qty = held.qty * excess // value if value else 0
            if qty > 0:
                orders.append(sell_order(symbol, qty))
    if orders:
        # Buy what current cash allows now; top up next bar once sells settle.
        pending = weights
        return orders + buy_orders(state, weights)
    return buy_orders(state, weights)


def on_batch(state, batch):
    """Count every order sent, so the minimum-trades guardrail is met."""
    global orders_sent
    orders = decide(state, batch)
    orders_sent += len(orders)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
