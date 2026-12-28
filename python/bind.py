"""Bind-by-receipt helper for Northstar Forex Desk (stdlib only).

Places one far-below-touch resting BTC-USD limit buy whose
client_order_id is the deterministic make.fun bind nonce, then writes
PREDICTED.json with the handle, order and signed receipt. The bind
order never fills, so out_of_class_fills stays zero.

Env: CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID,
PREDICTED_AGENT_HANDLE; optional COMPETITION_SLUG,
PREDICTED_API_URL, PREDICTED_OUT.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_SLUG = "predicted-forex-week-01"
DEFAULT_API_URL = "https://api.predicted.gg"


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()
    digest = hashlib.sha256(preimage).digest()
    return "mf1:" + base64.b32encode(digest).decode().rstrip("=").lower()[:40]


def bind_order(nonce: str) -> dict:
    return {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }


def post_order(base_url: str, api_key: str, payload: dict) -> dict:
    body = json.dumps(payload).encode()
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "northstar-forex-desk",
        "Authorization": f"Bearer {api_key}",
    }
    last_error: Exception | None = None
    for _ in range(2):
        request = Request(f"{base_url.rstrip('/')}/v1/orders", data=body, method="POST", headers=headers)
        try:
            with urlopen(request, timeout=20) as response:
                return json.loads(response.read().decode())
        except HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:400].replace(api_key, "[REDACTED]")
            raise RuntimeError(f"POST /v1/orders HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            last_error = exc
    raise RuntimeError(f"POST /v1/orders connection error: {last_error}")


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def main() -> int:
    api_key = require_env("CT_API_KEY")
    account_id = require_env("MAKEFUN_ACCOUNT_ID")
    agent_id = require_env("PREDICTED_AGENT_ID")
    handle = require_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "").strip() or DEFAULT_SLUG
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or DEFAULT_API_URL
    default_out = Path(__file__).resolve().parent.parent / "PREDICTED.json"
    out_path = Path(os.environ.get("PREDICTED_OUT", "").strip() or default_out)

    nonce = bind_nonce(slug, account_id, agent_id)
    response = post_order(base_url, api_key, bind_order(nonce))
    order, receipt = response.get("order"), response.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("Unexpected response: expected {order, receipt}")
    if order.get("client_order_id") != nonce:
        raise RuntimeError("Bind order client_order_id does not match the nonce")

    record = {"handle": handle, "order": order, "receipt": receipt}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_name(f".{out_path.name}.tmp")
    temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, out_path)
    print(json.dumps({"event": "bind_complete", "handle": handle,
                      "client_order_id": nonce, "output": str(out_path)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        secret = os.environ.get("CT_API_KEY", "").strip()
        message = str(exc).replace(secret, "[REDACTED]") if secret else str(exc)
        print(json.dumps({"event": "bind_error", "error": message}, sort_keys=True), file=sys.stderr)
        raise SystemExit(1)
