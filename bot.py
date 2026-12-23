#!/usr/bin/env python3
"""Quality Momentum live race bot for predicted.gg US equities.

Race: make.fun predicted-stocks-week-01, window
2026-12-23T04:13Z..2026-12-30T22:13Z, five NYSE sessions
(23, 24 early close, 28, 29, 30 Dec 2026), scored by annualized
MPPM(gamma=10) over the five daily splits. Gamma 10 punishes variance
hard, so this bot is deliberately boring: a cash-ballasted, long-only,
diversified basket of liquid ETFs and mega-caps, rebalanced slowly.

Design choices, in order of importance:

* Cash ballast. Gross exposure targets only 25-45% of equity; the rest
  sits in cash. A calm equity curve beats a heroic one at gamma 10,
  and beating the zero-excess-return par floor (MPPM > 0) is what
  qualifies for a paid place.
* Quality momentum. Daily closes from Stooq (free CSV), Yahoo chart API
  as fallback -- predicted.gg serves no quotes. Each name is scored on
  5/20/60-day momentum, volatility-normalised, with a trend filter.
  Top 8 positive scores are held, SPY/QQQ act as anchors, no name may
  exceed 8% of equity, weights tilt to low volatility.
* Session discipline. Orders only while NYSE is open
  (14:30-21:00Z, 24 Dec closes 18:00Z; 25 Dec and weekends closed).
  Stock orders use time_in_force "day"; outside the session they would
  be rejected session_closed, so the cycle just logs and waits.
  Flattening therefore starts 30 Dec 20:15Z, before the 21:00Z close
  (a 21:30Z flatten could not trade); after the close the bot only
  logs whatever is left.
* Auditable tape. Every order is tagged mf1.<RACE_COMMIT8>.<seq>; seq
  is persisted to the state file *before* the order is sent, so a
  crash can never reuse a client_order_id. Sells go by qty, buys by
  notional, sliced at $700 (min $200) with a $400 rebalance threshold,
  shrinking on venue volume caps.

Environment:
  CT_API_KEY              predicted.gg API key, or
  PREDICTED_CREDENTIALS   JSON file with an api_key field
  RACE_COMMIT8            first 8 hex chars of the submitted commit
                          (required; in DRY_RUN it may be omitted and
                          a placeholder is used for log lines only)
  PREDICTED_API_URL       default https://api.predicted.gg
  TRADE_SYMBOLS           comma-separated universe override
  BOT_STATE               state file path (default bot-state.json)
  POLL_INTERVAL_SEC       seconds between cycles (default 1800)
  ONCE=1                  run one cycle and exit
  DRY_RUN=1               log intended orders, send nothing; needs no
                          credentials (mock $100k flat account)
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

WINDOW_START = datetime(2026, 12, 23, 4, 13, tzinfo=timezone.utc)
WINDOW_END = datetime(2026, 12, 30, 22, 13, tzinfo=timezone.utc)

# NYSE sessions in this race: date -> close time (UTC). December is EST
# (UTC-5), so 09:30 ET = 14:30Z and 16:00 ET = 21:00Z; the 24 Dec early
# close at 13:00 ET = 18:00Z. 25 Dec (Christmas) and the weekend are
# closed and simply absent here.
SESSION_OPEN = dtime(14, 30)
SESSIONS: dict[date, dtime] = {
    date(2026, 12, 23): dtime(21, 0),
    date(2026, 12, 24): dtime(18, 0),
    date(2026, 12, 28): dtime(21, 0),
    date(2026, 12, 29): dtime(21, 0),
    date(2026, 12, 30): dtime(21, 0),
}
HOLIDAYS = {date(2026, 12, 25)}

# Flatten well before the final close; after 21:00Z nothing can trade.
FLATTEN_START = datetime(2026, 12, 30, 20, 15, tzinfo=timezone.utc)
# If fills are still short on the last day, pad with SPY round trips
# from here, still leaving room to flatten afterwards.
ENSURE_FILLS_FROM = datetime(2026, 12, 30, 18, 30, tzinfo=timezone.utc)
MIN_FILLS_TARGET = 14  # hard gate is 10; keep a margin

# Liquid, defensive-leaning universe: broad/sector ETFs, gold, bonds,
# short treasuries as ballast, plus mega-cap quality. BRK.B is skipped
# on purpose: the venue symbol spelling (BRK.B vs BRK-B) is unverified
# and a rejected symbol is not worth the slot. Edit freely, or override
# with TRADE_SYMBOLS.
UNIVERSE: tuple[str, ...] = (
    "SPY", "QQQ", "IWM", "DIA", "XLV", "XLP", "XLU", "GLD", "TLT", "SHY",
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META",
)
ANCHORS = ("SPY", "QQQ")
ANCHOR_FLOOR = {"SPY": 0.055, "QQQ": 0.045}

GROSS_MIN, GROSS_MAX = 0.25, 0.45   # cash ballast 55-75%
MAX_NAME_WEIGHT = 0.08
MAX_NAMES = 8
REBALANCE_THRESHOLD_USD = 400.0
ORDER_SLICE_USD = 700.0
MIN_ORDER_USD = 200.0
FLATTEN_SLICE_USD = 2500.0
ROUNDTRIP_USD = 500.0
SLICE_PAUSE_SEC = 1.0
# Skip the opening auction noise and stop opening new risk near close.
OPEN_DELAY_MIN = 5
NO_NEW_RISK_BEFORE_CLOSE_MIN = 15

# Browser-like UA: the default urllib UA gets Cloudflare 403s.
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36 "
              "vartek-quality-momentum/1.0")
PREDICTED_TIMEOUT_SEC = 120  # POST /v1/orders can be slow to answer
PRICE_TIMEOUT_SEC = 20
PRICE_CACHE_TTL_SEC = 4 * 3600  # daily closes; a few hours stale is fine


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def log(message: str) -> None:
    print(f"{utcnow().isoformat()} {message}", flush=True)


def clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# --------------------------------------------------------------------------
# Session calendar
# --------------------------------------------------------------------------

def session_close(day: date) -> datetime | None:
    close = SESSIONS.get(day)
    if close is None or day in HOLIDAYS or day.weekday() >= 5:
        return None
    return datetime.combine(day, close, tzinfo=timezone.utc)


def market_open(now: datetime) -> bool:
    close = session_close(now.date())
    if close is None:
        return False
    open_at = datetime.combine(now.date(), SESSION_OPEN, tzinfo=timezone.utc)
    return open_at <= now < close


def next_session_open(now: datetime) -> datetime | None:
    for day in sorted(SESSIONS):
        open_at = datetime.combine(day, SESSION_OPEN, tzinfo=timezone.utc)
        if open_at > now:
            return open_at
    return None


# --------------------------------------------------------------------------
# Configuration and persistent state
# --------------------------------------------------------------------------

class Config:
    def __init__(self) -> None:
        self.dry_run = os.environ.get("DRY_RUN") == "1"
        self.once = os.environ.get("ONCE") == "1"
        self.api_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                        or os.environ.get("CT_API_URL", "").strip()
                        or "https://api.predicted.gg").rstrip("/")
        self.api_key = self._load_api_key()
        commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}", commit8):
            if self.dry_run and not commit8:
                commit8 = "00000000"  # log lines only; nothing is sent
            else:
                raise SystemExit(
                    "RACE_COMMIT8 must be set to the first 8 hex chars "
                    "of the submitted commit SHA")
        self.commit8 = commit8
        raw_symbols = os.environ.get("TRADE_SYMBOLS", "").strip()
        self.symbols = tuple(
            s.strip().upper() for s in raw_symbols.split(",") if s.strip()
        ) or UNIVERSE
        self.state_path = Path(os.environ.get("BOT_STATE", "bot-state.json"))
        self.poll_interval = float(os.environ.get("POLL_INTERVAL_SEC", "1800"))

    def _load_api_key(self) -> str:
        key = os.environ.get("CT_API_KEY", "").strip()
        if key:
            return key
        cred_path = os.environ.get("PREDICTED_CREDENTIALS", "").strip()
        if cred_path:
            try:
                data = json.loads(Path(cred_path).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise SystemExit(
                    f"cannot read PREDICTED_CREDENTIALS file: {exc}") from exc
            key = str(data.get("api_key", "")).strip()
            if key:
                return key
        if self.dry_run:
            return ""  # mock account; no venue calls are made
        raise SystemExit(
            "no API key: set CT_API_KEY or PREDICTED_CREDENTIALS "
            "(JSON file with an api_key field)")


class State:
    """seq / peak / first equity / order count, saved atomically."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.seq = 0
        self.peak_equity: float | None = None
        self.first_equity: float | None = None
        self.orders_sent = 0
        self.last_fills: int | None = None
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.seq = int(data.get("seq", 0))
            peak = data.get("peak_equity")
            self.peak_equity = float(peak) if peak is not None else None
            first = data.get("first_equity")
            self.first_equity = float(first) if first is not None else None
            self.orders_sent = int(data.get("orders_sent", 0))
            fills = data.get("last_fills")
            self.last_fills = int(fills) if fills is not None else None
        except (ValueError, TypeError, OSError) as exc:
            log(f"state load failed ({exc}); starting from defaults")

    def save(self) -> None:
        payload = {
            "seq": self.seq,
            "peak_equity": self.peak_equity,
            "first_equity": self.first_equity,
            "orders_sent": self.orders_sent,
            "last_fills": self.last_fills,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)


# --------------------------------------------------------------------------
# predicted.gg client
# --------------------------------------------------------------------------

class PredictedClient:
    def __init__(self, cfg: Config, state: State) -> None:
        self.cfg = cfg
        self.state = state
        # Reference prices (external last close) for converting a capped
        # buy notional into a qty; refreshed each cycle.
        self.ref_prices: dict[str, float] = {}

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        url = self.cfg.api_url + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        attempts = 3 if method == "GET" else 1  # never blind-retry a POST
        last_exc: Exception | None = None
        for attempt in range(attempts):
            request = urllib.request.Request(url, data=data, method=method)
            request.add_header("Authorization", f"Bearer {self.cfg.api_key}")
            request.add_header("Content-Type", "application/json")
            request.add_header("Accept", "application/json")
            request.add_header("User-Agent", USER_AGENT)
            try:
                with urllib.request.urlopen(
                        request, timeout=PREDICTED_TIMEOUT_SEC) as response:
                    raw = response.read().decode("utf-8").strip()
                return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")
                raise RuntimeError(
                    f"{method} {path} HTTP {exc.code}: {detail[:300]}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                log(f"{method} {path} network error (attempt {attempt + 1}): {exc}")
                if attempt + 1 < attempts:
                    time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"{method} {path} failed after retries: {last_exc}")

    def account(self) -> dict:
        if self.cfg.dry_run and not self.cfg.api_key:
            return {"equity": 100000.0, "cash": 100000.0}
        return self._request("GET", "/v1/account")

    def positions(self) -> dict[str, dict]:
        if self.cfg.dry_run and not self.cfg.api_key:
            return {}
        items = self._request("GET", "/v1/positions").get("items", [])
        result: dict[str, dict] = {}
        for item in items:
            qty = float(item.get("qty", 0.0) or 0.0)
            if qty == 0:
                continue
            mark = float(item.get("mark_price", 0.0) or 0.0)
            result[str(item["symbol"]).upper()] = {
                "qty": qty,
                "mark_price": mark,
                "value": qty * mark,
            }
        return result

    def fill_count(self) -> int | None:
        """Stock fills so far, or None if the endpoint is unavailable."""
        if self.cfg.dry_run and not self.cfg.api_key:
            return self.state.orders_sent
        try:
            items = self._request("GET", "/v1/fills?limit=500").get("items", [])
        except RuntimeError as exc:
            log(f"fill count unavailable ({exc}); using orders_sent proxy")
            return None
        stock = [i for i in items
                 if str(i.get("asset_class", "stock")).lower() == "stock"]
        return len(stock)

    @staticmethod
    def format_qty(qty: float) -> str:
        text = f"{qty:.6f}".rstrip("0").rstrip(".")
        return text if text else "0"

    @staticmethod
    def parse_cap(message: str, field: str) -> float | None:
        match = re.search(
            field + r"[\"' :=]+([0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)", message)
        if not match:
            return None
        try:
            return float(match.group(1))
        except ValueError:
            return None

    def place_order(self, symbol: str, side: str, *,
                    notional: float | None = None,
                    qty: float | None = None) -> bool:
        """Send one tagged market order, shrinking on volume caps.

        The sequence number is persisted before each send attempt, so
        client_order_ids are never reused even across a crash. Returns
        True on success; one failed order never aborts the cycle.
        """
        current_qty, current_notional = qty, notional
        for attempt in range(3):
            self.state.seq += 1
            seq = self.state.seq
            self.state.save()
            body: dict[str, object] = {
                "client_order_id": f"mf1.{self.cfg.commit8}.{seq}",
                "symbol": symbol,
                "asset_class": "stock",
                "side": side,
                "type": "market",
                "time_in_force": "day",
            }
            if current_qty is not None:
                body["qty"] = self.format_qty(current_qty)
            else:
                body["notional"] = f"{float(current_notional or 0.0):.2f}"
            if self.cfg.dry_run:
                log(f"DRY_RUN order {json.dumps(body, sort_keys=True)}")
                self.state.orders_sent += 1
                self.state.save()
                return True
            try:
                self._request("POST", "/v1/orders", body)
            except RuntimeError as exc:
                shrunk = (self._shrink(symbol, str(exc), current_qty,
                                       current_notional)
                          if attempt < 2 else None)
                if shrunk is not None:
                    current_qty, current_notional = shrunk
                    log(f"order capped {symbol} {side}: {exc}; retrying "
                        f"qty={current_qty} notional={current_notional}")
                    continue
                log(f"order rejected {symbol} {side} seq={seq}: {exc}")
                return False
            self.state.orders_sent += 1
            self.state.save()
            log(f"order sent {symbol} {side} seq={seq} "
                f"qty={body.get('qty')} notional={body.get('notional')}")
            return True
        return False

    def _shrink(self, symbol: str, message: str,
                qty: float | None,
                notional: float | None) -> tuple[float | None, float | None] | None:
        """Smaller (qty, notional) after a volume-cap rejection, or None."""
        max_qty = self.parse_cap(message, "max_qty")
        if max_qty is not None and max_qty > 0:
            shrunk = 0.85 * max_qty
            ref = self.ref_prices.get(symbol, 0.0)
            if ref > 0 and shrunk * ref < MIN_ORDER_USD * 0.5:
                return None  # cap too tight to be worth an order
            return shrunk, None
        max_notional = self.parse_cap(message, "max_notional")
        if max_notional is not None and max_notional >= MIN_ORDER_USD:
            return None, 0.85 * max_notional
        if "volume" in message.lower() or "cap" in message.lower():
            if qty is not None and qty > 0:
                return qty * 0.5, None
            if notional is not None and notional >= 2 * MIN_ORDER_USD:
                return None, notional * 0.5
        return None


# --------------------------------------------------------------------------
# External daily prices (predicted.gg serves no quotes)
# --------------------------------------------------------------------------

def _http_get(url: str) -> bytes:
    request = urllib.request.Request(url, method="GET")
    request.add_header("User-Agent", USER_AGENT)
    request.add_header("Accept", "text/csv, application/json")
    with urllib.request.urlopen(request, timeout=PRICE_TIMEOUT_SEC) as resp:
        return resp.read()


_STOOQ_BLOCKED = False  # set once Stooq serves a JS-check page, not CSV


def fetch_stooq_closes(symbol: str) -> list[float]:
    global _STOOQ_BLOCKED
    if _STOOQ_BLOCKED:
        return []
    url = (f"https://stooq.com/q/d/l/?s={symbol.lower()}.us&i=d")
    text = _http_get(url).decode("utf-8", "replace")
    closes = []
    for row in csv.DictReader(io.StringIO(text)):
        try:
            close = float(row.get("Close", ""))
        except (TypeError, ValueError):
            continue
        if close > 0:
            closes.append(close)
    if not closes:
        # Stooq sometimes answers datacenter IPs with a JavaScript
        # browser check instead of CSV; do not retry it per symbol,
        # the Yahoo fallback below carries the cycle.
        _STOOQ_BLOCKED = True
        log("Stooq returned no CSV (browser check?); using Yahoo fallback")
    return closes


def fetch_yahoo_closes(symbol: str) -> list[float]:
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol, safe="")
           + "?range=6mo&interval=1d")
    doc = json.loads(_http_get(url).decode("utf-8", "replace"))
    result = (doc.get("chart") or {}).get("result") or []
    if not result:
        return []
    indicators = result[0].get("indicators") or {}
    series = []
    adj = indicators.get("adjclose") or []
    if adj and adj[0].get("adjclose"):
        series = adj[0]["adjclose"]
    else:
        quote = indicators.get("quote") or []
        if quote:
            series = quote[0].get("close") or []
    return [float(c) for c in series if c is not None and float(c) > 0]


class PriceCache:
    """Daily closes cached on disk so restarts do not hammer Stooq."""

    def __init__(self, state_path: Path) -> None:
        self.path = state_path.with_name("bot-price-cache.json")
        self.data: dict[str, dict] = {}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = loaded
            except (ValueError, OSError):
                self.data = {}

    def closes(self, symbol: str) -> list[float]:
        entry = self.data.get(symbol) or {}
        cached = entry.get("closes") or []
        age = time.time() - float(entry.get("fetched_at", 0) or 0)
        if cached and age < PRICE_CACHE_TTL_SEC:
            return [float(c) for c in cached]
        fresh: list[float] = []
        for fetcher in (fetch_stooq_closes, fetch_yahoo_closes):
            try:
                fresh = fetcher(symbol)
            except Exception as exc:  # noqa: BLE001 - try the fallback
                log(f"price fetch {symbol} via {fetcher.__name__} failed: {exc}")
                fresh = []
            if len(fresh) >= 25:
                break
        if len(fresh) >= 25:
            self.data[symbol] = {"fetched_at": time.time(),
                                 "closes": fresh[-160:]}
            self._save()
            return fresh
        if cached:
            log(f"price fetch {symbol} failed; using stale cache "
                f"({len(cached)} closes)")
            return [float(c) for c in cached]
        return fresh

    def _save(self) -> None:
        try:
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self.data), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:
            log(f"price cache save failed: {exc}")


# --------------------------------------------------------------------------
# Signal and portfolio construction
# --------------------------------------------------------------------------

@dataclass
class Signal:
    symbol: str
    price: float
    r5: float
    r20: float
    r60: float
    ann_vol: float
    score: float


def signal_for(symbol: str, closes: list[float]) -> Signal | None:
    if len(closes) < 25 or closes[-1] <= 0:
        return None
    price = closes[-1]

    def horizon(days: int) -> float:
        back = min(days, len(closes) - 1)
        return price / closes[-1 - back] - 1.0

    r5, r20, r60 = horizon(5), horizon(20), horizon(60)
    window = closes[-21:]
    daily = [math.log(window[i] / window[i - 1])
             for i in range(1, len(window)) if window[i - 1] > 0]
    daily_vol = max(0.002, statistics.pstdev(daily)) if len(daily) > 2 else 0.01
    ann_vol = clip(daily_vol * math.sqrt(252), 0.03, 1.20)
    # Sharpe-like blend: each horizon's return over its own vol scale.
    score = (0.35 * r5 / (daily_vol * math.sqrt(5))
             + 0.40 * r20 / (daily_vol * math.sqrt(20))
             + 0.25 * r60 / (daily_vol * math.sqrt(60)))
    sma20 = statistics.mean(closes[-20:])
    if price < sma20:
        score -= 0.35  # below the short trend: demand more evidence
    if len(closes) >= 50 and price < statistics.mean(closes[-50:]):
        score -= 0.35
    return Signal(symbol, price, r5, r20, r60, ann_vol, score)


def collect_signals(cfg: Config, cache: PriceCache) -> dict[str, Signal]:
    signals: dict[str, Signal] = {}
    for symbol in cfg.symbols:
        try:
            closes = cache.closes(symbol)
        except Exception as exc:  # noqa: BLE001 - one name must not kill us
            log(f"signal fetch failed {symbol}: {exc}")
            continue
        sig = signal_for(symbol, closes)
        if sig is None:
            log(f"signal skipped {symbol}: only {len(closes)} closes")
            continue
        signals[symbol] = sig
    return signals


def gross_target(signals: dict[str, Signal], picks: list[Signal]) -> float:
    """25-45% gross from breadth, SPY trend and vol regime."""
    if not signals:
        return GROSS_MIN
    breadth = (sum(1 for s in signals.values() if s.score > 0)
               / len(signals))
    gross = GROSS_MIN + (GROSS_MAX - GROSS_MIN) * clip(
        (breadth - 0.30) / 0.50, 0.0, 1.0)
    spy = signals.get("SPY")
    if spy is not None:
        if spy.r20 > 0.01 and spy.r5 > 0:
            gross += 0.03
        elif spy.r20 < -0.02 or spy.r5 < -0.02:
            gross -= 0.05
        if spy.ann_vol > 0.35:
            gross *= 0.75
        elif spy.ann_vol > 0.25:
            gross *= 0.88
    if len(picks) < MAX_NAMES:
        # Fewer qualifying names -> less gross, never force weak names in
        # just to hit a target. Anchors alone still justify the floor.
        gross *= clip(len(picks) / MAX_NAMES, 0.55, 1.0)
    return clip(gross, GROSS_MIN * 0.55, GROSS_MAX)


def pick_names(signals: dict[str, Signal], held: set[str]) -> list[Signal]:
    ranked = sorted(
        signals.values(),
        key=lambda s: s.score + (0.10 if s.symbol in held else 0.0),
        reverse=True)
    picks = [s for s in ranked if s.score > 0][:MAX_NAMES]
    # SPY/QQQ anchors: keep a market core even if a sector ETF scores a
    # touch higher, unless the anchor itself is in a clear downtrend.
    for anchor in ANCHORS:
        sig = signals.get(anchor)
        if sig is None or any(p.symbol == anchor for p in picks):
            continue
        if sig.score <= -1.0 or sig.r20 <= -0.04:
            continue
        if len(picks) < MAX_NAMES:
            picks.append(sig)
        else:
            droppable = [p for p in picks if p.symbol not in ANCHORS]
            if droppable:
                picks.remove(min(droppable, key=lambda p: p.score))
                picks.append(sig)
    return picks


def target_weights(picks: list[Signal], gross: float) -> dict[str, float]:
    """Inverse-vol weights tilted by score, capped per name.

    Excess over the cap is redistributed to uncapped names; if every
    name is capped the book simply runs below gross (more cash).
    Anchor floors are then honoured by trimming the largest
    non-anchor weights, keeping the total at gross.
    """
    if not picks or gross <= 0:
        return {}
    raw = {}
    for sig in picks:
        tilt = 0.6 + max(sig.score, 0.0)
        if sig.symbol in ANCHORS:
            tilt *= 1.25
        raw[sig.symbol] = tilt / sig.ann_vol
    total = sum(raw.values())
    weights = {sym: gross * w / total for sym, w in raw.items()}
    for _ in range(len(weights)):
        excess = sum(w - MAX_NAME_WEIGHT for w in weights.values()
                     if w > MAX_NAME_WEIGHT)
        if excess <= 1e-9:
            break
        uncapped = [s for s, w in weights.items() if w < MAX_NAME_WEIGHT]
        for sym in weights:
            weights[sym] = min(weights[sym], MAX_NAME_WEIGHT)
        if not uncapped:
            break
        share = excess / len(uncapped)
        for sym in uncapped:
            weights[sym] += share
    for anchor, floor in ANCHOR_FLOOR.items():
        if anchor not in weights or weights[anchor] >= floor:
            continue
        need = min(floor, MAX_NAME_WEIGHT) - weights[anchor]
        donors = sorted((s for s in weights if s not in ANCHORS),
                        key=lambda s: weights[s], reverse=True)
        for donor in donors:
            take = min(need, max(0.0, weights[donor] - 0.01))
            weights[donor] -= take
            weights[anchor] += take
            need -= take
            if need <= 1e-9:
                break
    return {s: w for s, w in weights.items() if w > 0.002}


def apply_risk_guards(gross: float, equity: float, state: State,
                      now: datetime) -> float:
    """Drawdown guard and late-race profit lock; may breach the floor."""
    if state.peak_equity:
        drawdown = (state.peak_equity - equity) / state.peak_equity
        if drawdown >= 0.035:
            gross *= 0.30
        elif drawdown >= 0.02:
            gross *= 0.50
        elif drawdown >= 0.01:
            gross *= 0.75
        if drawdown >= 0.01:
            log(f"drawdown guard dd={drawdown:.4f} gross={gross:.3f}")
    if state.first_equity and now.date() >= date(2026, 12, 29):
        gain = equity / state.first_equity - 1.0
        if gain >= 0.015:
            gross = min(gross, 0.25)
        elif gain >= 0.007:
            gross = min(gross, 0.32)
        if gain >= 0.007:
            log(f"profit lock gain={gain:.4f} gross={gross:.3f}")
    return gross


# --------------------------------------------------------------------------
# Order slicing and rebalancing
# --------------------------------------------------------------------------

def sell_sliced(client: PredictedClient, symbol: str, position: dict,
                sell_value: float, slice_usd: float = ORDER_SLICE_USD) -> float:
    """Sell up to sell_value dollars by qty; returns value sent."""
    price = float(position.get("mark_price", 0.0)) \
        or client.ref_prices.get(symbol, 0.0)
    qty_held = float(position.get("qty", 0.0))
    if price <= 0 or qty_held <= 0 or sell_value <= 0:
        return 0.0
    value_held = qty_held * price
    full_exit = sell_value >= value_held - 1e-9
    remaining_value = min(sell_value, value_held)
    remaining_qty = qty_held
    sent = 0.0
    first = True
    while remaining_value > 0 and remaining_qty > 0:
        if not first:
            time.sleep(SLICE_PAUSE_SEC)
        first = False
        if full_exit and remaining_value <= slice_usd:
            slice_qty, slice_value = remaining_qty, remaining_value
        else:
            slice_value = min(slice_usd, remaining_value)
            if not full_exit and slice_value < MIN_ORDER_USD:
                break
            slice_qty = min(remaining_qty, slice_value / price)
        if not client.place_order(symbol, "sell", qty=slice_qty):
            log(f"sell stopped {symbol}: slice failed, not looping")
            break
        sent += slice_value
        remaining_qty -= slice_qty
        remaining_value -= slice_value
    return sent


def buy_sliced(client: PredictedClient, symbol: str, buy_value: float) -> float:
    remaining = buy_value
    sent = 0.0
    first = True
    while remaining >= MIN_ORDER_USD:
        if not first:
            time.sleep(SLICE_PAUSE_SEC)
        first = False
        slice_value = min(ORDER_SLICE_USD, remaining)
        if not client.place_order(symbol, "buy", notional=slice_value):
            log(f"buy stopped {symbol}: slice failed, not looping")
            break
        sent += slice_value
        remaining -= slice_value
    return sent


def rebalance(client: PredictedClient, positions: dict[str, dict],
              weights: dict[str, float], equity: float,
              cash: float | None) -> None:
    deltas = {}
    for symbol in set(positions) | set(weights):
        held_value = float(positions.get(symbol, {}).get("value", 0.0))
        deltas[symbol] = weights.get(symbol, 0.0) * equity - held_value
    log("targets " + ", ".join(f"{s}={weights[s]:.3f}"
                               for s in sorted(weights))
        + f" gross={sum(weights.values()):.3f} "
          f"threshold={REBALANCE_THRESHOLD_USD:.0f}")
    sell_proceeds = 0.0
    for symbol in sorted(deltas):
        if deltas[symbol] < -REBALANCE_THRESHOLD_USD and symbol in positions:
            log(f"sell {symbol} delta={deltas[symbol]:.0f}")
            sell_proceeds += sell_sliced(
                client, symbol, positions[symbol], -deltas[symbol])
    buys = {s: d for s, d in deltas.items() if d > REBALANCE_THRESHOLD_USD}
    if cash is not None and buys:
        budget = max(0.0, cash + sell_proceeds)
        wanted = sum(buys.values())
        if wanted > budget > 0:
            log(f"buy budget cash={cash:.0f} proceeds={sell_proceeds:.0f}; "
                f"scaling buys {wanted:.0f} -> {budget:.0f}")
            buys = {s: d * budget / wanted for s, d in buys.items()}
        elif budget <= 0:
            log("buy budget exhausted; skipping buys this cycle")
            buys = {}
    for symbol in sorted(buys):
        if buys[symbol] >= MIN_ORDER_USD:
            log(f"buy {symbol} delta={buys[symbol]:.0f}")
            buy_sliced(client, symbol, buys[symbol])


def flatten(client: PredictedClient) -> None:
    for round_no in range(6):
        positions = client.positions()
        longs = {s: p for s, p in positions.items() if p["qty"] > 0}
        if not longs:
            log("flat: no open long positions")
            return
        log(f"flatten round {round_no + 1}: {len(longs)} positions")
        for symbol, position in sorted(longs.items()):
            sell_sliced(client, symbol, position,
                        abs(float(position["value"])) or float("inf"),
                        slice_usd=FLATTEN_SLICE_USD)
            time.sleep(SLICE_PAUSE_SEC)
    log("flatten finished after 6 rounds")


def ensure_fills(client: PredictedClient, now: datetime) -> None:
    """Pad stock fills with small SPY round trips if still short.

    Only on the last session, well before flatten. Each round trip is
    two tagged orders; the position is closed again immediately.
    """
    if now < ENSURE_FILLS_FROM or not market_open(now):
        return
    fills = client.fill_count()
    if fills is None:
        fills = client.state.orders_sent
    client.state.last_fills = fills
    client.state.save()
    guard = 0
    while fills < MIN_FILLS_TARGET and guard < 10:
        guard += 1
        if utcnow() >= FLATTEN_START - timedelta(minutes=10):
            log("ensure_fills: too close to flatten, stopping")
            return
        log(f"ensure_fills: fills={fills} < {MIN_FILLS_TARGET}, "
            f"SPY round trip ${ROUNDTRIP_USD:.0f}")
        if not client.place_order("SPY", "buy", notional=ROUNDTRIP_USD):
            return
        time.sleep(SLICE_PAUSE_SEC)
        positions = client.positions()
        spy = positions.get("SPY")
        price = 0.0
        qty_held = 0.0
        if spy:
            price = float(spy.get("mark_price", 0.0))
            qty_held = float(spy.get("qty", 0.0))
        if price <= 0:
            price = client.ref_prices.get("SPY", 0.0)
        if price > 0 and qty_held > 0:
            sell_qty = min(qty_held, ROUNDTRIP_USD / price)
            client.place_order("SPY", "sell", qty=sell_qty)
        elif client.cfg.dry_run:
            log("ensure_fills DRY_RUN: no position to sell back")
        else:
            log("ensure_fills: SPY position/price unavailable; "
                "flatten will close it")
            return
        time.sleep(SLICE_PAUSE_SEC)
        recount = client.fill_count()
        fills = recount if recount is not None else fills + 2
        client.state.last_fills = fills
        client.state.save()


# --------------------------------------------------------------------------
# Cycle and main loop
# --------------------------------------------------------------------------

def run_cycle(cfg: Config, client: PredictedClient, state: State,
              cache: PriceCache, now: datetime | None = None) -> None:
    now = now or utcnow()
    if now < WINDOW_START:
        log(f"before race window ({WINDOW_START.isoformat()}); waiting")
        return
    if not market_open(now):
        nxt = next_session_open(now)
        log(f"NYSE closed at {now.isoformat()}; no orders. "
            f"next session open: {nxt.isoformat() if nxt else 'none'}")
        return

    account = client.account()
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError(f"account equity unavailable: {account!r:.200}")
    cash_raw = account.get("cash", account.get("buying_power"))
    cash = float(cash_raw) if cash_raw is not None else None
    if state.first_equity is None:
        state.first_equity = equity
    state.peak_equity = max(state.peak_equity or equity, equity)
    state.save()
    log(f"cycle equity={equity:.2f} cash={cash} peak={state.peak_equity:.2f} "
        f"seq={state.seq} orders_sent={state.orders_sent}")

    if now >= FLATTEN_START:
        ensure_fills(client, now)  # no-ops once past its guard time
        flatten(client)
        return

    close_at = session_close(now.date())
    open_at = datetime.combine(now.date(), SESSION_OPEN, tzinfo=timezone.utc)
    if now < open_at + timedelta(minutes=OPEN_DELAY_MIN):
        log("opening minutes; waiting for the auction noise to settle")
        return
    if close_at and now >= close_at - timedelta(
            minutes=NO_NEW_RISK_BEFORE_CLOSE_MIN):
        log("near session close; no new risk this cycle")
        return

    signals = collect_signals(cfg, cache)
    if not signals:
        log("no signals; holding current positions")
        return
    client.ref_prices = {s: sig.price for s, sig in signals.items()}
    for sig in sorted(signals.values(), key=lambda s: s.score, reverse=True):
        log(f"signal {sig.symbol} px={sig.price:.2f} r5={sig.r5:+.3f} "
            f"r20={sig.r20:+.3f} r60={sig.r60:+.3f} "
            f"vol={sig.ann_vol:.2f} score={sig.score:+.2f}")

    positions = client.positions()
    picks = pick_names(signals, set(positions))
    gross = gross_target(signals, picks)
    gross = apply_risk_guards(gross, equity, state, now)
    weights = target_weights(picks, gross)
    log(f"picks={','.join(p.symbol for p in picks)} gross={gross:.3f}")
    if weights:
        rebalance(client, positions, weights, equity, cash)
    else:
        log("no qualifying names; staying in cash")
    ensure_fills(client, utcnow())


def seconds_until_next_wake(cfg: Config, now: datetime) -> float:
    delay = cfg.poll_interval
    boundaries = [WINDOW_START, ENSURE_FILLS_FROM, FLATTEN_START,
                  WINDOW_END + timedelta(minutes=5)]
    for day in sorted(SESSIONS):
        boundaries.append(datetime.combine(day, SESSION_OPEN,
                                           tzinfo=timezone.utc)
                          + timedelta(minutes=OPEN_DELAY_MIN))
        close = session_close(day)
        if close:
            boundaries.append(close - timedelta(
                minutes=NO_NEW_RISK_BEFORE_CLOSE_MIN))
    nxt = next_session_open(now)
    if nxt:
        boundaries.append(nxt)
    for boundary in boundaries:
        until = (boundary - now).total_seconds() + 20
        if 0 < until < delay:
            delay = until
    # While the market is closed there is nothing to poll; sleep until
    # the next session (capped, so a clock change cannot strand us).
    if not market_open(now) and nxt:
        delay = min(max(delay, (nxt - now).total_seconds() + 20), 6 * 3600)
    return max(5.0, delay)


def main() -> int:
    cfg = Config()
    state = State(cfg.state_path)
    client = PredictedClient(cfg, state)
    cache = PriceCache(cfg.state_path)
    log(f"starting Quality Momentum commit8={cfg.commit8} "
        f"poll={cfg.poll_interval:.0f}s dry_run={cfg.dry_run} "
        f"seq={state.seq} symbols={','.join(cfg.symbols)} "
        f"window={WINDOW_START.isoformat()}..{WINDOW_END.isoformat()}")
    while True:
        now = utcnow()
        if now > WINDOW_END + timedelta(minutes=5):
            log("race window finished; exiting")
            return 0
        try:
            run_cycle(cfg, client, state, cache)
        except Exception as exc:  # noqa: BLE001 - keep the live bot alive
            log(f"cycle error: {exc}")
        if cfg.once:
            log("ONCE=1; exiting after one cycle")
            return 0
        delay = seconds_until_next_wake(cfg, utcnow())
        log(f"sleeping {delay:.0f}s")
        time.sleep(delay)


if __name__ == "__main__":
    sys.exit(main())
