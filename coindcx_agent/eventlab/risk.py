"""How dangerous is it to hold a leveraged position through an event?

For a position opened at the open of the bar after ``time`` (or *held* across
the release bar for macro events), measure the worst move against a long and
against a short within the next hour, and how often that move would liquidate
a position at a given leverage.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

MAINT = 0.005   # maintenance margin, as on Binance-style USDT perps for small sizes


def liq_move(leverage: float) -> float:
    """Price move against you that wipes the margin: 1/leverage minus maintenance."""
    return max(1.0 / leverage - MAINT, 0.0)


def excursions(df: pd.DataFrame, bars: int = 4) -> pd.DataFrame:
    """For every bar t: worst adverse move for a long and a short entered at
    t's open and held ``bars`` bars (t included)."""
    o = df["open"]
    lo = df["low"][::-1].rolling(bars, min_periods=bars).min()[::-1]
    hi = df["high"][::-1].rolling(bars, min_periods=bars).max()[::-1]
    return pd.DataFrame({"long_mae": lo / o - 1, "short_mae": 1 - hi / o}, index=df.index)


def event_risk(data: dict[str, pd.DataFrame], times_by_event: dict[str, pd.DatetimeIndex],
               baseline: dict[str, pd.DatetimeIndex], levs=(5, 10, 20, 50), bars: int = 4) -> pd.DataFrame:
    """Share of (pair, event) windows in which a long or a short would hit
    liquidation, versus same-clock windows on non-event days."""
    rows = []
    exc = {p: excursions(df, bars) for p, df in data.items()}
    for name in times_by_event:
        for label, times in (("event", times_by_event[name]), ("same time, other days", baseline[name])):
            worst, big = [], []
            for p, x in exc.items():
                w = x.reindex(times).dropna()
                worst.append(np.minimum(w["long_mae"], w["short_mae"]).to_numpy())
            w = np.concatenate(worst) if worst else np.array([])
            row = {"event": name, "window": label, "n": len(w),
                   "median_worst_move": float(np.median(-w)) if len(w) else np.nan,
                   "p_move_2pct": float(np.mean(-w >= 0.02)) if len(w) else np.nan}
            for L in levs:
                row[f"liq_{L}x"] = float(np.mean(-w >= liq_move(L))) if len(w) else np.nan
            rows.append(row)
    return pd.DataFrame(rows)
