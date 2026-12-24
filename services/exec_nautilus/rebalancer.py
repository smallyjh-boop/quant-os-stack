from __future__ import annotations

import argparse
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from services.exec_nautilus.binance_adapter import BinanceSpotAdapter
from shared.risk_guard import RiskGuard, is_live_execution_authorized
from shared.storage import StateStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s [EXEC-NAUTILUS] %(levelname)s %(message)s")
log = logging.getLogger("exec_nautilus")


def load_latest_prices(market: str, data_dir: Path) -> Dict[str, float]:
    pq = data_dir / "parquet" / market / "ohlcv_1d.parquet"
    if not pq.exists():
        return {}
    df = pd.read_parquet(pq)
    latest = df.sort_values("date").groupby("symbol").tail(1)
    return {row["symbol"]: float(row["close"]) for _, row in latest.iterrows()}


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


def execute_rebalance_once(
    market: str,
    store: StateStore,
    guard: RiskGuard,
    live_authorized: bool,
    binance_adapter: Optional[BinanceSpotAdapter] = None,
) -> Dict[str, Any]:
    payload = store.load_weights(market)
    if payload is None:
        return {"market": market, "status": "no_weights"}

    # Idempotency guard: prevent duplicate orders on container restart
    if payload.signature and _already_executed(store, market, payload.signature):
        return {"market": market, "status": "already_executed", "orders": 0}

    m_cfg = guard.markets_cfg[market]
    use_binance_live = (
        market == "crypto"
        and os.getenv("CRYPTO_EXCHANGE", "binance").lower() == "binance"
        and (
            binance_adapter is not None
            or (live_authorized and bool(os.getenv("BINANCE_API_KEY") and os.getenv("BINANCE_API_SECRET")))
            or (
                os.getenv("CRYPTO_SANDBOX", "true").lower() in {"1", "true", "yes"}
                and bool(os.getenv("BINANCE_API_KEY") and os.getenv("BINANCE_API_SECRET"))
            )
        )
    )

    if use_binance_live:
        adapter = binance_adapter or BinanceSpotAdapter()
        universe_syms = sorted(set(store.load_yaml("universe.yaml")["crypto"]["symbols"]) | set(payload.weights.keys()))
        equity, free_cash, positions, prices = adapter.fetch_account_state(universe_syms)
        portfolio = store.load_paper_portfolio(market, equity)
        portfolio["equity"] = equity
        portfolio["cash"] = free_cash
        portfolio["positions"] = positions
        portfolio["last_prices"] = prices
        mode = "LIVE_BINANCE" if live_authorized else "TESTNET_BINANCE"
    else:
        adapter = None
        portfolio = store.load_paper_portfolio(market, float(m_cfg["initial_paper_equity"]))
        prices = load_latest_prices(market, store.data_dir)
        if not prices:
            return {"market": market, "status": "no_prices"}
        pos_value = sum(qty * prices.get(sym, portfolio["last_prices"].get(sym, 0.0)) for sym, qty in portfolio["positions"].items())
        equity = float(portfolio["cash"]) + float(pos_value)
        portfolio["equity"] = equity
        mode = "LIVE" if live_authorized else "PAPER"

    if equity <= 0:
        return {"market": market, "status": "zero_equity"}

    portfolio["peak_equity"] = max(float(portfolio.get("peak_equity", equity)), equity)
    day_start = float(portfolio.get("day_start_equity", equity))
    daily_dd = max(0.0, (day_start - equity) / max(day_start, 1e-6))
    total_dd = max(0.0, (portfolio["peak_equity"] - equity) / max(portfolio["peak_equity"], 1e-6))

    current_weights = {
        sym: (qty * prices.get(sym, 0.0)) / max(equity, 1e-6)
        for sym, qty in portfolio["positions"].items()
        if abs(qty) > 1e-9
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
        log.critical("[%s] KILL SWITCH TRIGGERED: %s", market, decision.reasons)
        return {"market": market, "status": "kill_switch_triggered", "reasons": decision.reasons}

    if not decision.approved:
        log.warning("[%s] Rebalance rejected by RiskGuard: %s", market, decision.reasons)
        return {"market": market, "status": "rejected", "reasons": decision.reasons}

    # Build delta orders and sort SELL before BUY so cash is freed before buying
    pending_orders = []
    all_syms = sorted(set(portfolio["positions"].keys()) | set(decision.adjusted_weights.keys()))
    for sym in all_syms:
        price = prices.get(sym)
        if not price or price <= 0:
            continue
        target_val = decision.adjusted_weights.get(sym, 0.0) * equity
        current_qty = float(portfolio["positions"].get(sym, 0.0))
        delta_val = target_val - current_qty * price
        notional = abs(delta_val)
        if notional < float(m_cfg["min_order_notional"]):
            continue
        max_slice = float(m_cfg["max_order_notional"])
        if notional > max_slice:
            delta_val = max_slice if delta_val > 0 else -max_slice
            notional = max_slice
        side = "BUY" if delta_val > 0 else "SELL"
        qty = abs(delta_val) / price
        pending_orders.append((0 if side == "SELL" else 1, sym, side, qty, price, notional))

    pending_orders.sort(key=lambda x: (x[0], x[1]))
    fee_rate = (float(m_cfg["assumed_fee_bps"]) + float(m_cfg["assumed_slippage_bps"])) / 10000.0
    executed_orders = 0

    for _, sym, side, qty, price, notional in pending_orders:
        current_qty = float(portfolio["positions"].get(sym, 0.0))
        if adapter is not None:
            receipt = adapter.place_maker_limit_order(
                symbol=sym,
                side=side,
                raw_qty=qty,
                ref_price=price,
                timeout_sec=int(os.getenv("BINANCE_ORDER_TIMEOUT_SEC", "12")),
                fallback_market=os.getenv("BINANCE_FALLBACK_MARKET", "false").lower() in {"1", "true"},
            )
            store.record_order(
                market,
                mode,
                sym,
                side,
                receipt.filled_qty if receipt.filled_qty > 0 else receipt.requested_qty,
                receipt.avg_fill_price if receipt.avg_fill_price > 0 else price,
                receipt.status,
                receipt.note,
            )
            if receipt.filled_qty > 0:
                executed_orders += 1
        elif mode == "PAPER":
            cost = notional * fee_rate
            if side == "BUY":
                if portfolio["cash"] < notional + cost:
                    continue
                portfolio["cash"] -= notional + cost
                portfolio["positions"][sym] = current_qty + qty
            else:
                sell_qty = min(qty, current_qty)
                if sell_qty <= 0:
                    continue
                proceeds = sell_qty * price
                portfolio["cash"] += proceeds - proceeds * fee_rate
                new_qty = current_qty - sell_qty
                if new_qty <= 1e-8:
                    portfolio["positions"].pop(sym, None)
                else:
                    portfolio["positions"][sym] = new_qty
                qty = sell_qty
            portfolio["last_prices"][sym] = price
            store.record_order(market, mode, sym, side, qty, price, "FILLED_PAPER", "; ".join(decision.reasons))
            executed_orders += 1
        else:
            log.info("[%s][LIVE] IBKR/Nautilus route %s %.6f %s @ %.4f", market, side, qty, sym, price)
            store.record_order(market, mode, sym, side, qty, price, "ROUTED_LIVE", "IBKR/Nautilus adapter hook")
            executed_orders += 1

    # Post-trade reconciliation
    if adapter is not None:
        universe_syms = sorted(set(store.load_yaml("universe.yaml")["crypto"]["symbols"]) | set(payload.weights.keys()))
        equity, free_cash, positions, prices = adapter.fetch_account_state(universe_syms)
        portfolio["equity"] = equity
        portfolio["cash"] = free_cash
        portfolio["positions"] = positions
        portfolio["last_prices"] = prices
    else:
        pos_value = sum(q * prices.get(s, portfolio["last_prices"].get(s, 0.0)) for s, q in portfolio["positions"].items())
        portfolio["equity"] = float(portfolio["cash"]) + float(pos_value)

    store.save_paper_portfolio(market, portfolio)
    if payload.signature:
        _mark_executed(store, market, payload.signature, mode)

    log.info("[%s][%s] Rebalance done: orders=%d equity=%.2f cash=%.2f", market, mode, executed_orders, portfolio["equity"], portfolio["cash"])
    return {"market": market, "mode": mode, "status": "ok", "orders": executed_orders, "equity": portfolio["equity"]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Crypto (Binance) & US execution rebalancer")
    parser.add_argument("--markets", default="crypto,us")
    parser.add_argument("--data-dir", default="/data")
    parser.add_argument("--config-dir", default="/app/config")
    parser.add_argument("--loop", type=int, default=0, help="Polling interval seconds (0 = run once)")
    args = parser.parse_args()

    store = StateStore(data_dir=args.data_dir, config_dir=args.config_dir)
    risk_cfg = store.load_yaml("risk_limits.yaml")
    secret = os.getenv("WEIGHTS_HMAC_SECRET", "change_this_to_a_strong_random_secret_before_deploy")
    guard = RiskGuard(risk_cfg, secret)
    live_auth = is_live_execution_authorized(
        os.getenv("TRADING_MODE", "PAPER"),
        os.getenv("LIVE_CONFIRM_TOKEN", ""),
        os.getenv("REQUIRED_LIVE_CONFIRM_TOKEN", "I_UNDERSTAND_LIVE_TRADING_RISK"),
    )
    markets = [m.strip() for m in args.markets.split(",") if m.strip()]
    log.info("Starting exec_nautilus | markets=%s | live_authorized=%s", markets, live_auth)

    while True:
        for m in markets:
            try:
                execute_rebalance_once(m, store, guard, live_auth)
            except Exception as exc:
                log.exception("[%s] Unhandled execution error: %s", m, exc)
        if args.loop <= 0:
            break
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
