from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger("binance_adapter")


@dataclass
class ExecutionReceipt:
    symbol: str
    side: str
    requested_qty: float
    filled_qty: float
    ref_price: float
    avg_fill_price: float
    slippage_bps: float
    order_id: str
    status: str
    note: str = ""


class BinanceSpotAdapter:
    """Production-hardened Binance Spot adapter (supports Testnet & Live via CCXT)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        sandbox: Optional[bool] = None,
        exchange_client: Any = None,
    ) -> None:
        self.quote = "USDT"
        if exchange_client is not None:
            self.ex = exchange_client
        else:
            import ccxt  # type: ignore

            key = api_key if api_key is not None else os.getenv("BINANCE_API_KEY", "")
            secret = api_secret if api_secret is not None else os.getenv("BINANCE_API_SECRET", "")
            use_sandbox = (
                sandbox
                if sandbox is not None
                else os.getenv("CRYPTO_SANDBOX", "true").strip().lower() in {"1", "true", "yes"}
            )
            self.ex = ccxt.binance(
                {
                    "apiKey": key,
                    "secret": secret,
                    "enableRateLimit": True,
                    "options": {"defaultType": "spot", "adjustForTimeDifference": True},
                }
            )
            if use_sandbox:
                self.ex.set_sandbox_mode(True)
                log.info("BinanceSpotAdapter initialized in TESTNET (sandbox) mode.")
            else:
                log.warning("BinanceSpotAdapter initialized in LIVE PRODUCTION mode.")
        self.markets = self.ex.load_markets()

    def fetch_account_state(self, universe_symbols: List[str]) -> Tuple[float, float, Dict[str, float], Dict[str, float]]:
        """Return (total_equity_usdt, free_usdt, positions_qty, latest_prices)."""
        bal = self.ex.fetch_balance()
        free_usdt = float(bal.get("free", {}).get(self.quote, 0.0) or 0.0)
        total_usdt = float(bal.get("total", {}).get(self.quote, 0.0) or 0.0)

        tickers = self.ex.fetch_tickers(universe_symbols)
        prices: Dict[str, float] = {}
        positions: Dict[str, float] = {}
        pos_value = 0.0

        for sym in universe_symbols:
            t = tickers.get(sym) or {}
            px = float(t.get("last") or t.get("close") or t.get("bid") or 0.0)
            if px > 0:
                prices[sym] = px
            base_asset = sym.split("/")[0]
            qty = float(bal.get("total", {}).get(base_asset, 0.0) or 0.0)
            if qty > 0 and px > 0 and qty * px >= 1.0:
                positions[sym] = qty
                pos_value += qty * px

        total_equity = total_usdt + pos_value
        return total_equity, free_usdt, positions, prices

    def min_notional(self, symbol: str) -> float:
        m = self.markets.get(symbol, {})
        cost_min = (m.get("limits", {}).get("cost", {}) or {}).get("min")
        return float(cost_min) if cost_min else 10.0

    def place_maker_limit_order(
        self,
        symbol: str,
        side: str,
        raw_qty: float,
        ref_price: float,
        timeout_sec: int = 12,
        fallback_market: bool = False,
    ) -> ExecutionReceipt:
        """Place a Post-Only (LIMIT_MAKER) order at top-of-book, poll briefly, cancel residual."""
        ob = self.ex.fetch_order_book(symbol, limit=5)
        best_bid = float(ob["bids"][0][0]) if ob.get("bids") else ref_price
        best_ask = float(ob["asks"][0][0]) if ob.get("asks") else ref_price
        limit_px = best_bid if side == "BUY" else best_ask

        qty_str = self.ex.amount_to_precision(symbol, raw_qty)
        px_str = self.ex.price_to_precision(symbol, limit_px)
        qty = float(qty_str)
        px = float(px_str)

        if qty <= 0 or qty * px < self.min_notional(symbol):
            return ExecutionReceipt(
                symbol=symbol,
                side=side,
                requested_qty=raw_qty,
                filled_qty=0.0,
                ref_price=ref_price,
                avg_fill_price=0.0,
                slippage_bps=0.0,
                order_id="",
                status="SKIPPED_MIN_NOTIONAL",
                note=f"Adjusted notional {qty * px:.2f} < Binance min {self.min_notional(symbol):.2f}",
            )

        side_lc = side.lower()
        try:
            order = self.ex.create_order(
                symbol=symbol,
                type="limit",
                side=side_lc,
                amount=qty,
                price=px,
                params={"timeInForce": "GTX"},  # Post-Only (Maker only)
            )
        except Exception as exc:
            log.warning("[%s] Post-Only limit rejected (%s); fallback_market=%s", symbol, exc, fallback_market)
            if not fallback_market:
                return ExecutionReceipt(
                    symbol=symbol,
                    side=side,
                    requested_qty=qty,
                    filled_qty=0.0,
                    ref_price=ref_price,
                    avg_fill_price=0.0,
                    slippage_bps=0.0,
                    order_id="",
                    status="REJECTED_POST_ONLY",
                    note=str(exc)[:180],
                )
            order = self.ex.create_order(symbol=symbol, type="market", side=side_lc, amount=qty)

        order_id = str(order.get("id", ""))
        deadline = time.time() + max(timeout_sec, 0)
        latest = order
        while order_id and latest.get("status") not in {"closed", "canceled", "rejected"} and time.time() < deadline:
            time.sleep(min(2.0, max(0.2, deadline - time.time())))
            latest = self.ex.fetch_order(order_id, symbol)

        # Cancel any unfilled residual so stale resting orders never drift
        if order_id and latest.get("status") not in {"closed", "canceled", "rejected"}:
            try:
                self.ex.cancel_order(order_id, symbol)
                latest = self.ex.fetch_order(order_id, symbol)
            except Exception as exc:
                log.warning("[%s] Cancel residual order %s failed: %s", symbol, order_id, exc)

        filled = float(latest.get("filled") or 0.0)
        avg_px = float(latest.get("average") or latest.get("price") or px)
        if filled > 0 and ref_price > 0:
            signed_diff = (avg_px - ref_price) / ref_price if side == "BUY" else (ref_price - avg_px) / ref_price
            slippage_bps = round(signed_diff * 10000.0, 2)
        else:
            slippage_bps = 0.0

        status = "FILLED_LIVE" if filled >= qty * 0.99 else ("PARTIAL_LIVE" if filled > 0 else "UNFILLED_CANCELED")
        return ExecutionReceipt(
            symbol=symbol,
            side=side,
            requested_qty=qty,
            filled_qty=filled,
            ref_price=ref_price,
            avg_fill_price=avg_px,
            slippage_bps=slippage_bps,
            order_id=order_id,
            status=status,
            note=f"slippage={slippage_bps}bps order_id={order_id}",
        )
