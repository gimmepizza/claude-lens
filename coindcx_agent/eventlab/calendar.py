"""Scheduled US macro events, with release times converted to UTC.

Dates are typed in from the official schedules (BLS for CPI, the Federal Reserve
for FOMC). Because a wrong date would silently poison an event study, every
event can be *checked against the market*: a real 08:30 ET release shows up as a
volatility spike in that exact 15-minute bar. ``spike_ratio`` measures that
spike; the typed dates are checked as a group against random days.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ET = ZoneInfo("America/New_York")

# FOMC statement days (statement at 14:00 ET).
FOMC = [
    "2023-02-01", "2023-03-22", "2023-05-03", "2023-06-14", "2023-07-26", "2023-09-20", "2023-11-01", "2023-12-13",
    "2024-01-31", "2024-03-20", "2024-05-01", "2024-06-12", "2024-07-31", "2024-09-18", "2024-11-07", "2024-12-18",
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18", "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
]

# US CPI release days (08:30 ET). The November 2025 release was cancelled
# (government shutdown); October 2025's came late on the 24th.
CPI = [
    "2023-01-12", "2023-02-14", "2023-03-14", "2023-04-12", "2023-05-10", "2023-06-13",
    "2023-07-12", "2023-08-10", "2023-09-13", "2023-10-12", "2023-11-14", "2023-12-12",
    "2024-01-11", "2024-02-13", "2024-03-12", "2024-04-10", "2024-05-15", "2024-06-12",
    "2024-07-11", "2024-08-14", "2024-09-11", "2024-10-10", "2024-11-13", "2024-12-11",
    "2025-01-15", "2025-02-12", "2025-03-12", "2025-04-10", "2025-05-13", "2025-06-11",
    "2025-07-15", "2025-08-12", "2025-09-11", "2025-10-24", "2025-12-18",
]


def et_to_utc(d: str | date, hh: int, mm: int) -> pd.Timestamp:
    d = pd.Timestamp(d).date()
    return pd.Timestamp(datetime.combine(d, time(hh, mm), tzinfo=ET)).tz_convert("UTC")


# Jobs-report days that are not the first Friday: holiday moves and the
# October-November 2025 shutdown (September's report came on 20 Nov 2025,
# October and November's together on 16 Dec 2025).
NFP_MOVED = {(2025, 7): "2025-07-03", (2025, 10): None, (2025, 11): "2025-11-20",
             (2025, 12): "2025-12-16", (2026, 7): "2026-07-02"}


def nfp_dates(start: str, end: str) -> list[date]:
    """US jobs report: the first Friday of the month, except January when the
    first Friday falls on the 1st-2nd (it then moves a week), and NFP_MOVED."""
    out = []
    for m in pd.date_range(start, end, freq="MS"):
        k = (m.year, m.month)
        if k in NFP_MOVED:
            if NFP_MOVED[k]:
                out.append(pd.Timestamp(NFP_MOVED[k]).date())
            continue
        d = m.date() + timedelta(days=(4 - m.date().weekday()) % 7)
        if m.month == 1 and d.day <= 2:
            d += timedelta(days=7)
        out.append(d)
    return out


def spike_ratio(bars: pd.DataFrame, t: pd.Timestamp, lookback_days: int = 20) -> float:
    """|log return| of the bar starting at ``t`` divided by the median |return| of
    the same clock-time bar on the previous ``lookback_days`` days."""
    if t not in bars.index:
        return np.nan
    r = np.log(bars["close"] / bars["open"]).abs()
    same = [t - pd.Timedelta(days=k) for k in range(1, lookback_days + 1)]
    base = r.reindex(same).dropna()
    if len(base) < 5 or base.median() == 0:
        return np.nan
    return float(r.loc[t] / base.median())


def confirm(bars: pd.DataFrame, times: list[pd.Timestamp], threshold: float = 2.5) -> pd.DataFrame:
    rows = [{"time": t, "spike": spike_ratio(bars, t)} for t in times]
    df = pd.DataFrame(rows)
    df["confirmed"] = df["spike"] >= threshold
    return df


def macro_events(btc: pd.DataFrame) -> pd.DataFrame:
    """All macro events with their UTC release bar and the BTC spike measured there.

    2026 CPI dates are left out on purpose: they were not typed in, and picking
    them from the data would mistake PPI/retail-sales days for CPI.
    """
    rows = []
    for d in FOMC:
        rows.append({"event": "FOMC", "time": et_to_utc(d, 14, 0)})
    for d in CPI:
        rows.append({"event": "CPI", "time": et_to_utc(d, 8, 30)})
    for d in nfp_dates("2023-02-01", str(btc.index[-1].date())):
        rows.append({"event": "NFP", "time": et_to_utc(d, 8, 30)})
    df = pd.DataFrame(rows)
    df = df[(df["time"] >= btc.index[0] + pd.Timedelta(days=21)) & (df["time"] <= btc.index[-1])]
    df["spike"] = [spike_ratio(btc, t) for t in df["time"]]
    return df.sort_values("time").reset_index(drop=True)


def random_spike_baseline(btc: pd.DataFrame, hh: int, mm: int, n: int = 300, seed: int = 0) -> float:
    """Median spike ratio on random weekdays at the same ET clock time: what a
    *wrong* date would look like (about 1)."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range(btc.index[0] + pd.Timedelta(days=30), btc.index[-1] - pd.Timedelta(days=1))
    pick = rng.choice(len(days), size=min(n, len(days)), replace=False)
    vals = [spike_ratio(btc, et_to_utc(days[i].date(), hh, mm)) for i in pick]
    return float(np.nanmedian(vals))
