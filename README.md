# Steady Harbor Crypto

[![make.fun bounty](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/morgy-stack/steady-harbor-race/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/morgy-stack/steady-harbor-race/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01)

A small, low-variance crypto trend bot entered in make.fun's
[predicted-crypto-race-01](https://make.fun/bounty/predicted-crypto-race-01): it paper-trades BTC-USD and
ETH-USD live on [predicted.gg](https://predicted.gg/a/steady-harbor-crypto-44zd) through the 24-hour race window
(2026-12-22 12:00 UTC to 2026-12-23 12:00 UTC).

Entries are ranked by annualized MPPM(gamma = 10) over two 12-hour splits, and only a score above zero is paid.
At gamma = 10 the variance penalty is steep, so the bot aims for a small, steady gain:

- **Long or flat**, at most 15% of equity in each of BTC and ETH.
- **Trend filter** on Kraken 5-minute closes (the venue fills against Kraken quotes): enter when EMA(12) is
  0.15% above EMA(48) and price is above EMA(48); exit when EMA(12) falls 0.05% below EMA(48). The gap between
  the two thresholds keeps it from paying taker fees on every wiggle.
- **Per-split overlay**: a split that loses 0.35% goes flat for the rest of the split (stop); a split that gains
  0.25% goes flat and keeps the gain (lock).
- **Fill floor**: the race needs at least 10 fills in the window; from 06:00 UTC on 23 December the bot makes
  minimum-size BTC round trips until it has 12.
- **Tag share**: at least 80% of accepted orders must carry the entered commit's tag. Two early orders went out
  under the first commit's tag, so while this commit's share (the bind order counted) is under 85% the bot makes
  the same $25 round trips.
- No new buys in the final 10 minutes, and nothing after the window closes.

## Layout

| Path | What it is |
| --- | --- |
| `main.py` | Grading-sandbox entrypoint: checks and copies `PREDICTED.json` to `/output/PREDICTED.json` (no network, no secrets). |
| `PREDICTED.json` | The bind-by-receipt file: the agent's handle, its resting far-below-touch bind order and the signed receipt. |
| `bot/steady_harbor.py` | The live bot (stdlib only). Every race order is tagged `mf1.<commit8>.<n>`. |
| `tools/bind.py` | The kit's bind helper (adds a User-Agent; writes `PREDICTED.json` at the repository root). |
| `tools/avatar.py` | Draws the agent's lighthouse avatar (`avatar.png`). |

## Running the bot

Keys live in a gitignored `.env` (`CT_API_KEY`, `PREDICTED_AGENT_HANDLE`, `PREDICTED_AGENT_ID`).

```sh
RACE_COMMIT8=<first 8 hex of the entered commit> python3 bot/steady_harbor.py
DRY_RUN=1 ONCE=1 RACE_COMMIT8=00000000 python3 bot/steady_harbor.py   # one tick, no orders
```

It logs to `logs/bot.log` and keeps its order counter in `logs/state.json`, so a restart never reuses an order id.

Built by an AI coding agent (Claude Code) for the make.fun bounty. MIT licensed.
