from __future__ import annotations

import argparse
import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Dict

import pandas as pd

from shared.risk_guard import RiskGuard, is_live_execution_authorized
from shared.storage import StateStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s [EXEC-SETTRADE] %(levelname)s %(message)s")
log = logging.getLogger("exec_settrade")


def round_board_lot(shares: float, board_lot: int = 100) -> int:
    """Thai SET equities trade in 100-share board lots."""
    return int(math.floor(abs(shares) / board_lot) * board_lot)


def load_set_prices(data_dir: Path) -> Dict[str, float]:
    pq = data_dir / "parquet" / "set" / "ohlcv_1d.parquet"
    if not pq.exists():
        return {}
    df = pd.read_parquet(pq)
    latest = df.sort_values("date").groupby("symbol").tail(1)
    return {row["symbol"]: float(row["close"]) for _, row in latest.iterrows()}


def place_settrade_live_order(symbol: str, side: str, volume: int, price: float) -> str:
    """Submit limit order via official Settrade Open API v2 SDK."""
    from settrade_v2 import Investor  # type: ignore

    investor = Investor(
        app_id=os.environ["SETTRADE_APP_ID"],
        app_secret=os.environ["SETTRADE_APP_SECRET"],
        broker_id=os.environ["SETTRADE_BROKER_ID"],
        app_code=os.environ["SETTRADE_APP_CODE"],
        is_auto_queue=False,
    )
    equity = investor.Equity(account_no=os.environ["SETTRADE_ACCOUNT_NO"])
    res = equity.place_order(
        symbol=symbol,
        price=round(price, 2),
        volume=volume,
        side="Buy" if side == "BUY" else "Sell",
        pin=os.environ["SETTRADE_PIN"],
        price_type="Limit",
        validity_type="Day",
    )
    return str(res)


def _sig_marker_path(store: StateStore, market: str) -> Path:
    return store.state_dir / f"last_executed_sig_{market}.json"


def _already_executed(store: StateStore, market: str, signature: str) -> bool:
    p = _sig_marker_path(store, market)
    if not p.exists():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data.get("signature") == signature
    except Exception:
        return False


def _mark_executed(store: StateStore, market: str, signature: str, mode: str) -> None:
    p = _sig_marker_path(store, market)
    p.write_text(json.dumps({"signature": signature, "mode": mode, "ts": time.time()}), encoding="utf-8")


def run_set_rebalance_once(store: StateStore, guard: RiskGuard, live_authorized: bool) -> Dict[str, object]:
    market = "set"
    payload = store.load_weights(market)
    if payload is None:
        return {"market": market, "status": "no_weights"}

    if payload.signature and _already_executed(store, market, payload.signature):
        return {"market": market, "status": "already_executed", "orders": 0}

    m_cfg = guard.markets_cfg[market]
    portfolio = store.load_paper_portfolio(market, float(m_cfg["initial_paper_equity"]))
    prices = load_set_prices(store.data_dir)
    if not prices:
        return {"market": market, "status": "no_prices"}

    pos_val = sum(qty * prices.get(sym, portfolio["last_prices"].get(sym, 0.0)) for sym, qty in portfolio["positions"].items())
    equity = float(portfolio["cash"]) + float(pos_val)
    portfolio["equity"] = equity
    portfolio["peak_equity"] = max(float(portfolio.get("peak_equity", equity)), equity)
    day_start = float(portfolio.get("day_start_equity", equity))
    daily_dd = max(0.0, (day_start - equity) / max(day_start, 1e-6))
    total_dd = max(0.0, (portfolio["peak_equity"] - equity) / max(portfolio["peak_equity"], 1e-6))

    current_weights = {
        sym: (qty * prices.get(sym, 0.0)) / max(equity, 1e-6)
        for sym, qty in portfolio["positions"].items()
        if qty > 0
    }

    kill_active = store.get_kill_switch("global") or store.get_kill_switch(market)
    decision = guard.evaluate_weights(
        payload=payload,
        current_weights=current_weights,
        daily_drawdown_pct=daily_dd,
        total_drawdown_pct=total_dd,
        kill_switch_active=kill_active,
    )
    if decision.trigger_kill_switch:
        store.set_kill_switch(True, market=market, reason="; ".join(decision.reasons))
        return {"market": market, "status": "kill_switch_triggered", "reasons": decision.reasons}
    if not decision.approved:
        return {"market": market, "status": "rejected", "reasons": decision.reasons}

    has_settrade_creds = bool(os.getenv("SETTRADE_APP_ID") and os.getenv("SETTRADE_APP_SECRET") and os.getenv("SETTRADE_ACCOUNT_NO"))
    mode = "LIVE" if (live_authorized and has_settrade_creds) else "PAPER"
    fee_rate = (float(m_cfg["assumed_fee_bps"]) + float(m_cfg["assumed_slippage_bps"])) / 10000.0
    max_slice = float(m_cfg["max_order_notional"])
    orders = 0

    pending_orders = []
    for sym in sorted(set(portfolio["positions"].keys()) | set(decision.adjusted_weights.keys())):
        price = prices.get(sym)
        if not price or price <= 0:
            continue
        target_val = decision.adjusted_weights.get(sym, 0.0) * equity
        cur_shares = int(portfolio["positions"].get(sym, 0))
        delta_val = target_val - cur_shares * price
        if abs(delta_val) < float(m_cfg["min_order_notional"]):
            continue
        if abs(delta_val) > max_slice:
            delta_val = max_slice if delta_val > 0 else -max_slice

        volume = round_board_lot(delta_val / price, board_lot=100)
        if volume < 100:
            continue
        side = "BUY" if delta_val > 0 else "SELL"
        pending_orders.append((0 if side == "SELL" else 1, sym, side, volume, price))

    pending_orders.sort(key=lambda x: (x[0], x[1]))

    for _, sym, side, volume, price in pending_orders:
        cur_shares = int(portfolio["positions"].get(sym, 0))
        notional = volume * price

        if mode == "PAPER":
            cost = notional * fee_rate
            if side == "BUY":
                if portfolio["cash"] < notional + cost:
                    continue
                portfolio["cash"] -= notional + cost
                portfolio["positions"][sym] = cur_shares + volume
                filled_vol = volume
            else:
                sell_vol = min(volume, cur_shares)
                if sell_vol < 100:
                    continue
                proceeds = sell_vol * price
                portfolio["cash"] += proceeds - proceeds * fee_rate
                rem = cur_shares - sell_vol
                if rem <= 0:
                    portfolio["positions"].pop(sym, None)
                else:
                    portfolio["positions"][sym] = rem
                filled_vol = sell_vol
            portfolio["last_prices"][sym] = price
            store.record_order(market, mode, sym, side, filled_vol, price, "FILLED_PAPER", "100-share board lot")
            orders += 1
        else:
            resp = place_settrade_live_order(sym, side, volume, price)
            store.record_order(market, mode, sym, side, volume, price, "SUBMITTED_LIVE", resp[:200])
            orders += 1

    pos_val = sum(q * prices.get(s, portfolio["last_prices"].get(s, 0.0)) for s, q in portfolio["positions"].items())
    portfolio["equity"] = float(portfolio["cash"]) + float(pos_val)
    store.save_paper_portfolio(market, portfolio)
    if payload.signature:
        _mark_executed(store, market, payload.signature, mode)
    log.info("[set][%s] Done: orders=%d equity=%.2f THB", mode, orders, portfolio["equity"])
    return {"market": market, "mode": mode, "status": "ok", "orders": orders, "equity": portfolio["equity"]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Thai SET executor via Settrade Open API / Paper mode")
    parser.add_argument("--data-dir", default="/data")
    parser.add_argument("--config-dir", default="/app/config")
    parser.add_argument("--loop", type=int, default=0)
    args = parser.parse_args()

    store = StateStore(data_dir=args.data_dir, config_dir=args.config_dir)
    guard = RiskGuard(store.load_yaml("risk_limits.yaml"), os.getenv("WEIGHTS_HMAC_SECRET", "change_this_to_a_strong_random_secret_before_deploy"))
    live_auth = is_live_execution_authorized(
        os.getenv("TRADING_MODE", "PAPER"),
        os.getenv("LIVE_CONFIRM_TOKEN", ""),
        os.getenv("REQUIRED_LIVE_CONFIRM_TOKEN", "I_UNDERSTAND_LIVE_TRADING_RISK"),
    )

    while True:
        try:
            run_set_rebalance_once(store, guard, live_auth)
        except Exception as exc:
            log.exception("[set] Execution error: %s", exc)
        if args.loop <= 0:
            break
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
