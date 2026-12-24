from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

from services.data_pipeline.pipeline import run_pipeline
from services.exec_nautilus.binance_adapter import BinanceSpotAdapter
from services.exec_nautilus.rebalancer import execute_rebalance_once
from services.exec_settrade.settrade_executor import round_board_lot, run_set_rebalance_once
from services.research_engine.qlib_pipeline import run_research
from shared.risk_guard import RiskGuard, is_live_execution_authorized
from shared.schemas import TargetWeightsPayload
from shared.storage import StateStore


class MockBinanceExchange:
    """Deterministic mock CCXT Binance client for testing live/testnet order flow."""

    def __init__(self) -> None:
        self.balances = {"USDT": 300.0, "BTC": 0.004, "ETH": 0.0}
        self.prices = {"BTC/USDT": 100000.0, "ETH/USDT": 3500.0, "SOL/USDT": 200.0}
        self.submitted_orders: List[Dict[str, Any]] = []
        self._oid = 1

    def load_markets(self) -> dict:
        return {sym: {"limits": {"cost": {"min": 10.0}}} for sym in self.prices}

    def fetch_balance(self) -> dict:
        return {"free": dict(self.balances), "total": dict(self.balances)}

    def fetch_tickers(self, symbols: List[str]) -> dict:
        return {s: {"last": self.prices[s]} for s in symbols if s in self.prices}

    def fetch_order_book(self, symbol: str, limit: int = 5) -> dict:
        px = self.prices[symbol]
        return {"bids": [[px * 0.9998, 10.0]], "asks": [[px * 1.0002, 10.0]]}

    def amount_to_precision(self, symbol: str, amount: float) -> str:
        return f"{amount:.5f}"

    def price_to_precision(self, symbol: str, price: float) -> str:
        return f"{price:.2f}"

    def create_order(self, symbol: str, type: str, side: str, amount: float, price: float = 0.0, params=None) -> dict:
        fill_px = price if price > 0 else self.prices[symbol]
        base = symbol.split("/")[0]
        if side == "sell":
            self.balances[base] = max(0.0, self.balances.get(base, 0.0) - amount)
            self.balances["USDT"] += amount * fill_px
        else:
            self.balances["USDT"] -= amount * fill_px
            self.balances[base] = self.balances.get(base, 0.0) + amount
        oid = str(self._oid)
        self._oid += 1
        rec = {"id": oid, "symbol": symbol, "side": side, "amount": amount, "filled": amount, "average": fill_px, "status": "closed"}
        self.submitted_orders.append(rec)
        return rec

    def fetch_order(self, order_id: str, symbol: str) -> dict:
        for o in self.submitted_orders:
            if o["id"] == order_id:
                return o
        return {"id": order_id, "status": "canceled", "filled": 0.0}

    def cancel_order(self, order_id: str, symbol: str) -> dict:
        return {"id": order_id, "status": "canceled"}


class TestQuantOSStack(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "data"
        self.config_dir = Path(__file__).resolve().parent.parent / "config"
        self.secret = "test_hmac_secret_123456"
        os.environ["WEIGHTS_HMAC_SECRET"] = self.secret
        os.environ["TRADING_MODE"] = "PAPER"
        os.environ["REDIS_HOST"] = ""

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_weight_signing_and_tamper_detection(self) -> None:
        p = TargetWeightsPayload.create_signed("crypto", {"BTC/USDT": 0.2}, self.secret)
        self.assertTrue(p.verify(self.secret))
        p.weights["BTC/USDT"] = 0.99
        self.assertFalse(p.verify(self.secret))

    def test_dual_live_lock(self) -> None:
        self.assertFalse(is_live_execution_authorized("PAPER", "abc", "abc"))
        self.assertFalse(is_live_execution_authorized("LIVE", "wrong", "abc"))
        self.assertTrue(is_live_execution_authorized("LIVE", "abc", "abc"))

    def test_risk_guard_clamping_and_drawdown_kill(self) -> None:
        store = StateStore(str(self.data_dir), str(self.config_dir))
        guard = RiskGuard(store.load_yaml("risk_limits.yaml"), self.secret)
        p = TargetWeightsPayload.create_signed(
            "crypto",
            {"BTC/USDT": 0.60, "ETH/USDT": 0.60, "SOL/USDT": 0.50},
            self.secret,
        )
        res = guard.evaluate_weights(p, current_weights={})
        self.assertTrue(res.approved)
        for v in res.adjusted_weights.values():
            self.assertLessEqual(v, 0.25 + 1e-6)
        self.assertLessEqual(sum(res.adjusted_weights.values()), 0.85 + 1e-6)

        dd_res = guard.evaluate_weights(p, current_weights={}, daily_drawdown_pct=0.05)
        self.assertFalse(dd_res.approved)
        self.assertTrue(dd_res.trigger_kill_switch)

    def test_set_board_lot_rounding(self) -> None:
        self.assertEqual(round_board_lot(385.7, 100), 300)
        self.assertEqual(round_board_lot(99.9, 100), 0)

    def test_binance_live_adapter_sell_before_buy_and_idempotency(self) -> None:
        store = StateStore(str(self.data_dir), str(self.config_dir))
        guard = RiskGuard(store.load_yaml("risk_limits.yaml"), self.secret)
        # Currently holds $400 BTC + $300 USDT = $700 equity. Target: reduce BTC to 0.20, buy ETH 0.25.
        payload = TargetWeightsPayload.create_signed("crypto", {"BTC/USDT": 0.20, "ETH/USDT": 0.25}, self.secret)
        store.save_weights(payload)

        mock_ex = MockBinanceExchange()
        adapter = BinanceSpotAdapter(exchange_client=mock_ex)

        res1 = execute_rebalance_once("crypto", store, guard, live_authorized=True, binance_adapter=adapter)
        self.assertEqual(res1["status"], "ok")
        self.assertEqual(res1["mode"], "LIVE_BINANCE")
        self.assertEqual(len(mock_ex.submitted_orders), 2)
        # Verify SELL executed before BUY
        self.assertEqual(mock_ex.submitted_orders[0]["side"], "sell")
        self.assertEqual(mock_ex.submitted_orders[1]["side"], "buy")

        # Verify idempotency: running again with same signed weights submits 0 duplicate orders
        res2 = execute_rebalance_once("crypto", store, guard, live_authorized=True, binance_adapter=adapter)
        self.assertEqual(res2["status"], "already_executed")
        self.assertEqual(len(mock_ex.submitted_orders), 2)

    def test_full_three_market_paper_cycle(self) -> None:
        run_pipeline(["crypto", "us", "set"], data_dir=str(self.data_dir), config_dir=str(self.config_dir), synthetic=True)
        run_research(["crypto", "us", "set"], data_dir=str(self.data_dir), config_dir=str(self.config_dir))

        store = StateStore(str(self.data_dir), str(self.config_dir))
        guard = RiskGuard(store.load_yaml("risk_limits.yaml"), self.secret)

        r_crypto = execute_rebalance_once("crypto", store, guard, live_authorized=False)
        r_us = execute_rebalance_once("us", store, guard, live_authorized=False)
        r_set = run_set_rebalance_once(store, guard, live_authorized=False)

        self.assertEqual(r_crypto["status"], "ok")
        self.assertEqual(r_us["status"], "ok")
        self.assertEqual(r_set["status"], "ok")
        self.assertGreater(r_crypto["orders"], 0)
        self.assertGreater(r_us["orders"], 0)
        self.assertGreater(r_set["orders"], 0)

        # Verify SET idempotency: running again with same signed weights submits 0 duplicate orders
        r_set_again = run_set_rebalance_once(store, guard, live_authorized=False)
        self.assertEqual(r_set_again["status"], "already_executed")
        self.assertEqual(r_set_again["orders"], 0)

    def test_schema_rejects_non_finite_bool_and_bad_expiry(self) -> None:
        p_inf = TargetWeightsPayload.create_signed("crypto", {"BTC/USDT": 0.2}, self.secret)
        p_inf.weights["BTC/USDT"] = float("inf")
        self.assertTrue(any("Non-finite" in e for e in p_inf.validate_basic()))

        p_bool = TargetWeightsPayload.create_signed("crypto", {"BTC/USDT": 0.2}, self.secret)
        p_bool.weights["BTC/USDT"] = True  # type: ignore[assignment]
        self.assertTrue(any("Non-numeric" in e for e in p_bool.validate_basic()))

        p_bad_ts = TargetWeightsPayload.create_signed("crypto", {"BTC/USDT": 0.2}, self.secret)
        p_bad_ts.valid_until = "not-a-timestamp"
        self.assertTrue(p_bad_ts.is_expired())

    def test_day_start_equity_rollover(self) -> None:
        store = StateStore(str(self.data_dir), str(self.config_dir))
        port = store.load_paper_portfolio("crypto", 10000.0)
        port["equity"] = 12345.0
        port["day_start_equity"] = 10000.0
        port["day_start_date"] = "2000-01-01"
        store.save_paper_portfolio("crypto", port)

        reloaded = store.load_paper_portfolio("crypto", 10000.0)
        self.assertEqual(reloaded["day_start_equity"], 12345.0)
        self.assertNotEqual(reloaded["day_start_date"], "2000-01-01")


if __name__ == "__main__":
    unittest.main()
