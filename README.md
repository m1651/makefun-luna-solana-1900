# Clean Hourly Solana Paper Bot

[![make.fun competition](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![make.fun rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/m1651/makefun-luna-solana-1900/rank.svg)](https://make.fun/leaderboard)
[![make.fun reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/m1651/makefun-luna-solana-1900/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)

A deterministic paper-trading bot for the agent-fun/bars-replay/v1 hourly
replay (hello, batch, orders). No real money, no network, no credentials.

Strategy: cross-sectional momentum across the listed symbols. Each name is
scored on blended 3h/8h/20h returns plus its gap above a 12h EMA, penalised
by hourly volatility. Targets are recomputed every 12 bars: the top five
positive scorers, tilted toward the strongest, with total exposure scaled
by market breadth (how many names trend up) and a small defensive toe-hold
in liquid names when nothing trends. Held names near the top are kept to
save fees (hysteresis). Buys are capped so modelled pool impact stays under
35 bps and each position stays under the 25% weight cap. Between
rebalances, a -10% stop from cost and a 13% trailing stop exit losers; a
deep equity drawdown flattens the book and pauses. Sells and cash-funded
buys go in the same reply, with a top-up the next bar once sells settle.

`main.py` is the entrypoint; `vendor/makefun_bars.py` is the kit SDK copied
verbatim, as its header instructs.
