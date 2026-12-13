"""CoinDCX perpetual-futures candles (``pcode=f``), cached as CSV.

CoinDCX's ``B-XXX_USDT`` futures mirror Binance USDT-M perpetuals, so these
candles are what the account actually traded against.
"""

from __future__ import annotations

import time
from pathlib import Path

import pandas as pd
import requests

URL = "https://public.coindcx.com/market_data/candlesticks"
RES_SECONDS = {"1": 60, "5": 300, "15": 900, "60": 3600}


def _get(params: dict, tries: int = 4) -> list[dict]:
    for i in range(tries):
        try:
            r = requests.get(URL, params=params, timeout=30)
            r.raise_for_status()
            body = r.json()
            return body.get("data", []) if body.get("s") == "ok" else []
        except (requests.RequestException, ValueError):
            if i == tries - 1:
                raise
            time.sleep(2 ** i)
    return []


def to_frame(rows: list[dict]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"],
                            index=pd.DatetimeIndex([], name="time", tz="UTC"))
    df = pd.DataFrame(rows)[["time", "open", "high", "low", "close", "volume"]]
    df["time"] = pd.to_datetime(df["time"], unit="ms", utc=True)
    df = df.drop_duplicates("time").sort_values("time").set_index("time")
    return df.astype(float)


def fetch(pair: str, start: pd.Timestamp, end: pd.Timestamp, resolution: str = "15",
          chunk_days: int = 20) -> pd.DataFrame:
    frames, cur = [], int(start.timestamp())
    stop = int(end.timestamp())
    step = chunk_days * 86400
    while cur < stop:
        nxt = min(cur + step, stop)
        frames.append(to_frame(_get({"pair": pair, "from": cur, "to": nxt,
                                     "resolution": resolution, "pcode": "f"})))
        cur = nxt
    df = pd.concat(frames) if frames else to_frame([])
    df = df[~df.index.duplicated(keep="last")].sort_index()
    # drop the still-forming bar
    if len(df) and df.index[-1].timestamp() + RES_SECONDS[resolution] > time.time():
        df = df.iloc[:-1]
    return df


def regularize(df: pd.DataFrame, resolution: str = "15") -> pd.DataFrame:
    """Put candles on a complete time grid so that "h bars later" always means
    h x resolution later. Missing bars (exchange outages) become flat bars at
    the previous close with zero volume."""
    df = df.apply(pd.to_numeric, errors="coerce").dropna()
    grid = pd.date_range(df.index[0], df.index[-1], freq=f"{RES_SECONDS[resolution]}s", tz="UTC", name="time")
    out = df.reindex(grid)
    close = out["close"].ffill()
    for c in ("open", "high", "low"):
        out[c] = out[c].fillna(close)
    out["close"] = close
    out["volume"] = out["volume"].fillna(0.0)
    return trim_leading_gaps(out, df.index)


def trim_leading_gaps(full: pd.DataFrame, real: pd.DatetimeIndex, max_gap: str = "1D") -> pd.DataFrame:
    """Start the series after the last outage longer than ``max_gap``: some
    contracts have months-long holes in early 2023 that would otherwise look
    like perfectly flat markets."""
    gaps = real.to_series().diff()
    long = gaps[gaps > pd.Timedelta(max_gap)]
    if len(long):
        return full.loc[long.index[-1]:]
    return full


def load(pair: str, start: str, end: str | None = None, resolution: str = "15",
         data_dir: str = "data/futures", refresh: bool = False) -> pd.DataFrame:
    """Cached load. The cache file is keyed by pair and resolution."""
    path = Path(data_dir) / f"{pair}_{resolution}.csv"
    meta = path.with_suffix(".range")          # the range that was requested last time
    s = pd.Timestamp(start, tz="UTC")
    e = pd.Timestamp(end, tz="UTC") if end else pd.Timestamp.now(tz="UTC")
    if path.exists() and not refresh:
        df = pd.read_csv(path, index_col="time", parse_dates=["time"])
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC")
        asked = pd.Timestamp(meta.read_text().split()[0]) if meta.exists() else (df.index[0] if len(df) else e)
        if asked.tz is None:
            asked = asked.tz_localize("UTC")
        # a contract may list later than ``start``: what matters is that we asked from ``start``
        if len(df) and min(asked, df.index[0]) <= s + pd.Timedelta(days=2) and df.index[-1] >= e - pd.Timedelta(days=2):
            return regularize(df.loc[s:e], resolution)
    df = fetch(pair, s, e, resolution)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path)
    meta.write_text(f"{s.isoformat()} {e.isoformat()}")
    return regularize(df, resolution)
