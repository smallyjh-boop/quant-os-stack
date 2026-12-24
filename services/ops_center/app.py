from __future__ import annotations

import hmac
import os
from typing import Optional

import requests
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse

from shared.storage import StateStore

app = FastAPI(title="Quant OS Stack — Ops & Risk Center", version="1.0.0")


def get_store() -> StateStore:
    return StateStore(
        data_dir=os.getenv("QUANT_DATA_DIR", "/data"),
        config_dir=os.getenv("QUANT_CONFIG_DIR", "/app/config"),
    )


def send_telegram(text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=5,
        )
        return r.status_code == 200
    except Exception:
        return False


def _verify_token(x_ops_token: Optional[str]) -> None:
    expected = os.getenv("OPS_API_TOKEN", "change_me_ops_token")
    if not x_ops_token or not hmac.compare_digest(x_ops_token, expected):
        raise HTTPException(status_code=401, detail="Invalid X-Ops-Token")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "trading_mode": os.getenv("TRADING_MODE", "PAPER")}


@app.get("/api/status")
def status() -> dict:
    store = get_store()
    risk_cfg = store.load_yaml("risk_limits.yaml")
    markets = {}
    for m in ("crypto", "us", "set"):
        w = store.load_weights(m)
        init_eq = float(risk_cfg["markets"][m]["initial_paper_equity"])
        port = store.load_paper_portfolio(m, init_eq)
        markets[m] = {
            "kill_switch": store.get_kill_switch(m),
            "equity": round(float(port.get("equity", init_eq)), 2),
            "cash": round(float(port.get("cash", init_eq)), 2),
            "positions": port.get("positions", {}),
            "latest_weights": w.to_dict() if w else None,
        }
    return {
        "trading_mode": os.getenv("TRADING_MODE", "PAPER"),
        "global_kill_switch": store.get_kill_switch("global"),
        "markets": markets,
        "recent_orders": store.get_recent_orders(20),
    }


@app.post("/api/kill-switch/{scope}")
def set_kill_switch(
    scope: str,
    active: bool = True,
    reason: str = "manual_trigger",
    x_ops_token: Optional[str] = Header(default=None),
) -> dict:
    _verify_token(x_ops_token)
    if scope not in {"global", "crypto", "us", "set"}:
        raise HTTPException(status_code=400, detail="Invalid scope")
    store = get_store()
    store.set_kill_switch(active=active, market=scope, reason=reason)
    msg = f"[Quant-OS] Kill Switch ({scope}) -> {'ON' if active else 'OFF'} | reason={reason}"
    send_telegram(msg)
    return {"scope": scope, "active": active, "reason": reason}


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>Quant OS Stack — 监控面板</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #0f172a; color: #e2e8f0; margin: 24px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 16px; }
    .badge { display: inline-block; padding: 3px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; }
    .ok { background: #14532d; color: #86efac; }
    .warn { background: #7f1d1d; color: #fca5a5; }
    table { width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 13px; }
    th, td { border-bottom: 1px solid #334155; padding: 6px 8px; text-align: left; }
    pre { white-space: pre-wrap; font-size: 12px; color: #94a3b8; }
  </style>
</head>
<body>
  <h2>Quant OS Stack — 三市场监控与风控中心</h2>
  <div id="summary">加载中...</div>
  <div id="markets" class="grid" style="margin-top:16px;"></div>
  <div class="card" style="margin-top:16px;">
    <h3>最近成交与审计记录</h3>
    <table id="orders"><thead><tr><th>时间</th><th>市场</th><th>模式</th><th>标的</th><th>方向</th><th>数量</th><th>价格</th><th>状态</th></tr></thead><tbody></tbody></table>
  </div>
  <script>
    async function refresh() {
      const res = await fetch('/api/status');
      const d = await res.json();
      document.getElementById('summary').innerHTML =
        `模式: <span class="badge ok">${d.trading_mode}</span> &nbsp; 全局熔断: <span class="badge ${d.global_kill_switch ? 'warn' : 'ok'}">${d.global_kill_switch ? '已触发 HALT' : '正常'}</span>`;
      const mDiv = document.getElementById('markets');
      mDiv.innerHTML = Object.entries(d.markets).map(([k, v]) => `
        <div class="card">
          <h3>${k.toUpperCase()} <span class="badge ${v.kill_switch ? 'warn' : 'ok'}">${v.kill_switch ? 'HALT' : 'ACTIVE'}</span></h3>
          <div>总净值: <b>${v.equity}</b> | 现金: ${v.cash}</div>
          <pre>持仓: ${JSON.stringify(v.positions, null, 2)}</pre>
        </div>`).join('');
      const tbody = document.querySelector('#orders tbody');
      tbody.innerHTML = d.recent_orders.map(o =>
        `<tr><td>${o.ts.slice(0,19)}</td><td>${o.market}</td><td>${o.mode}</td><td>${o.symbol}</td><td>${o.side}</td><td>${o.quantity.toFixed(4)}</td><td>${o.price.toFixed(2)}</td><td>${o.status}</td></tr>`
      ).join('');
    }
    refresh();
    setInterval(refresh, 15000);
  </script>
</body>
</html>"""
