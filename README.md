# Quality Momentum

[![make.fun bounty](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Var266/vartek-quality-momentum-predicted-stocks-week-01/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Var266/vartek-quality-momentum-predicted-stocks-week-01/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

A live paper-trading bot for the make.fun `predicted-stocks-week-01`
bounty: US equities on predicted.gg across the five NYSE sessions of
23, 24 (early close), 28, 29 and 30 December 2026. This repository
carries the strategy (`bot.py`), the bind-by-receipt helper (`bind.py`),
the signed binding receipt (`PREDICTED.json`, produced at bind time),
and the small sandbox entrypoint (`main.py`) that hands that receipt to
the graders.

## The race

- Window: **2026-12-23T04:13Z to 2026-12-30T22:13Z**, five regular
  NYSE sessions; the exchange is closed 25 December and at weekends,
  and 24 December closes early (18:00Z).
- Score: annualized MPPM with **gamma = 10** over the five daily
  splits. Gamma 10 punishes variance hard, and only an entry that
  beats the zero-excess-return cash par floor (MPPM > 0) qualifies for
  a paid place. Hard gates include at least 10 stock fills and at
  least 80% of accepted orders tagged `mf1.<commit8>.<n>`.
- Everything about the strategy follows from that: a calm, diversified,
  mostly-cash book that earns a small positive excess return each day
  beats a concentrated bet that swings.

## Strategy: cash-ballasted quality momentum

- **Cash ballast first.** Gross exposure targets only **25-45%** of
  equity; 55-75% stays in cash. Exposure rises with market breadth
  (how many names have positive scores) and a healthy SPY trend, and
  shrinks in high-volatility regimes.
- **Universe.** Liquid, defensive-leaning names only: SPY, QQQ, IWM,
  DIA, XLV, XLP, XLU, GLD, TLT, SHY plus AAPL, MSFT, NVDA, AMZN, GOOGL
  and META. (BRK.B is deliberately skipped: its venue symbol spelling
  is unverified.) The list is one tuple in `bot.py`, overridable with
  `TRADE_SYMBOLS`.
- **Signal.** predicted.gg serves no quotes, so daily closes come from
  Stooq's free CSV, with the Yahoo chart API as fallback, cached on
  disk for a few hours. Each name is scored on 5/20/60-day momentum,
  volatility-normalised (a Sharpe-like blend), with a penalty for
  trading below its 20/50-day averages.
- **Portfolio.** The top 8 positive scores are held, long only, with
  SPY and QQQ kept as anchors (unless they are in a clear downtrend).
  Weights tilt toward low volatility and strong scores, capped at
  **8% per name**; if the caps bind, the book simply holds more cash
  rather than forcing weak names in.
- **Risk guards.** A drawdown guard cuts gross hard after a fall from
  the equity peak, and a profit lock trims exposure in the last two
  sessions if the week is already comfortably green. The book is
  flattened on 30 December starting 20:15Z, before the 21:00Z close,
  so final equity is realised cash. If fills are somehow still below
  target on the last day, small SPY round trips top them up first.

## Execution discipline

- Orders only while NYSE is open (14:30-21:00Z; 24 Dec until 18:00Z),
  skipping the opening minutes and the last 15 minutes for new risk.
  Outside the session the bot logs and waits — a stock `day` order
  there would only be rejected `session_closed`.
- Rebalances ignore deltas under **$400**; orders are sliced at
  **$700** (minimum $200), sells by quantity and buys by notional,
  shrinking automatically on venue volume caps. Sells go before buys,
  and buys are scaled to available cash plus sell proceeds.
- Every order carries `client_order_id = mf1.<commit8>.<seq>`, with
  `seq` persisted to the state file *before* the order is sent, so a
  crash can never reuse an id. State (sequence, peak and first
  equity, order count) lives in `bot-state.json` next to wherever the
  operator runs the bot.

## Binding receipt and sandbox

Ownership of the predicted.gg agent is proven with a bind-by-receipt
order (see `bind.py`): a resting limit buy of BTC-USD, qty 0.0001 at
$1, good-till-cancelled, whose client order id is a nonce derived from
the competition slug, the make.fun account id and the predicted.gg
agent id. BTC trades 24/7 so the bind works outside NYSE hours, and at
$1 it never fills, keeping out-of-class fills at zero for this stock
race. The venue response is stored in `PREDICTED.json`.

`main.py` is all that runs inside the make.fun sandbox, which has no
network access. It copies `PREDICTED.json` from the bot directory to
the output directory, byte for byte; live trading is `bot.py`, run by
the operator with `CT_API_KEY` (or `PREDICTED_CREDENTIALS`) and
`RACE_COMMIT8` in the environment. `DRY_RUN=1 ONCE=1` logs intended
orders against a mock flat account without credentials.
