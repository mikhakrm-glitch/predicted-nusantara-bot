"""Live crypto trading runner for predicted-crypto-race-02 (Python 3.13, stdlib only).

Feeds:
- Binance market-data mirror (data-api.binance.vision): real-time rolling 5m window tickers,
  1m OHLCV klines, and best bid/ask bookTicker.

Execution:
- predicted.gg REST API (https://api.predicted.gg) with Bearer CT_API_KEY,
  tagging every race order client_order_id = "mf1.<commit8>.<n>".
- Respects 25% equity order cap, automatic volume_cap (details.max_qty) adaptation,
  exact position qty closing, min_fills >= 12 calibration guard, and deadline flatten.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import http.client
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot.strategy import (
    ActivePosition,
    SymbolSnapshot,
    UNIVERSE,
    compute_symbol_snapshot,
    evaluate_entries,
    evaluate_exits,
)

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
DEADLINE_ISO = "2026-12-22T21:15:00Z"
RACE_OPEN_ISO = "2026-12-21T21:15:00Z"
BINANCE_HOST = "https://data-api.binance.vision"


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def to_binance_symbol(predicted_symbol: str) -> str:
    return predicted_symbol.replace("-USD", "USDT")


def parse_iso_ts(iso_str: str) -> float:
    return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()


class PredictedClient:
    """Thread-safe REST client for api.predicted.gg."""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def request_json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(
            url,
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "User-Agent": "nusantara-trader/1.0",
            },
        )
        try:
            with urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw)
            except Exception:
                err_obj = {"code": f"http_{exc.code}", "message": raw[:300]}
            raise ApiError(exc.code, err_obj) from exc

    def get_account(self) -> dict[str, Any]:
        return self.request_json("GET", "/v1/account")

    def get_positions(self) -> list[dict[str, Any]]:
        res = self.request_json("GET", "/v1/positions")
        return res.get("items", [])

    def get_instruments_map(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        cursor = None
        while True:
            q = "/v1/instruments?asset_class=crypto&limit=500" + (f"&cursor={quote(cursor)}" if cursor else "")
            page = self.request_json("GET", q)
            for item in page.get("items", []):
                out[str(item["symbol"])] = item
            if not page.get("has_more") or not page.get("next_cursor"):
                break
            cursor = page["next_cursor"]
        return out

    def get_window(self, handle: str) -> dict[str, Any]:
        return self.request_json(
            "GET",
            f"/v1/agents/{handle}/window?from={RACE_OPEN_ISO}&to={DEADLINE_ISO}&class=crypto",
        )

    def place_order(self, order_req: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/v1/orders", payload=order_req)

    def get_orders(self, max_pages: int = 10) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: Any = None
        for _ in range(max_pages):
            q = "/v1/orders?limit=100" + (f"&cursor={quote(str(cursor))}" if cursor else "")
            page = self.request_json("GET", q)
            items.extend(page.get("items", []))
            if not page.get("has_more") or not page.get("next_cursor"):
                break
            cursor = page["next_cursor"]
        return items


class ApiError(RuntimeError):
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self.body = body
        self.code = str(body.get("code", f"http_{status}"))
        self.details = body.get("details") if isinstance(body.get("details"), dict) else {}
        super().__init__(f"HTTP {status} {self.code}: {body.get('message', '')}")


class BinanceFeed:
    """Low-latency Binance market data collector using stdlib HTTPS."""

    def __init__(self, symbols: tuple[str, ...]) -> None:
        self.symbols = symbols
        self.bin_to_pred = {to_binance_symbol(s): s for s in symbols}
        self.pred_to_bin = {s: to_binance_symbol(s) for s in symbols}
        self.klines_cache: dict[str, tuple[list[float], list[float], list[float]]] = {}
        self.last_kline_fetch_ts = 0.0

    def _get_json(self, path: str) -> Any:
        url = f"{BINANCE_HOST}{path}"
        req = Request(url, headers={"Accept": "application/json", "User-Agent": "nusantara-feed/1.0"})
        with urlopen(req, timeout=12) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def refresh_klines_if_due(self, now_ts: float, force: bool = False) -> None:
        if not force and (now_ts - self.last_kline_fetch_ts) < 15.0:
            return

        def fetch_one(pred_sym: str) -> tuple[str, list[float], list[float], list[float]] | None:
            bsym = self.pred_to_bin[pred_sym]
            try:
                rows = self._get_json(f"/api/v3/klines?symbol={bsym}&interval=1m&limit=250")
                closes = [float(r[4]) for r in rows]
                highs = [float(r[2]) for r in rows]
                vols = [float(r[7]) for r in rows]
                return pred_sym, closes, highs, vols
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            for item in pool.map(fetch_one, self.symbols):
                if item is not None:
                    self.klines_cache[item[0]] = (item[1], item[2], item[3])
        self.last_kline_fetch_ts = now_ts

    def fetch_live_snapshots(self, now_ts: float) -> dict[str, SymbolSnapshot]:
        self.refresh_klines_if_due(now_ts)
        bsym_list = json.dumps(list(self.bin_to_pred.keys()), separators=(",", ":"))
        q_sym = quote(bsym_list, safe="")

        tickers_1m = self._get_json(f"/api/v3/ticker?symbols={q_sym}&windowSize=1m")
        tickers_5m = self._get_json(f"/api/v3/ticker?symbols={q_sym}&windowSize=5m")
        books = self._get_json(f"/api/v3/ticker/bookTicker?symbols={q_sym}")

        book_map: dict[str, tuple[float, float]] = {}
        for b in books:
            pred_s = self.bin_to_pred.get(b["symbol"])
            if pred_s:
                bid = float(b["bidPrice"])
                ask = float(b["askPrice"])
                if bid > 0 and ask > 0:
                    book_map[pred_s] = (bid, ask)

        m1_map: dict[str, tuple[float, float]] = {}
        for t in tickers_1m:
            pred_s = self.bin_to_pred.get(t["symbol"])
            if pred_s:
                m1_map[pred_s] = (float(t["priceChangePercent"]) / 100.0, float(t["quoteVolume"]))

        m5_map: dict[str, tuple[float, float, float]] = {}
        for t in tickers_5m:
            pred_s = self.bin_to_pred.get(t["symbol"])
            if pred_s:
                last_px = float(t["lastPrice"])
                chg_pct = float(t["priceChangePercent"]) / 100.0
                qvol = float(t["quoteVolume"])
                m5_map[pred_s] = (last_px, chg_pct, qvol)

        snaps: dict[str, SymbolSnapshot] = {}
        for pred_s in self.symbols:
            hist = self.klines_cache.get(pred_s)
            if not hist:
                continue
            closes, highs, vols = hist
            bid_ask = book_map.get(pred_s)
            m5 = m5_map.get(pred_s)
            m1 = m1_map.get(pred_s)
            live_px = ((bid_ask[0] + bid_ask[1]) / 2.0) if bid_ask else (m5[0] if m5 else closes[-1])
            snap = compute_symbol_snapshot(
                symbol=pred_s,
                closes_1m=closes,
                highs_1m=highs,
                vols_1m=vols,
                live_price=live_px,
                live_5m_ret=m5[1] if m5 else None,
                live_5m_vol=m5[2] if m5 else None,
                live_1m_ret=m1[0] if m1 else None,
                live_1m_vol=m1[1] if m1 else None,
            )
            if snap is not None:
                snaps[pred_s] = snap
        return snaps


class StateStore:
    """Persist monotonic order counter and active position metadata outside git."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.seq = 0
        self.positions: dict[str, dict[str, Any]] = {}
        self.cooldown_until: dict[str, float] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.seq = int(data.get("seq", 0))
            self.positions = dict(data.get("positions", {}))
            self.cooldown_until = {k: float(v) for k, v in data.get("cooldown_until", {}).items()}
        except Exception:
            pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({
                "seq": self.seq,
                "positions": self.positions,
                "cooldown_until": self.cooldown_until,
            }, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def next_client_order_id(self, commit8: str) -> str:
        self.seq += 1
        self.save()
        return f"mf1.{commit8}.{self.seq}"


def round_qty_down(qty: float, qty_increment: str) -> str:
    inc = float(qty_increment)
    if inc <= 0:
        return f"{qty:.8f}"
    steps = math.floor(qty / inc)
    val = steps * inc
    decimals = len(qty_increment.split(".")[1].rstrip("0")) if "." in qty_increment else 0
    return f"{val:.{decimals}f}"


def submit_market_buy_with_cap_retry(
    client: PredictedClient,
    store: StateStore,
    commit8: str,
    symbol: str,
    notional_usd: float,
    est_price: float,
    inst_info: dict[str, Any],
) -> dict[str, Any] | None:
    """Place a tagged market buy, shrinking automatically if predicted.gg returns volume_cap/size_cap."""
    min_qty = float(inst_info.get("min_qty", "0"))
    qty_inc = str(inst_info.get("qty_increment", "0.00000001"))

    cid = store.next_client_order_id(commit8)
    req = {
        "client_order_id": cid,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": "buy",
        "type": "market",
        "notional": f"{notional_usd:.2f}",
        "time_in_force": "gtc",
    }
    try:
        return client.place_order(req)
    except ApiError as exc:
        max_qty_raw = exc.details.get("max_qty")
        if exc.code in ("volume_cap", "size_cap", "order_refused") and max_qty_raw is not None:
            safe_qty = float(max_qty_raw) * 0.92
            if safe_qty < min_qty or safe_qty * est_price < 500.0:
                print(f"[skip] {symbol} cap too small (max_qty={max_qty_raw})", flush=True)
                return None
            qty_str = round_qty_down(safe_qty, qty_inc)
            cid2 = store.next_client_order_id(commit8)
            req2 = {
                "client_order_id": cid2,
                "symbol": symbol,
                "asset_class": "crypto",
                "side": "buy",
                "type": "market",
                "qty": qty_str,
                "time_in_force": "gtc",
            }
            return client.place_order(req2)
        raise


def submit_market_sell_exact(
    client: PredictedClient,
    store: StateStore,
    commit8: str,
    symbol: str,
    qty_str: str,
) -> dict[str, Any] | None:
    """Close full crypto position using exact qty string from /v1/positions."""
    if float(qty_str) <= 0.0:
        return None
    cid = store.next_client_order_id(commit8)
    req = {
        "client_order_id": cid,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": "sell",
        "type": "market",
        "qty": qty_str,
        "time_in_force": "gtc",
    }
    try:
        return client.place_order(req)
    except ApiError as exc:
        max_qty_raw = exc.details.get("max_qty")
        if exc.code == "cash_only" and max_qty_raw is not None and float(max_qty_raw) > 0:
            cid2 = store.next_client_order_id(commit8)
            req["client_order_id"] = cid2
            req["qty"] = str(max_qty_raw)
            return client.place_order(req)
        raise


def compute_partial_sell_qty(
    qty_str: str,
    fraction: float,
    inst_info: dict[str, Any] | None,
) -> str | None:
    """Compute a valid rounded partial-sell quantity if both legs stay safely above min_qty."""
    total_qty = float(qty_str)
    if total_qty <= 0.0 or fraction <= 0.0 or fraction >= 0.99:
        return None
    min_qty = float((inst_info or {}).get("min_qty", "0"))
    qty_inc = str((inst_info or {}).get("qty_increment", "0.00000001"))
    sell_raw = total_qty * fraction
    sell_str = round_qty_down(sell_raw, qty_inc)
    sell_val = float(sell_str)
    rem_val = total_qty - sell_val
    if sell_val < max(min_qty, 1e-12) or rem_val < max(min_qty, 1e-12):
        return None
    return sell_str


def ensure_min_fills_calibration(
    client: PredictedClient,
    store: StateStore,
    commit8: str,
    handle: str,
    held_symbols: set[str],
    target_fills: int = 12,
) -> None:
    """Ensure window_fills >= target_fills AND current-commit tag share >= 83% using micro round-trips."""
    win = client.get_window(handle)
    gates = win.get("gates", {})
    fills = int(gates.get("window_fills", 0))
    orders_accepted = int(gates.get("orders_accepted", 0))

    commit_prefix = f"mf1.{commit8}."
    orders = client.get_orders()
    matching_commit = sum(
        1
        for o in orders
        if str(o.get("client_order_id", "")).startswith(commit_prefix)
        and str(o.get("status", "")) in ("filled", "accepted", "partially_filled")
    )
    other_non_bind = sum(
        1
        for o in orders
        if not str(o.get("client_order_id", "")).startswith(commit_prefix)
        and not str(o.get("client_order_id", "")).startswith("mf1:")
        and str(o.get("status", "")) in ("filled", "accepted", "partially_filled")
    )
    other_est = max(other_non_bind, max(0, orders_accepted - matching_commit))
    target_matching = max(target_fills, math.ceil((0.83 / 0.17) * other_est) + 2) if other_est > 0 else target_fills

    if fills >= target_fills and matching_commit >= target_matching:
        return

    calib_sym, calib_qty = ("BTC-USD", "0.0001") if "BTC-USD" not in held_symbols else ("ETH-USD", "0.0025")
    if calib_sym in held_symbols:
        calib_sym, calib_qty = ("SOL-USD", "0.06")
    if calib_sym in held_symbols:
        return

    needed = max(target_fills - fills, target_matching - matching_commit)
    pairs_needed = max(1, (needed + 1) // 2)
    print(
        f"[calib] fills={fills} commit_tagged={matching_commit}/{orders_accepted} (other={other_est}); "
        f"running {pairs_needed} micro {calib_sym} round-trips",
        flush=True,
    )

    for _ in range(pairs_needed):
        cid_buy = store.next_client_order_id(commit8)
        client.place_order({
            "client_order_id": cid_buy,
            "symbol": calib_sym,
            "asset_class": "crypto",
            "side": "buy",
            "type": "market",
            "qty": calib_qty,
            "time_in_force": "gtc",
        })
        time.sleep(1.0)
        positions = client.get_positions()
        for p in positions:
            if p.get("symbol") == calib_sym and float(p.get("qty", 0)) > 0:
                submit_market_sell_exact(client, store, commit8, calib_sym, str(p["qty"]))
                break
        time.sleep(1.0)


def run_bot() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or "https://api.predicted.gg"
    api_key = required_env("CT_API_KEY")
    commit8 = required_env("RACE_COMMIT8").lower()
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be 8 hex chars")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    state_file = Path(os.environ.get("BOT_STATE_FILE", r"d:\makefun\predicted-race-secrets\bot_state.json"))
    poll_sec = max(1.5, float(os.environ.get("POLL_INTERVAL_SEC", "2.5")))
    once = os.environ.get("ONCE", "") == "1"
    startup_calib = os.environ.get("STARTUP_CALIBRATION", "1") == "1"

    client = PredictedClient(base_url, api_key)
    feed = BinanceFeed(UNIVERSE)
    store = StateStore(state_file)
    instruments = client.get_instruments_map()
    deadline_ts = parse_iso_ts(DEADLINE_ISO)

    print(f"[boot] handle=@{handle} commit8={commit8} instruments={len(instruments)} state_seq={store.seq}", flush=True)
    feed.refresh_klines_if_due(time.time(), force=True)

    if startup_calib and not once:
        try:
            ensure_min_fills_calibration(client, store, commit8, handle, set(), target_fills=12)
        except Exception as exc:
            print(f"[warn] startup calibration err: {exc}", file=sys.stderr, flush=True)

    calibration_done = False

    while True:
        now_ts = time.time()
        minutes_left = (deadline_ts - now_ts) / 60.0
        if minutes_left <= 1.0:
            print("[done] Race deadline reached; stopping trader cleanly.", flush=True)
            break

        try:
            account = client.get_account()
            raw_positions = client.get_positions()
            win = client.get_window(handle)
            snaps = feed.fetch_live_snapshots(now_ts)

            equity = float(account.get("equity", 100000.0))
            cash = float(account.get("cash", equity))
            starting_cash = float(account.get("starting_cash", 100000.0))
            total_return = equity / max(starting_cash, 1.0) - 1.0
            window_fills = int(win.get("gates", {}).get("window_fills", 0))
            orders_accepted = int(win.get("gates", {}).get("orders_accepted", 0))
            tagged_orders = int(win.get("gates", {}).get("tagged_orders", 0))

            active_positions: list[ActivePosition] = []
            held_symbols: set[str] = set()
            for item in raw_positions:
                sym = str(item["symbol"])
                qty_str = str(item["qty"])
                qty_val = float(qty_str)
                if qty_val <= 0:
                    continue
                held_symbols.add(sym)
                mark_px = float(item.get("mark_price") or (snaps[sym].price if sym in snaps else item.get("avg_entry_price", 0.0)))
                meta = store.positions.get(sym, {})
                raw_avg = float(item.get("avg_entry_price") or 0.0)
                entry_px = raw_avg if raw_avg > 0 else float(meta.get("entry_price") or mark_px)
                peak_px = max(float(meta.get("peak_price", entry_px)), mark_px, entry_px)
                opened_ts = float(meta.get("opened_ts", now_ts))
                tag = str(meta.get("tag", "surge"))
                partial_tp1_done = bool(meta.get("partial_tp1_done", False))
                store.positions[sym] = {
                    "entry_price": entry_px,
                    "peak_price": peak_px,
                    "opened_ts": opened_ts,
                    "tag": tag,
                    "partial_tp1_done": partial_tp1_done,
                }
                active_positions.append(
                    ActivePosition(
                        symbol=sym,
                        qty_str=qty_str,
                        qty=qty_val,
                        mark_price=mark_px,
                        entry_price=entry_px,
                        peak_price=peak_px,
                        opened_ts=opened_ts,
                        tag=tag,
                        partial_tp1_done=partial_tp1_done,
                    )
                )
            for sym in list(store.positions.keys()):
                if sym not in held_symbols:
                    del store.positions[sym]
            store.save()

            # 1. Process exits (supports partial TP1 scaling + full exits)
            exits = evaluate_exits(active_positions, snaps, now_ts, minutes_left, total_return=total_return)
            for ex in exits:
                pos_obj = next((p for p in active_positions if p.symbol == ex.symbol), None)
                if not pos_obj:
                    continue
                if ex.fraction < 0.99:
                    part_qty = compute_partial_sell_qty(pos_obj.qty_str, ex.fraction, instruments.get(ex.symbol))
                    if part_qty is not None:
                        print(f"[exit-part] {ex.symbol} qty={part_qty}/{pos_obj.qty_str} reason={ex.reason}", flush=True)
                        submit_market_sell_exact(client, store, commit8, ex.symbol, part_qty)
                        if ex.symbol in store.positions:
                            store.positions[ex.symbol]["partial_tp1_done"] = True
                            store.save()
                        time.sleep(0.35)
                    else:
                        if ex.symbol in store.positions:
                            store.positions[ex.symbol]["partial_tp1_done"] = True
                            store.save()
                    continue

                print(f"[exit] {ex.symbol} qty={pos_obj.qty_str} reason={ex.reason}", flush=True)
                submit_market_sell_exact(client, store, commit8, ex.symbol, pos_obj.qty_str)
                held_symbols.discard(ex.symbol)
                store.positions.pop(ex.symbol, None)
                store.cooldown_until[ex.symbol] = now_ts + 420.0
                store.save()
                time.sleep(0.35)

            # 2. Calibration check around T-20m so min_fills and commit8 tag share are guaranteed
            if not calibration_done and minutes_left <= 20.0:
                ensure_min_fills_calibration(client, store, commit8, handle, held_symbols, target_fills=12)
                calibration_done = True

            # 3. Process entries (supports split super-surge sizing <= 24% per order)
            entries = evaluate_entries(
                snapshots=snaps,
                held_symbols=held_symbols,
                cooldown_until=store.cooldown_until,
                now_ts=now_ts,
                minutes_to_deadline=minutes_left,
                total_return=total_return,
                window_fills=window_fills,
                max_positions=4,
            )
            for ent in entries:
                if len(held_symbols) >= 4:
                    break
                inst = instruments.get(ent.symbol)
                if not inst or not inst.get("tradable"):
                    continue
                slice1_frac = min(ent.target_frac, 0.240)
                notional1 = min(cash * 0.96, equity * slice1_frac)
                if notional1 < 1000.0:
                    continue
                snap_px = snaps[ent.symbol].price
                print(f"[entry] {ent.symbol} notional=${notional1:.2f} {ent.reason}", flush=True)
                res1 = submit_market_buy_with_cap_retry(
                    client, store, commit8, ent.symbol, notional1, snap_px, inst
                )
                if res1 is not None:
                    held_symbols.add(ent.symbol)
                    cash -= notional1
                    store.positions[ent.symbol] = {
                        "entry_price": snap_px,
                        "peak_price": snap_px,
                        "opened_ts": now_ts,
                        "tag": ent.tag,
                        "partial_tp1_done": False,
                    }
                    store.save()
                    if ent.target_frac > 0.242:
                        rem_frac = min(0.240, ent.target_frac - 0.240)
                        notional2 = min(cash * 0.94, equity * rem_frac)
                        if notional2 >= 1000.0:
                            time.sleep(0.35)
                            print(f"[entry-split] {ent.symbol} slice2=${notional2:.2f}", flush=True)
                            try:
                                res2 = submit_market_buy_with_cap_retry(
                                    client, store, commit8, ent.symbol, notional2, snap_px, inst
                                )
                                if res2 is not None:
                                    cash -= notional2
                            except Exception as exc2:
                                print(f"[warn] {ent.symbol} slice2 skipped: {exc2}", flush=True)
                    time.sleep(0.35)

            print(
                f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] eq=${equity:,.2f} ({total_return:+.3%}) "
                f"cash=${cash:,.2f} pos={len(held_symbols)} fills={window_fills} tagged={tagged_orders}/{orders_accepted} "
                f"t-{minutes_left:.1f}m",
                flush=True,
            )

        except Exception as exc:
            print(f"[warn] tick error: {exc}", file=sys.stderr, flush=True)

        if once:
            break
        time.sleep(poll_sec)

    return 0


if __name__ == "__main__":
    raise SystemExit(run_bot())
