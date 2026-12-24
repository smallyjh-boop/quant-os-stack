from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import yaml

from shared.schemas import TargetWeightsPayload

try:
    import redis  # type: ignore
except ImportError:
    redis = None


class StateStore:
    """Unified file + SQLite/Redis state store for weights, Kill Switch, and audit logs."""

    def __init__(self, data_dir: str = "/data", config_dir: str = "/app/config") -> None:
        self.data_dir = Path(data_dir)
        self.config_dir = Path(config_dir)
        self.weights_dir = self.data_dir / "weights"
        self.state_dir = self.data_dir / "state"
        self.weights_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "audit.db"
        self._init_db()
        self._redis = self._connect_redis()

    def _connect_redis(self):
        if redis is None:
            return None
        host = os.getenv("REDIS_HOST", "redis")
        password = os.getenv("REDIS_PASSWORD", "")
        if not host:
            return None
        try:
            client = redis.Redis(host=host, port=int(os.getenv("REDIS_PORT", "6379")), password=password or None, decode_responses=True, socket_connect_timeout=1)
            client.ping()
            return client
        except Exception:
            return None

    @contextmanager
    def _connect_db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect_db() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS order_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    market TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity REAL NOT NULL,
                    price REAL NOT NULL,
                    notional REAL NOT NULL,
                    status TEXT NOT NULL,
                    note TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS equity_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    market TEXT NOT NULL,
                    equity REAL NOT NULL,
                    cash REAL NOT NULL,
                    positions_json TEXT NOT NULL
                )
                """
            )

    def load_yaml(self, filename: str) -> dict:
        with open(self.config_dir / filename, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)

    def save_weights(self, payload: TargetWeightsPayload) -> Path:
        target = self.weights_dir / f"target_weights_{payload.market}.json"
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
        return target

    def load_weights(self, market: str) -> Optional[TargetWeightsPayload]:
        target = self.weights_dir / f"target_weights_{market}.json"
        if not target.exists():
            return None
        return TargetWeightsPayload.from_dict(json.loads(target.read_text(encoding="utf-8")))

    def get_kill_switch(self, market: str = "global") -> bool:
        key = f"quant:kill_switch:{market}"
        if self._redis is not None:
            try:
                val = self._redis.get(key)
                if val is not None:
                    return val == "1"
            except Exception:
                pass
        lock_file = self.state_dir / f"kill_switch_{market}.lock"
        return lock_file.exists()

    def set_kill_switch(self, active: bool, market: str = "global", reason: str = "") -> None:
        key = f"quant:kill_switch:{market}"
        if self._redis is not None:
            try:
                self._redis.set(key, "1" if active else "0")
            except Exception:
                pass
        lock_file = self.state_dir / f"kill_switch_{market}.lock"
        if active:
            lock_file.write_text(
                json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "reason": reason}, ensure_ascii=False),
                encoding="utf-8",
            )
        elif lock_file.exists():
            lock_file.unlink()

    def record_order(
        self,
        market: str,
        mode: str,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        status: str,
        note: str = "",
    ) -> None:
        with self._connect_db() as conn:
            conn.execute(
                """
                INSERT INTO order_audit (ts, market, mode, symbol, side, quantity, price, notional, status, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    market,
                    mode,
                    symbol,
                    side,
                    float(quantity),
                    float(price),
                    float(abs(quantity) * price),
                    status,
                    note,
                ),
            )

    def get_recent_orders(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._connect_db() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM order_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def save_paper_portfolio(self, market: str, portfolio: Dict[str, Any]) -> None:
        pfile = self.state_dir / f"paper_portfolio_{market}.json"
        pfile.write_text(json.dumps(portfolio, indent=2, ensure_ascii=False), encoding="utf-8")
        with self._connect_db() as conn:
            conn.execute(
                "INSERT INTO equity_snapshots (ts, market, equity, cash, positions_json) VALUES (?, ?, ?, ?, ?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    market,
                    float(portfolio.get("equity", 0.0)),
                    float(portfolio.get("cash", 0.0)),
                    json.dumps(portfolio.get("positions", {})),
                ),
            )

    def load_paper_portfolio(self, market: str, initial_cash: float) -> Dict[str, Any]:
        pfile = self.state_dir / f"paper_portfolio_{market}.json"
        today = datetime.now(timezone.utc).date().isoformat()
        if pfile.exists():
            portfolio = json.loads(pfile.read_text(encoding="utf-8"))
            if portfolio.get("day_start_date") != today:
                portfolio["day_start_date"] = today
                portfolio["day_start_equity"] = float(portfolio.get("equity", initial_cash))
            return portfolio
        return {
            "market": market,
            "cash": float(initial_cash),
            "equity": float(initial_cash),
            "peak_equity": float(initial_cash),
            "day_start_equity": float(initial_cash),
            "day_start_date": today,
            "positions": {},
            "last_prices": {},
        }
