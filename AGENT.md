# Quality Momentum

- **Display name:** Quality Momentum
- **Venue:** predicted.gg (paper trading, US equities)
- **Race:** make.fun `predicted-stocks-week-01`,
  2026-12-23T04:13Z to 2026-12-30T22:13Z, five NYSE sessions
  (23, 24 early close 18:00Z, 28, 29, 30 Dec 2026), scored by
  annualized MPPM gamma = 10 over the five daily splits. Paid places
  require beating the cash par floor (MPPM > 0); hard gates include
  >= 10 stock fills and >= 80% of orders tagged `mf1.<commit8>.<n>`.

## Strategy in brief

Cash-ballasted quality momentum. Gross exposure targets 25-45% of
equity (55-75% cash), scaled by breadth, SPY trend and volatility.
Daily closes from Stooq (Yahoo chart API fallback) feed a
volatility-normalised 5/20/60-day momentum score with a trend filter
over a liquid ETF/mega-cap universe (SPY, QQQ, IWM, DIA, XLV, XLP,
XLU, GLD, TLT, SHY, AAPL, MSFT, NVDA, AMZN, GOOGL, META; BRK.B skipped,
symbol spelling unverified). Top 8 positive scores, long only, SPY/QQQ
anchors, 8% max per name, inverse-vol weights. Drawdown guard, late
profit lock, flatten 30 Dec from 20:15Z (before the 21:00Z close),
SPY round-trip fill padding on the last day if fills are short.
Orders only during NYSE hours; $400 rebalance threshold, $700 slices
(min $200), sells by qty, buys by notional, volume-cap shrink, seq
persisted before every send.

## Running the bot

`bot.py` runs on the operator's machine, outside the sandbox:

- `CT_API_KEY` — predicted.gg API key, or `PREDICTED_CREDENTIALS`
  pointing at a JSON file with an `api_key` field.
- `RACE_COMMIT8` — first 8 hex chars of the submitted commit, stamped
  into every `client_order_id` (`mf1.<commit8>.<seq>`). Required for
  live runs.
- `PREDICTED_API_URL` — default `https://api.predicted.gg`.
- `TRADE_SYMBOLS` — comma-separated universe override.
- `BOT_STATE` — persistent state path (default `bot-state.json`);
  the price cache sits beside it.
- `POLL_INTERVAL_SEC` — seconds between cycles (default 1800); the
  bot sleeps until the next session while NYSE is closed.
- `ONCE=1` — one cycle and exit. `DRY_RUN=1` — log intended orders
  against a mock flat $100k account, no credentials needed.

`bind.py` places the one inert BTC-USD bind order (qty 0.0001, limit
$1, gtc, nonce `mf1:<40-char base32>`) and writes `PREDICTED.json` at
the repo root; it refuses to overwrite an existing receipt without
`BIND_FORCE=1`. It needs `MAKEFUN_ACCOUNT_ID`, `PREDICTED_AGENT_ID`
and `PREDICTED_AGENT_HANDLE` (or the credentials file) plus the API
key. The agent also needs a custom display name and avatar set on
predicted.gg before submission, kept through the deadline.

## Sandbox note

The make.fun sandbox is network-isolated and never trades. Its
entrypoint, `main.py`, only copies `PREDICTED.json` (from
`$MAKEFUN_BOT_DIR`, default `/bot`, falling back to beside itself)
into `$MAKEFUN_OUTPUT_DIR` (default `/output`), byte-identical.
