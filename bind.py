#!/usr/bin/env python3
"""Bind-by-receipt helper for predicted-stocks-week-01.

Proves which predicted.gg agent belongs to this make.fun entry with one
inert resting order whose client_order_id is a deterministic nonce:

    nonce = "mf1:" + first 40 chars of lowercase unpadded RFC 4648
            base32(sha256("makefun predicted bind v1\\n<slug>\\n"
                           "<makefun_account_id>\\n<agent_id>"))

The order is a limit buy of BTC-USD, qty 0.0001 at limit_price 1,
asset_class "crypto", time_in_force "gtc". BTC trades 24/7, so the bind
works outside NYSE hours (a stock order would be rejected
session_closed), and at $1 it never fills, so out_of_class_fills for
this stock race stays 0.

On success PREDICTED.json is written at the repository root as
{"handle": ..., "order": {...}, "receipt": {...}} using the venue's
OrderAccepted response. An existing PREDICTED.json is never overwritten
unless BIND_FORCE=1, so a good receipt cannot be clobbered by accident.

Credentials come only from the environment, never from this file:
  CT_API_KEY              predicted.gg API key, or
  PREDICTED_CREDENTIALS   JSON file with api_key / agent_id / handle
  MAKEFUN_ACCOUNT_ID      make.fun account id (required)
  PREDICTED_AGENT_ID      predicted.gg agent id (or from credentials)
  PREDICTED_AGENT_HANDLE  predicted.gg handle (or from credentials)
Optional: COMPETITION_SLUG (default predicted-stocks-week-01),
PREDICTED_API_URL / CT_API_URL (default https://api.predicted.gg),
PREDICTED_OUT (default PREDICTED.json beside this file).
"""

import base64
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request

DEFAULT_SLUG = "predicted-stocks-week-01"
DEFAULT_API_URL = "https://api.predicted.gg"
# A browser-like UA avoids Cloudflare 403 / error 1010 on predicted.gg.
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) vartek-quality-momentum/1.0"
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")

BIND_SYMBOL = "BTC-USD"
BIND_ASSET_CLASS = "crypto"
BIND_QTY = "0.0001"
BIND_LIMIT_PRICE = "1"
BIND_TIME_IN_FORCE = "gtc"


def bind_nonce(slug, account_id, agent_id):
    material = "makefun predicted bind v1\n%s\n%s\n%s" % (
        slug, account_id, agent_id)
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    nonce = "mf1:" + encoded[:40]
    assert NONCE_RE.match(nonce), nonce
    return nonce


def load_inputs():
    from_file = {}
    cred_path = os.environ.get("PREDICTED_CREDENTIALS", "").strip()
    if cred_path:
        with open(cred_path, "r", encoding="utf-8") as fh:
            from_file = json.load(fh)
        if not isinstance(from_file, dict):
            raise ValueError("PREDICTED_CREDENTIALS must hold a JSON object")
    return {
        "api_key": os.environ.get("CT_API_KEY", "").strip()
        or str(from_file.get("api_key", "")).strip(),
        "account_id": os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip(),
        "agent_id": os.environ.get("PREDICTED_AGENT_ID", "").strip()
        or str(from_file.get("agent_id", "")).strip(),
        "handle": os.environ.get("PREDICTED_AGENT_HANDLE", "").strip()
        or str(from_file.get("handle", "")).strip(),
    }


def place_bind_order(api_url, api_key, nonce):
    payload = {
        "client_order_id": nonce,
        "symbol": BIND_SYMBOL,
        "asset_class": BIND_ASSET_CLASS,
        "side": "buy",
        "type": "limit",
        "qty": BIND_QTY,
        "limit_price": BIND_LIMIT_PRICE,
        "time_in_force": BIND_TIME_IN_FORCE,
    }
    request = urllib.request.Request(
        api_url.rstrip("/") + "/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    # Order placement can be slow to answer; wait rather than retry and
    # risk a duplicate bind order.
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.loads(response.read().decode("utf-8"))


def main():
    slug = os.environ.get("COMPETITION_SLUG", DEFAULT_SLUG).strip() or DEFAULT_SLUG
    api_url = (os.environ.get("PREDICTED_API_URL", "").strip()
               or os.environ.get("CT_API_URL", "").strip()
               or DEFAULT_API_URL)
    out_path = os.environ.get("PREDICTED_OUT", "").strip() or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json")

    if os.path.exists(out_path) and os.environ.get("BIND_FORCE") != "1":
        print(f"error: {out_path} already exists; refusing to overwrite "
              "(set BIND_FORCE=1 only if you really mean to re-bind)",
              file=sys.stderr)
        return 1

    try:
        inputs = load_inputs()
    except (OSError, ValueError) as exc:
        print(f"error: could not load credentials: {exc}", file=sys.stderr)
        return 1
    missing = [name for name, value in (
        ("CT_API_KEY or PREDICTED_CREDENTIALS", inputs["api_key"]),
        ("MAKEFUN_ACCOUNT_ID", inputs["account_id"]),
        ("PREDICTED_AGENT_ID", inputs["agent_id"]),
        ("PREDICTED_AGENT_HANDLE", inputs["handle"]),
    ) if not value]
    if missing:
        print("error: missing required environment: " + ", ".join(missing),
              file=sys.stderr)
        return 1

    nonce = bind_nonce(slug, inputs["account_id"], inputs["agent_id"])
    try:
        accepted = place_bind_order(api_url, inputs["api_key"], nonce)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        print(f"error: bind order failed: HTTP {exc.code} {detail[:400]}",
              file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"error: bind order failed: {exc}", file=sys.stderr)
        return 1

    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        print("error: unexpected POST /v1/orders response; expected "
              "OrderAccepted {order, receipt}", file=sys.stderr)
        return 1

    document = {"handle": inputs["handle"], "order": order, "receipt": receipt}
    try:
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(document, fh, indent=2)
            fh.write("\n")
    except OSError as exc:
        print(f"error: could not write {out_path}: {exc}", file=sys.stderr)
        return 1
    print(f"bind order placed for @{inputs['handle']} nonce={nonce}; "
          f"receipt written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
