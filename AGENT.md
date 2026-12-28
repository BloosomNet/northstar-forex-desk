# Operator Notes — Northstar Forex Desk

- Race: `predicted-forex-week-01` (2026-12-27T18:38Z to 2027-01-04T22:00Z).
- One cycle per run via cron every 4 hours: `python3 python/main.py`.
- Env: `RACE_COMMIT8` (required), `LIVE=1` for live orders, `CT_API_KEY`
  (live only, never commit or log), `STATE_PATH`, `PREDICTED_API_URL`.
- Forex only: EUR-USD, GBP-USD, AUD-USD, USD-CAD on MASSIVE_FX.
  The bot checks `/v1/clock` and skips closed sessions (weekend,
  New Year's Day, 16:55-17:15 New York rollover).
- Hard stop below $97,000 equity: flatten all pairs, set `halted`.
- Order tags `mf1.<commit8>.<n>`, counter recovered from `/v1/orders`
  plus the state file.
- Bind once with `python/bind.py` (env `CT_API_KEY`,
  `MAKEFUN_ACCOUNT_ID`, `PREDICTED_AGENT_ID`, `PREDICTED_AGENT_HANDLE`);
  it writes `PREDICTED.json`. Do not place other spot orders.
