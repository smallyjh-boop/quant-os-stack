from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from shared.schemas import TargetWeightsPayload
from shared.storage import StateStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s [RESEARCH] %(levelname)s %(message)s")
log = logging.getLogger("research_engine")


def compute_factors(df: pd.DataFrame) -> pd.DataFrame:
    """Compute interpretable, low-overfitting cross-sectional factors."""
    frames = []
    for sym, grp in df.sort_values("date").groupby("symbol"):
        g = grp.copy()
        ret1 = g["close"].pct_change()
        g["mom_5"] = g["close"].pct_change(5)
        g["mom_20"] = g["close"].pct_change(20)
        g["mom_60"] = g["close"].pct_change(60)
        g["vol_20"] = ret1.rolling(20).std()
        g["vol_adj_mom"] = g["mom_20"] / (g["vol_20"] * np.sqrt(20) + 1e-6)
        g["rev_5"] = -g["mom_5"]
        g["vol_ratio"] = g["volume"] / (g["volume"].rolling(20).mean() + 1e-6)
        g["ma_ratio"] = g["close"] / (g["close"].rolling(50).mean() + 1e-6) - 1.0
        # Forward 5-day return target (strictly shifted backward for training only)
        g["target_ret_5d"] = g["close"].shift(-5) / g["close"] - 1.0
        frames.append(g)
    out = pd.concat(frames, ignore_index=True)

    # Cross-sectional z-score normalization per date (zero look-ahead)
    factor_cols = ["mom_20", "mom_60", "vol_20", "vol_adj_mom", "rev_5", "vol_ratio", "ma_ratio"]
    for col in factor_cols:
        out[col] = out.groupby("date")[col].transform(
            lambda s: (s - s.mean()) / (s.std() + 1e-6) if len(s) > 1 else 0.0
        )
    return out


def detect_market_regime(df: pd.DataFrame) -> str:
    """Simple market-wide volatility & trend regime filter."""
    market_close = df.groupby("date")["close"].mean().sort_index()
    if len(market_close) < 60:
        return "normal"
    ma50 = market_close.rolling(50).mean().iloc[-1]
    vol20 = market_close.pct_change().rolling(20).std().iloc[-1]
    vol60 = market_close.pct_change().rolling(60).std().iloc[-1]
    latest = market_close.iloc[-1]
    if latest < ma50 * 0.94 and vol20 > vol60 * 1.5:
        return "defensive"
    return "normal"


def train_and_score_wfo(
    panel: pd.DataFrame,
    factor_cols: List[str],
    top_k: int,
    max_single_weight: float,
    max_gross: float,
) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Walk-forward out-of-sample Ridge/LightGBM scoring + inverse-volatility Top-K weights."""
    dates = sorted(panel["date"].unique())
    if len(dates) < 90:
        raise ValueError(f"Insufficient history ({len(dates)} days); need at least 90.")

    # Strict temporal split: train on earlier 75%, evaluate OOS on next 25% (excluding last 5 unlabeled days)
    trainable = panel.dropna(subset=factor_cols + ["target_ret_5d"])
    train_dates = sorted(trainable["date"].unique())
    split_idx = int(len(train_dates) * 0.75)
    tr_df = trainable[trainable["date"].isin(train_dates[:split_idx])]
    val_df = trainable[trainable["date"].isin(train_dates[split_idx:])]

    X_tr = tr_df[factor_cols].values
    y_tr = tr_df["target_ret_5d"].values
    X_val = val_df[factor_cols].values
    y_val = val_df["target_ret_5d"].values

    # Try LightGBM first; fall back cleanly to L2-regularized Ridge if unavailable
    try:
        import lightgbm as lgb  # type: ignore

        model = lgb.LGBMRegressor(
            n_estimators=80,
            max_depth=3,
            learning_rate=0.05,
            subsample=0.8,
            colsample_bytree=0.8,
            reg_alpha=1.0,
            reg_lambda=5.0,
            random_state=42,
            verbose=-1,
        )
        model.fit(X_tr, y_tr)
        val_pred = model.predict(X_val)
        model_name = "lgbm_wfo_v1"
    except Exception:
        # Pure numpy Ridge regression fallback
        eye = np.eye(X_tr.shape[1]) * 10.0
        coef = np.linalg.solve(X_tr.T @ X_tr + eye, X_tr.T @ y_tr)
        val_pred = X_val @ coef
        model = coef
        model_name = "ridge_wfo_v1"

    # Compute Out-of-Sample Rank IC
    val_eval = val_df[["date", "symbol"]].copy()
    val_eval["pred"] = val_pred
    val_eval["y"] = y_val
    daily_ics = []
    for _, grp in val_eval.groupby("date"):
        if len(grp) >= 4:
            ic = grp["pred"].rank().corr(grp["y"].rank())
            if pd.notna(ic):
                daily_ics.append(float(ic))
    mean_ic = float(np.mean(daily_ics)) if daily_ics else 0.0
    icir = float(mean_ic / (np.std(daily_ics) + 1e-6)) if daily_ics else 0.0

    # Score latest cross-section
    latest_date = dates[-1]
    latest_df = panel[panel["date"] == latest_date].dropna(subset=factor_cols).copy()
    X_latest = latest_df[factor_cols].values
    if isinstance(model, np.ndarray):
        latest_df["score"] = X_latest @ model
    else:
        latest_df["score"] = model.predict(X_latest)

    selected = latest_df.sort_values("score", ascending=False).head(top_k)
    weights: Dict[str, float] = {}
    if not selected.empty:
        # Inverse-volatility weighting within Top-K
        inv_vol = 1.0 / (np.abs(selected["vol_20"].values) + 1.0)
        inv_vol_sum = float(inv_vol.sum())
        if inv_vol_sum > 0:
            raw_w = inv_vol / inv_vol_sum * max_gross
            for sym, w in zip(selected["symbol"].tolist(), raw_w.tolist()):
                weights[sym] = round(min(float(w), max_single_weight), 6)

    metrics = {
        "oos_rank_ic": round(mean_ic, 5),
        "oos_icir": round(icir, 4),
        "n_oos_days": float(len(daily_ics)),
        "selected_count": float(len(weights)),
    }
    log.info("Model=%s | OOS Rank IC=%.4f | ICIR=%.3f | Selected=%s", model_name, mean_ic, icir, list(weights.keys()))
    return weights, metrics


def run_research(markets: List[str], data_dir: str = "/data", config_dir: str = "/app/config") -> None:
    store = StateStore(data_dir=data_dir, config_dir=config_dir)
    universe = store.load_yaml("universe.yaml")
    risk_cfg = store.load_yaml("risk_limits.yaml")
    secret = os.getenv("WEIGHTS_HMAC_SECRET", "change_this_to_a_strong_random_secret_before_deploy")
    ttl_hours = int(risk_cfg.get("global", {}).get("weight_ttl_hours", 36))
    factor_cols = ["mom_20", "mom_60", "vol_20", "vol_adj_mom", "rev_5", "vol_ratio", "ma_ratio"]

    for market in markets:
        pq_path = Path(data_dir) / "parquet" / market / "ohlcv_1d.parquet"
        if not pq_path.exists():
            log.warning("[%s] Missing parquet at %s; run data_pipeline first.", market, pq_path)
            continue

        df = pd.read_parquet(pq_path)
        panel = compute_factors(df)
        regime = detect_market_regime(df)
        m_uni = universe[market]
        m_risk = risk_cfg["markets"][market]

        weights, metrics = train_and_score_wfo(
            panel=panel,
            factor_cols=factor_cols,
            top_k=int(m_uni.get("top_k", 5)),
            max_single_weight=float(m_risk["max_single_position_weight"]),
            max_gross=float(m_risk["max_gross_exposure"]),
        )
        payload = TargetWeightsPayload.create_signed(
            market=market,
            weights=weights,
            secret=secret,
            regime=regime,
            model_version="qlib-wfo-v1",
            ttl_hours=ttl_hours,
            metrics=metrics,
        )
        out_path = store.save_weights(payload)
        log.info("[%s] Signed weights written -> %s (regime=%s)", market, out_path, regime)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Qlib-style WFO research and target weight generator")
    parser.add_argument("--markets", default="crypto,us,set")
    parser.add_argument("--data-dir", default="/data")
    parser.add_argument("--config-dir", default="/app/config")
    args = parser.parse_args()
    run_research([m.strip() for m in args.markets.split(",") if m.strip()], args.data_dir, args.config_dir)
