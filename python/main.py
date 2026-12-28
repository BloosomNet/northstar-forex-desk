"""Northstar Forex Desk: conservative live forex paper-trading bot.

One rebalance cycle per run (cron every 4 hours), Python stdlib only.
Trades only four liquid major pairs on predicted.gg (asset_class "fx"),
sized small against $100,000 paper equity because MPPM(gamma=10)
punishes variance hard and a liquidation scores -100.

Signal: dual-horizon momentum (24h + 6h hourly closes from Kraken's
public OHLC API) with a mean-reversion dampener: when price sits far
from its 24h mean in the direction of the move, strength is cut, so
the desk does not chase stretched moves. Targets are capped per pair
and in gross; a hard equity stop flattens everything and halts.

Env: CT_API_KEY (only when LIVE=1), RACE_COMMIT8 (required, 8 hex),
LIVE=1 enables orders, STATE_PATH, PREDICTED_API_URL.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# symbol -> (Kraken OHLC pair, USD value of one unit of base currency
# expressed via the pair price: "quote_usd" means qty*price is USD,
# "base_usd" means qty itself is USD)
PAIRS: dict[str, tuple[str, str]] = {
    "EUR-USD.MASSIVE_FX": ("EURUSD", "quote_usd"),
    "GBP-USD.MASSIVE_FX": ("GBPUSD", "quote_usd"),
    "AUD-USD.MASSIVE_FX": ("AUDUSD", "quote_usd"),
    "USD-CAD.MASSIVE_FX": ("USDCAD", "base_usd"),
}
ASSET_CLASS = "fx"
USER_AGENT = "northstar-forex-desk"
DEFAULT_API_URL = "https://api.predicted.gg"
DEFAULT_STATE_PATH = "~/.northstar-forex-state.json"
KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC"

MIN_CLOSES = 25
RET24_WEIGHT = 0.65
RET6_WEIGHT = 0.35
DEADBAND_RET24 = 0.0003
DEADBAND_RET6 = 0.0002
SCORE_FULL_SCALE = 0.004
MIN_STRENGTH = 0.30
STRETCH_Z = 1.8          # |price-mean24|/stdev24 beyond this dampens
STRETCH_DAMPEN = 0.45
MAX_PAIR_NOTIONAL_USD = 3000.0
MAX_PAIR_EQUITY_FRAC = 0.03
GROSS_EQUITY_CAP_FRAC = 0.12
PER_ORDER_EQUITY_CAP_FRAC = 0.04
MIN_DELTA_USD = 120.0
HARD_STOP_EQUITY = 97000.0
MAX_SANITY_EQUITY = 200000.0
ASSUMED_DRY_RUN_EQUITY = 100000.0
MAX_CANDLE_AGE_SEC = 3 * 3600

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


@dataclass(frozen=True)
class Signal:
    ret24: float
    ret6: float
    score: float
    strength: float
    active: bool
    stretched: bool


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log_event(payload: dict[str, Any]) -> None:
    print(json.dumps({"timestamp": utc_now_iso(), **payload}, sort_keys=True))


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def redact(text: str, secret: str) -> str:
    return text.replace(secret, "[REDACTED]") if secret else text


def validate_commit8(raw: str) -> str:
    commit8 = raw.strip().lower()
    if not COMMIT8_RE.match(commit8):
        raise ValueError("RACE_COMMIT8 must be exactly 8 hexadecimal characters")
    return commit8


def format_client_order_id(commit8: str, seq: int) -> str:
    if seq < 1:
        raise ValueError("Order counter must be a positive integer")
    return f"mf1.{commit8}.{seq}"


def compute_signal(closes: list[float]) -> Signal:
    if len(closes) < MIN_CLOSES:
        raise ValueError(f"Need at least {MIN_CLOSES} hourly closes, got {len(closes)}")
    latest, close_24, close_6 = closes[-1], closes[-25], closes[-7]
    for price in (latest, close_24, close_6):
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Close prices must be finite and positive")
    ret24 = (latest - close_24) / close_24
    ret6 = (latest - close_6) / close_6
    score = RET24_WEIGHT * ret24 + RET6_WEIGHT * ret6
    active = abs(ret24) > DEADBAND_RET24 or abs(ret6) > DEADBAND_RET6
    window = closes[-24:]
    mean = sum(window) / len(window)
    variance = sum((c - mean) ** 2 for c in window) / len(window)
    stdev = math.sqrt(variance)
    stretched = stdev > 0 and abs(latest - mean) / stdev > STRETCH_Z
    strength = 0.0
    if active and score != 0.0:
        strength = clamp(abs(score) / SCORE_FULL_SCALE, MIN_STRENGTH, 1.0)
        if stretched:
            strength *= STRETCH_DAMPEN
    return Signal(ret24, ret6, score, strength, active, stretched)


def compute_targets(signals: dict[str, Signal], equity: float, flatten: bool = False) -> dict[str, float]:
    if flatten or not math.isfinite(equity) or equity <= 0:
        return {symbol: 0.0 for symbol in PAIRS}
    cap = min(MAX_PAIR_NOTIONAL_USD, equity * MAX_PAIR_EQUITY_FRAC)
    targets: dict[str, float] = {}
    for symbol in PAIRS:
        signal = signals.get(symbol)
        if signal is None or not signal.active or signal.score == 0.0:
            targets[symbol] = 0.0
        else:
            direction = 1.0 if signal.score > 0 else -1.0
            # Quantize to $250 steps so small signal wiggles do not churn.
            raw = direction * cap * signal.strength
            targets[symbol] = math.copysign(round(abs(raw) / 250.0) * 250.0, raw)
    gross = sum(abs(v) for v in targets.values())
    gross_cap = equity * GROSS_EQUITY_CAP_FRAC
    if gross > gross_cap and gross > 0:
        targets = {s: v * gross_cap / gross for s, v in targets.items()}
    return targets


def usd_per_base(symbol: str, price: float) -> float:
    return price if PAIRS[symbol][1] == "quote_usd" else 1.0


def plan_order(symbol: str, target_usd: float, current_qty: float,
               price: float, equity: float) -> tuple[dict[str, Any] | None, str]:
    if symbol not in PAIRS:
        return None, "disallowed_symbol"
    if not math.isfinite(price) or price <= 0 or not math.isfinite(equity) or equity <= 0:
        return None, "invalid_price_or_equity"
    unit = usd_per_base(symbol, price)
    current_usd = current_qty * unit
    delta = target_usd - current_usd
    if abs(delta) < MIN_DELTA_USD:
        return None, "delta_below_threshold"
    max_order_usd = equity * PER_ORDER_EQUITY_CAP_FRAC
    clipped = abs(delta) > max_order_usd
    order_usd = max_order_usd if clipped else abs(delta)
    qty = math.floor(order_usd / unit)  # qty_increment is 1 on these pairs
    if qty < 1:
        return None, "qty_below_minimum"
    return ({
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": "buy" if delta > 0 else "sell",
        "type": "market",
        "qty": str(qty),
        "time_in_force": "gtc",
    }, "order_clipped_to_cap" if clipped else "order")


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"counter": 0, "halted": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"counter": 0, "halted": False, "_corrupt": True}
        return {**data, "counter": max(0, int(data.get("counter", 0))),
                "halted": bool(data.get("halted", False))}
    except Exception:
        return {"counter": 0, "halted": False, "_corrupt": True}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def extract_max_counter(orders: list[dict[str, Any]], commit8: str) -> int:
    pattern = re.compile(rf"^mf1\.{re.escape(commit8)}\.(\d+)$", re.IGNORECASE)
    best = 0
    for item in orders:
        cid = item.get("client_order_id") if isinstance(item, dict) else None
        if isinstance(cid, str):
            match = pattern.match(cid.strip())
            if match:
                best = max(best, int(match.group(1)))
    return best


def http_json(url: str, method: str = "GET", payload: Any = None,
              headers: dict[str, str] | None = None, retries: int = 2) -> Any:
    request_headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if headers:
        request_headers.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        request_headers.setdefault("Content-Type", "application/json")
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        request = Request(url, data=body, method=method, headers=request_headers)
        try:
            with urlopen(request, timeout=20) as response:
                return json.loads(response.read().decode())
        except HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:400]
            if method == "GET" and exc.code >= 500 and attempt < retries:
                last_error = RuntimeError(f"HTTP {exc.code}: {detail}")
                continue
            raise RuntimeError(f"HTTP {exc.code} {method} {url}: {detail}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < retries:
                continue
    raise RuntimeError(f"Network error {method} {url}: {last_error}")


def api_get(base_url: str, api_key: str, path: str) -> Any:
    try:
        return http_json(f"{base_url.rstrip('/')}{path}",
                         headers={"Authorization": f"Bearer {api_key}"})
    except Exception as exc:
        raise RuntimeError(redact(str(exc), api_key)) from exc


def api_post_order(base_url: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps(payload).encode()
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "User-Agent": USER_AGENT, "Authorization": f"Bearer {api_key}"}
    last_error: Exception | None = None
    for _ in range(2):  # identical payload retry is idempotent by client_order_id
        request = Request(f"{base_url.rstrip('/')}/v1/orders", data=body, method="POST", headers=headers)
        try:
            with urlopen(request, timeout=20) as response:
                data = json.loads(response.read().decode())
                return data if isinstance(data, dict) else {"raw": data}
        except HTTPError as exc:
            detail = redact(exc.read().decode(errors="replace")[:400], api_key)
            raise RuntimeError(f"HTTP {exc.code} POST /v1/orders: {detail}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            last_error = exc
    raise RuntimeError(redact(f"Connection error POST /v1/orders: {last_error}", api_key))


def fetch_closes() -> dict[str, tuple[float, list[float], int]]:
    """symbol -> (latest close, hourly closes, latest candle open ts)."""
    snapshots: dict[str, tuple[float, list[float], int]] = {}
    for symbol, (kraken_pair, _kind) in PAIRS.items():
        url = f"{KRAKEN_OHLC_URL}?{urlencode({'pair': kraken_pair, 'interval': 60})}"
        data = http_json(url)
        if not isinstance(data, dict) or data.get("error"):
            raise RuntimeError(f"Kraken OHLC error for {kraken_pair}: {data.get('error') if isinstance(data, dict) else data}")
        result = data.get("result") or {}
        candles = None
        for key, value in result.items():
            if key != "last" and isinstance(value, list):
                candles = value
                break
        if not candles or len(candles) < MIN_CLOSES:
            raise RuntimeError(f"Insufficient Kraken candles for {kraken_pair}")
        closes = [float(c[4]) for c in candles]
        latest_ts = int(candles[-1][0])
        snapshots[symbol] = (closes[-1], closes, latest_ts)
    return snapshots


def fx_session_open(clock: Any) -> bool:
    if not isinstance(clock, dict):
        return False
    for entry in clock.get("classes", []):
        if isinstance(entry, dict) and entry.get("asset_class") == "fx":
            return bool(entry.get("open")) and bool(entry.get("takes_market_orders")) \
                and entry.get("session") == "regular"
    return False


def parse_positions(response: Any) -> dict[str, float]:
    items = response.get("items") if isinstance(response, dict) else response
    if not isinstance(items, list):
        raise RuntimeError("Unexpected /v1/positions response shape")
    positions = {symbol: 0.0 for symbol in PAIRS}
    for item in items:
        if isinstance(item, dict) and item.get("symbol") in positions:
            qty = float(item.get("qty", 0))
            if not math.isfinite(qty):
                raise RuntimeError("Non-finite position qty")
            positions[item["symbol"]] = qty
    return positions


def fetch_all_orders(base_url: str, api_key: str,
                     get_fn: Callable[[str, str, str], Any] = api_get) -> list[dict[str, Any]]:
    orders: list[dict[str, Any]] = []
    cursor: Any = None
    for _ in range(20):
        params: dict[str, Any] = {"limit": 20}
        if cursor is not None:
            params["cursor"] = cursor
        response = get_fn(base_url, api_key, f"/v1/orders?{urlencode(params)}")
        items = response.get("items") if isinstance(response, dict) else response
        if not isinstance(items, list):
            break
        orders.extend(x for x in items if isinstance(x, dict))
        if not (isinstance(response, dict) and response.get("has_more")):
            break
        cursor = response.get("next_cursor")
        if cursor is None:
            break
    return orders


def run_cycle(*, commit8: str, live: bool, state_path: Path,
              base_url: str = DEFAULT_API_URL, api_key: str = "",
              fetch_closes_fn: Callable[[], dict[str, tuple[float, list[float], int]]] = fetch_closes,
              get_fn: Callable[[str, str, str], Any] = api_get,
              post_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]] = api_post_order,
              now_ts: int | None = None) -> int:
    state = load_state(state_path)
    if state.pop("_corrupt", False):
        log_event({"event": "state_load_warning", "reason": "corrupt_state_file_reset", "live": live})
    if state.get("halted"):
        log_event({"event": "cycle_skipped", "reason": "halted", "live": live, "accepted": False})
        return 0

    if live:
        if not api_key:
            raise RuntimeError("CT_API_KEY is required when LIVE=1")
        try:
            clock = get_fn(base_url, api_key, "/v1/clock")
        except Exception as exc:
            log_event({"event": "cycle_aborted", "reason": f"clock_fetch_failed: {exc}", "live": live})
            return 0
        if not fx_session_open(clock):
            log_event({"event": "cycle_skipped", "reason": "fx_market_closed", "live": live, "accepted": False})
            return 0

    try:
        snapshots = fetch_closes_fn()
    except Exception as exc:
        log_event({"event": "cycle_aborted", "reason": f"price_fetch_failed: {exc}", "live": live})
        return 0
    current_ts = now_ts if now_ts is not None else int(time.time())
    for symbol in PAIRS:
        snap = snapshots.get(symbol)
        if snap is None or not math.isfinite(snap[0]) or snap[0] <= 0:
            log_event({"event": "cycle_aborted", "reason": f"missing_price_{symbol}", "live": live})
            return 0
        age = current_ts - snap[2]
        if age > MAX_CANDLE_AGE_SEC or age < -7200:
            log_event({"event": "cycle_aborted", "reason": f"stale_candles_{symbol}", "live": live})
            return 0

    if live:
        try:
            account = get_fn(base_url, api_key, "/v1/account")
            positions = parse_positions(get_fn(base_url, api_key, "/v1/positions"))
            equity = float(account.get("equity"))
        except Exception as exc:
            log_event({"event": "cycle_aborted", "reason": f"account_fetch_failed: {exc}", "live": live})
            return 0
        if not math.isfinite(equity) or equity <= 0 or equity > MAX_SANITY_EQUITY:
            log_event({"event": "cycle_aborted", "reason": "equity_out_of_sanity_bounds", "live": live})
            return 0
    else:
        equity = ASSUMED_DRY_RUN_EQUITY
        positions = {symbol: 0.0 for symbol in PAIRS}

    signals = {symbol: compute_signal(snapshots[symbol][1]) for symbol in PAIRS}
    hard_stop = equity < HARD_STOP_EQUITY
    targets = compute_targets(signals, equity, flatten=hard_stop)

    api_orders: list[dict[str, Any]] = []
    if live:
        try:
            api_orders = fetch_all_orders(base_url, api_key, get_fn=get_fn)
        except Exception as exc:
            log_event({"event": "orders_recovery_warning",
                       "reason": redact(str(exc), api_key), "live": live})
    next_seq = max(extract_max_counter(api_orders, commit8), int(state.get("counter", 0))) + 1
    flatten_incomplete = False

    for symbol in PAIRS:
        price = snapshots[symbol][0]
        signal = signals[symbol]
        current_usd = positions.get(symbol, 0.0) * usd_per_base(symbol, price)
        target_usd = targets[symbol]
        signal_dict = {"ret24": round(signal.ret24, 6), "ret6": round(signal.ret6, 6),
                       "score": round(signal.score, 6), "strength": round(signal.strength, 4),
                       "active": signal.active, "stretched": signal.stretched, "price": price}
        order_body, reason = plan_order(symbol, target_usd, positions.get(symbol, 0.0), price, equity)
        base_log = {"mode": "live" if live else "dry_run", "hard_stop": hard_stop,
                    "symbol": symbol, "signal": signal_dict,
                    "current_usd": round(current_usd, 2), "target_usd": round(target_usd, 2),
                    "delta_usd": round(target_usd - current_usd, 2), "reason": reason}
        if order_body is None:
            log_event({"event": "decision", **base_log, "client_order_id": None, "accepted": False})
            continue
        if hard_stop and reason == "order_clipped_to_cap":
            flatten_incomplete = True
        cid = format_client_order_id(commit8, next_seq)
        payload = {"client_order_id": cid, **order_body}
        if not live:
            log_event({"event": "planned_order", **base_log, "side": payload["side"],
                       "qty": payload["qty"], "client_order_id": cid, "accepted": False})
            next_seq += 1
            continue
        accepted, order_id, error = False, None, None
        try:
            response = post_fn(base_url, api_key, payload)
            order_obj = response.get("order") if isinstance(response.get("order"), dict) else {}
            receipt = response.get("receipt") if isinstance(response.get("receipt"), dict) else {}
            status = str(order_obj.get("status", "")).lower()
            order_id = receipt.get("order_id") or order_obj.get("id")
            if (order_obj or receipt) and status not in ("rejected", "refused"):
                accepted = True
                state["counter"] = next_seq
                state["last_client_order_id"] = cid
                state["updated_at"] = utc_now_iso()
                save_state(state_path, state)
            else:
                error = f"order_not_accepted_status={status or 'missing_receipt'}"
        except Exception as exc:
            error = redact(str(exc), api_key)
            if "Connection error" in error:
                state["counter"] = next_seq
                state["last_client_order_id"] = cid
                state["updated_at"] = utc_now_iso()
                save_state(state_path, state)
        next_seq += 1
        if hard_stop and not accepted:
            flatten_incomplete = True
        log_event({"event": "order_result", **base_log, "side": payload["side"],
                   "qty": payload["qty"], "client_order_id": cid, "order_id": order_id,
                   "accepted": accepted, **({"error": error} if error else {})})

    if live and hard_stop:
        if flatten_incomplete:
            log_event({"event": "hard_stop_flatten_incomplete", "equity": round(equity, 2), "live": live})
        else:
            state["halted"] = True
            state["halted_at"] = utc_now_iso()
            state["halted_equity"] = round(equity, 2)
            save_state(state_path, state)
            log_event({"event": "hard_stop_triggered", "equity": round(equity, 2), "live": live})
    return 0


def main() -> int:
    commit8 = validate_commit8(os.environ.get("RACE_COMMIT8", ""))
    live = os.environ.get("LIVE", "").strip() == "1"
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if live and not api_key:
        raise RuntimeError("CT_API_KEY is required when LIVE=1")
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or DEFAULT_API_URL
    state_path = Path(os.environ.get("STATE_PATH", "").strip() or DEFAULT_STATE_PATH).expanduser()
    return run_cycle(commit8=commit8, live=live, state_path=state_path,
                     base_url=base_url, api_key=api_key)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        secret = os.environ.get("CT_API_KEY", "").strip()
        log_event({"event": "fatal_error", "error": redact(str(exc), secret), "accepted": False})
        raise SystemExit(1)
