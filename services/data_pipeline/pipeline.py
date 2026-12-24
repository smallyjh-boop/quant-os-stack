from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

import numpy as np
import pandas as pd

from shared.storage import StateStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s [DATA] %(levelname)s %(message)s")
log = logging.getLogger("data_pipeline")


def fetch_crypto_ohlcv(symbols: List[str], exchange_id: str = "binance", limit: int = 365) -> pd.DataFrame:
    import ccxt  # type: ignore

    ex_cls = getattr(ccxt, exchange_id)
    ex = ex_cls({"enableRateLimit": True})
    frames = []
    for sym in symbols:
        try:
            ohlcv = ex.fetch_ohlcv(sym, timeframe="1d", limit=limit)
            if not ohlcv:
                continue
            df = pd.DataFrame(ohlcv, columns=["ts", "open", "high", "low", "close", "volume"])
            df["date"] = pd.to_datetime(df["ts"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
            df["symbol"] = sym
            frames.append(df[["date", "symbol", "open", "high", "low", "close", "volume"]])
        except Exception as exc:
            log.warning("Crypto fetch failed for %s: %s", sym, exc)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def fetch_yahoo_ohlcv(symbols: List[str], suffix: str = "", period: str = "2y") -> pd.DataFrame:
    import yfinance as yf  # type: ignore

    frames = []
    for sym in symbols:
        ticker = f"{sym}{suffix}"
        try:
            hist = yf.Ticker(ticker).history(period=period, auto_adjust=True)
            if hist.empty:
                continue
            hist = hist.reset_index()
            date_col = "Date" if "Date" in hist.columns else hist.columns[0]
            df = pd.DataFrame(
                {
                    "date": pd.to_datetime(hist[date_col]).dt.strftime("%Y-%m-%d"),
                    "symbol": sym,
                    "open": hist["Open"].astype(float),
                    "high": hist["High"].astype(float),
                    "low": hist["Low"].astype(float),
                    "close": hist["Close"].astype(float),
                    "volume": hist["Volume"].astype(float),
                }
            )
            frames.append(df)
        except Exception as exc:
            log.warning("Yahoo fetch failed for %s: %s", ticker, exc)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def generate_synthetic_ohlcv(symbols: List[str], days: int = 260, seed: int = 42) -> pd.DataFrame:
    """Offline fallback for smoke testing without external network access."""
    rng = np.random.default_rng(seed)
    end = datetime.now(timezone.utc).date()
    dates = [(end - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    frames = []
    for idx, sym in enumerate(symbols):
        drift = 0.0004 + (idx % 5) * 0.00015
        vol = 0.015 + (idx % 3) * 0.006
        rets = rng.normal(drift, vol, size=days)
        close = 100.0 * np.exp(np.cumsum(rets))
        open_p = close * (1.0 + rng.normal(0, 0.003, size=days))
        high = np.maximum(open_p, close) * (1.0 + np.abs(rng.normal(0, 0.005, size=days)))
        low = np.minimum(open_p, close) * (1.0 - np.abs(rng.normal(0, 0.005, size=days)))
        volume = rng.uniform(1e5, 5e6, size=days)
        frames.append(
            pd.DataFrame(
                {
                    "date": dates,
                    "symbol": sym,
                    "open": open_p,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                }
            )
        )
    return pd.concat(frames, ignore_index=True)


def save_market_data(df: pd.DataFrame, market: str, data_dir: Path) -> Path:
    pq_dir = data_dir / "parquet" / market
    qlib_csv_dir = data_dir / "qlib_source" / market
    pq_dir.mkdir(parents=True, exist_ok=True)
    qlib_csv_dir.mkdir(parents=True, exist_ok=True)

    df = df.dropna(subset=["open", "high", "low", "close"]).sort_values(["symbol", "date"]).drop_duplicates(["symbol", "date"])
    out_pq = pq_dir / "ohlcv_1d.parquet"
    df.to_parquet(out_pq, index=False)

    # Export per-symbol CSV ready for Qlib dump_bin.py
    for sym, grp in df.groupby("symbol"):
        safe_sym = sym.replace("/", "_")
        grp[["date", "open", "high", "low", "close", "volume"]].to_csv(qlib_csv_dir / f"{safe_sym}.csv", index=False)

    log.info("[%s] Saved %d rows (%d symbols) -> %s", market, len(df), df["symbol"].nunique(), out_pq)
    return out_pq


def run_pipeline(markets: List[str], data_dir: str = "/data", config_dir: str = "/app/config", synthetic: bool = False) -> None:
    store = StateStore(data_dir=data_dir, config_dir=config_dir)
    universe = store.load_yaml("universe.yaml")

    for market in markets:
        m_cfg = universe.get(market)
        if not m_cfg:
            log.warning("Market %s not found in universe.yaml", market)
            continue
        symbols = m_cfg["symbols"]
        if synthetic:
            df = generate_synthetic_ohlcv(symbols, seed=abs(hash(market)) % 10000)
        elif market == "crypto":
            df = fetch_crypto_ohlcv(symbols, exchange_id=m_cfg.get("exchange", "binance"))
        elif market == "us":
            df = fetch_yahoo_ohlcv(symbols, suffix="")
        elif market == "set":
            df = fetch_yahoo_ohlcv(symbols, suffix=".BK")
        else:
            continue

        if df.empty:
            log.error("[%s] No data fetched; skipping save.", market)
            continue
        save_market_data(df, market, Path(data_dir))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Multi-market data ingestion pipeline")
    parser.add_argument("--markets", default="crypto,us,set")
    parser.add_argument("--data-dir", default="/data")
    parser.add_argument("--config-dir", default="/app/config")
    parser.add_argument("--synthetic", action="store_true", help="Use synthetic OHLCV for offline testing")
    args = parser.parse_args()
    run_pipeline([m.strip() for m in args.markets.split(",") if m.strip()], args.data_dir, args.config_dir, args.synthetic)
