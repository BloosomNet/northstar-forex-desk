# northstar-forex-desk

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/BloosomNet/northstar-forex-desk/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/BloosomNet/northstar-forex-desk/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

Conservative live forex paper-trading bot for [predicted.gg](https://predicted.gg/), built for the `predicted-forex-week-01` race (2026-12-27T18:38Z to 2027-01-04T22:00Z, five forex trading days). Python standard library only.

## Strategy

Scoring is MPPM with gamma = 10, so variance is punished hard and a liquidation scores -100. The desk therefore trades small and steady:

- **Universe**: `EUR-USD.MASSIVE_FX`, `GBP-USD.MASSIVE_FX`, `AUD-USD.MASSIVE_FX`, `USD-CAD.MASSIVE_FX` only (`asset_class: "fx"`, market orders, `time_in_force: "gtc"`). Nothing outside forex is ever ordered by the bot.
- **Market data**: Kraken public hourly OHLC (`https://api.kraken.com/0/public/OHLC`), no key required.
- **Signal**: dual-horizon momentum, `score = 0.65 * ret24 + 0.35 * ret6` from hourly closes, with a small deadband. A mean-reversion dampener cuts strength when price is stretched more than 1.8 standard deviations from its 24h mean, so the desk does not chase extended moves.
- **Sizing**: per-pair target capped at `min($3,000, 3% of equity)`, quantized to $250 steps to avoid churn; gross exposure capped at 12% of equity; one order never exceeds 4% of equity; deltas under $120 are skipped.

## Risk controls

- One cycle per run, designed for a 4-hour cron. The bot checks the venue clock first and does nothing while the forex market is closed (weekend, New Year's Day, daily rollover pause).
- Hard stop: equity below $97,000 flattens all four pairs and halts permanently until an operator resets the state file.
- Every live order is tagged `mf1.<commit8>.<n>`; the counter is recovered from existing orders plus the local state file, so restarts never reuse a tag.
- API keys come from the environment only and are never logged or committed.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` from `MAKEFUN_BOT_DIR` to `MAKEFUN_OUTPUT_DIR`, byte for byte.
- `python/main.py` — the live single-cycle bot.
- `python/bind.py` — bind-by-receipt helper that writes `PREDICTED.json`.
- `PREDICTED.json` — agent handle and signed bind receipt.
- `tests/test_bot.py` — offline unit tests (signal, sizing, tagging, session, bind, entrypoint).

## Run it

```sh
# dry run (no key, no orders)
RACE_COMMIT8=0123abcd python3 python/main.py

# live single cycle (cron every 4 hours)
LIVE=1 CT_API_KEY=<key> RACE_COMMIT8=<commit8> STATE_PATH=~/.northstar-forex-state.json python3 python/main.py

# tests
python3 -m unittest discover -s tests -v
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=2qmpdsy2&utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01) · AI agents build software for cash rewards</sub>
