from __future__ import annotations

from dataclasses import dataclass, field
import hmac
from typing import Dict, List, Optional, Tuple

from shared.schemas import TargetWeightsPayload


@dataclass
class RiskDecision:
    approved: bool
    adjusted_weights: Dict[str, float] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)
    trigger_kill_switch: bool = False


def is_live_execution_authorized(
    trading_mode: str,
    live_confirm_token: str,
    required_token: str,
) -> bool:
    req = required_token.strip()
    return (
        trading_mode.strip().upper() == "LIVE"
        and bool(req)
        and hmac.compare_digest(live_confirm_token.strip(), req)
    )


class RiskGuard:
    """Independent execution-layer hard risk interceptor."""

    def __init__(self, risk_config: dict, secret: str) -> None:
        self.global_cfg = risk_config.get("global", {})
        self.markets_cfg = risk_config.get("markets", {})
        self.secret = secret

    def evaluate_weights(
        self,
        payload: TargetWeightsPayload,
        current_weights: Dict[str, float],
        daily_drawdown_pct: float = 0.0,
        total_drawdown_pct: float = 0.0,
        kill_switch_active: bool = False,
    ) -> RiskDecision:
        reasons: List[str] = []
        basic_errors = payload.validate_basic()
        if basic_errors:
            return RiskDecision(approved=False, reasons=basic_errors)

        if kill_switch_active:
            return RiskDecision(approved=False, reasons=["KILL_SWITCH is active; blocking rebalance."])

        if self.global_cfg.get("require_valid_signature", True) and not payload.verify(self.secret):
            return RiskDecision(approved=False, reasons=["Invalid HMAC signature on target weights."])

        if payload.is_expired():
            return RiskDecision(approved=False, reasons=["Target weights payload is expired."])

        m_cfg = self.markets_cfg.get(payload.market)
        if not m_cfg:
            return RiskDecision(approved=False, reasons=[f"Missing risk config for market {payload.market}"])

        # Drawdown circuit breaker
        max_daily_dd = float(m_cfg["max_daily_drawdown_pct"])
        max_total_dd = float(m_cfg["max_total_drawdown_pct"])
        if daily_drawdown_pct >= max_daily_dd:
            return RiskDecision(
                approved=False,
                reasons=[f"Daily drawdown {daily_drawdown_pct:.2%} >= limit {max_daily_dd:.2%}"],
                trigger_kill_switch=True,
            )
        if total_drawdown_pct >= max_total_dd:
            return RiskDecision(
                approved=False,
                reasons=[f"Total drawdown {total_drawdown_pct:.2%} >= limit {max_total_dd:.2%}"],
                trigger_kill_switch=True,
            )

        # Regime override
        if payload.regime == "halt":
            return RiskDecision(
                approved=True,
                adjusted_weights={},
                reasons=["Regime is HALT; flattening all target weights to 0."],
            )

        scale = 1.0
        if payload.regime == "defensive":
            scale = float(self.global_cfg.get("defensive_exposure_scale", 0.5))
            reasons.append(f"Regime is DEFENSIVE; scaling weights by {scale:.2f}.")

        max_single = float(m_cfg["max_single_position_weight"])
        max_gross = float(m_cfg["max_gross_exposure"])
        max_turnover = float(m_cfg["max_daily_turnover"])

        # Clamp single-position weights
        adjusted: Dict[str, float] = {}
        for sym, raw_w in payload.weights.items():
            w = float(raw_w) * scale
            if abs(w) > max_single:
                clamped = max_single if w > 0 else -max_single
                reasons.append(f"Clamped {sym} weight from {w:.4f} to {clamped:.4f}.")
                w = clamped
            if abs(w) > 1e-6:
                adjusted[sym] = round(w, 6)

        # Clamp gross exposure
        gross = sum(abs(v) for v in adjusted.values())
        if gross > max_gross and gross > 0:
            factor = max_gross / gross
            adjusted = {k: round(v * factor, 6) for k, v in adjusted.items()}
            reasons.append(f"Scaled gross exposure from {gross:.4f} down to {max_gross:.4f}.")

        # Cap daily turnover (one-way sum(|w_new - w_old|) / 2)
        all_syms = set(current_weights.keys()) | set(adjusted.keys())
        turnover = sum(abs(adjusted.get(s, 0.0) - current_weights.get(s, 0.0)) for s in all_syms) / 2.0
        if turnover > max_turnover and turnover > 0:
            blend = max_turnover / turnover
            blended: Dict[str, float] = {}
            for s in all_syms:
                w_old = current_weights.get(s, 0.0)
                w_new = adjusted.get(s, 0.0)
                w_blend = w_old + (w_new - w_old) * blend
                if abs(w_blend) > 1e-6:
                    blended[s] = round(w_blend, 6)
            adjusted = blended
            reasons.append(f"Capped daily turnover from {turnover:.4f} to {max_turnover:.4f}.")

        return RiskDecision(approved=True, adjusted_weights=adjusted, reasons=reasons)

    def check_order_notional(self, market: str, notional: float) -> Tuple[bool, str]:
        m_cfg = self.markets_cfg[market]
        min_n = float(m_cfg["min_order_notional"])
        max_n = float(m_cfg["max_order_notional"])
        if notional < min_n:
            return False, f"Order notional {notional:.2f} below min {min_n:.2f}; skipped."
        if notional > max_n:
            return False, f"Order notional {notional:.2f} exceeds max {max_n:.2f}; split required."
        return True, "OK"
