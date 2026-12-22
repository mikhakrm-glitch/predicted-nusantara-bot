"""Deterministic bind-by-receipt helper for predicted-crypto-race-02 (Python 3.13, stdlib only)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

DECIMAL_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Compute the 44-character bind nonce matching ^mf1:[a-z2-7]{40}$."""
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def resolve_limit_price(symbol: str, explicit_price: str = "", ref_price: str = "", discount_str: str = "0.20") -> str:
    """Compute a far-below-touch resting limit price without calling venue quotes."""
    explicit = explicit_price.strip()
    if explicit:
        if not DECIMAL_RE.match(explicit) or float(explicit) <= 0.0:
            raise ValueError("BIND_LIMIT_PRICE must be a positive decimal string")
        return explicit
    if ref_price.strip():
        ref_val = float(ref_price.strip())
        disc = float(discount_str)
        if ref_val <= 0.0 or not (0.0 < disc < 0.9):
            raise ValueError("Invalid REFERENCE_PRICE or BIND_DISCOUNT")
        return f"{ref_val * disc:.2f}"
    if symbol == "BTC-USD":
        return "1"
    raise ValueError(f"Set BIND_LIMIT_PRICE or REFERENCE_PRICE for symbol {symbol}")


def post_bind_order(
    base_url: str,
    api_key: str,
    handle: str,
    nonce: str,
    symbol: str = "BTC-USD",
    qty: str = "0.0001",
    limit_price: str = "1",
) -> dict[str, Any]:
    """Place the resting far-below-touch bind order on predicted.gg and return PREDICTED.json payload."""
    url = f"{base_url.rstrip('/')}/v1/orders"
    body = json.dumps({
        "client_order_id": nonce,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": qty,
        "limit_price": limit_price,
        "time_in_force": "gtc",
    }).encode("utf-8")
    req = Request(
        url,
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "nusantara-bind/1.0",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            accepted = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} /v1/orders: {err_text[:400]}") from exc

    if not isinstance(accepted.get("order"), dict) or not isinstance(accepted.get("receipt"), dict):
        raise RuntimeError("Expected {order, receipt} from POST /v1/orders")

    return {
        "handle": handle,
        "order": accepted["order"],
        "receipt": accepted["receipt"],
    }


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
    api_key = required_env("CT_API_KEY")
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "predicted-crypto-race-02").strip() or "predicted-crypto-race-02"
    symbol = os.environ.get("BIND_SYMBOL", "BTC-USD").strip() or "BTC-USD"
    qty = os.environ.get("BIND_QTY", "0.0001").strip() or "0.0001"
    limit_price = resolve_limit_price(
        symbol,
        os.environ.get("BIND_LIMIT_PRICE", ""),
        os.environ.get("REFERENCE_PRICE", ""),
        os.environ.get("BIND_DISCOUNT", "0.20"),
    )
    out_path = Path(os.environ.get("PREDICTED_OUT", "PREDICTED.json")).resolve()

    nonce = compute_bind_nonce(slug, account_id, agent_id)
    payload = post_bind_order(base_url, api_key, handle, nonce, symbol=symbol, qty=qty, limit_price=limit_price)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote PREDICTED.json for @{handle} ({nonce}, order={payload['receipt'].get('order_id')}) -> {out_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
