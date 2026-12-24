from __future__ import annotations

import hashlib
import hmac
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional


VALID_MARKETS = {"crypto", "us", "set"}
VALID_REGIMES = {"normal", "defensive", "halt"}


@dataclass
class TargetWeightsPayload:
    market: str
    as_of_ts: str
    valid_until: str
    regime: str
    model_version: str
    weights: Dict[str, float]
    metrics: Dict[str, float] = field(default_factory=dict)
    signature: str = ""

    def canonical_bytes(self) -> bytes:
        body = {
            "market": self.market,
            "as_of_ts": self.as_of_ts,
            "valid_until": self.valid_until,
            "regime": self.regime,
            "model_version": self.model_version,
            "weights": {k: round(float(v), 6) for k, v in sorted(self.weights.items())},
            "metrics": {k: round(float(v), 6) for k, v in sorted(self.metrics.items())},
        }
        return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def sign(self, secret: str) -> str:
        digest = hmac.new(secret.encode("utf-8"), self.canonical_bytes(), hashlib.sha256).hexdigest()
        self.signature = digest
        return digest

    def verify(self, secret: str) -> bool:
        if not self.signature or not secret:
            return False
        expected = hmac.new(secret.encode("utf-8"), self.canonical_bytes(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(self.signature, expected)

    def is_expired(self, now: Optional[datetime] = None) -> bool:
        now = now or datetime.now(timezone.utc)
        try:
            expires = datetime.fromisoformat(self.valid_until)
        except (TypeError, ValueError):
            return True
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return now > expires

    def validate_basic(self) -> List[str]:
        errors: List[str] = []
        if self.market not in VALID_MARKETS:
            errors.append(f"Unsupported market: {self.market}")
        if self.regime not in VALID_REGIMES:
            errors.append(f"Unsupported regime: {self.regime}")
        for sym, w in self.weights.items():
            if isinstance(w, bool) or not isinstance(w, (int, float)):
                errors.append(f"Non-numeric weight for {sym}")
            elif not math.isfinite(w):
                errors.append(f"Non-finite weight for {sym}")
        return errors

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "TargetWeightsPayload":
        return cls(
            market=data["market"],
            as_of_ts=data["as_of_ts"],
            valid_until=data["valid_until"],
            regime=data.get("regime", "normal"),
            model_version=data.get("model_version", "v1"),
            weights={k: float(v) for k, v in data.get("weights", {}).items()},
            metrics={k: float(v) for k, v in data.get("metrics", {}).items()},
            signature=data.get("signature", ""),
        )

    @classmethod
    def create_signed(
        cls,
        market: str,
        weights: Dict[str, float],
        secret: str,
        regime: str = "normal",
        model_version: str = "qlib-lgbm-wfo-v1",
        ttl_hours: int = 36,
        metrics: Optional[Dict[str, float]] = None,
    ) -> "TargetWeightsPayload":
        now = datetime.now(timezone.utc)
        payload = cls(
            market=market,
            as_of_ts=now.isoformat(),
            valid_until=(now + timedelta(hours=ttl_hours)).isoformat(),
            regime=regime,
            model_version=model_version,
            weights={k: round(float(v), 6) for k, v in weights.items()},
            metrics=metrics or {},
        )
        payload.sign(secret)
        return payload
