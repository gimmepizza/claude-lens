"""Event-study statistics and event-triggered trade returns.

Conventions
-----------
* The event is known at the *close* of bar ``time``; the trade enters at the
  *open* of the next bar and exits at the close of bar ``time + h``.
* ``follow`` returns are signed by the event's direction (sign 0 = long).
* Statistics are clustered by timestamp: when several coins fire at the same
  moment, they count as one observation (their average), because their
  returns are strongly correlated.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

HORIZONS = {"30m": 2, "1h": 4, "2h": 8, "3h": 12}
SPLIT = pd.Timestamp("2025-07-01", tz="UTC")     # in-sample before, out-of-sample after


def forward_returns(df: pd.DataFrame, events: pd.DataFrame, horizons=HORIZONS) -> pd.DataFrame:
    """Add ``r_<h>`` (log return, entry next open -> exit close) and ``abs_ratio_<h>``
    (|r| divided by the median |r| of the same clock-time window on the previous
    20 days) to each event row. Rows without enough future data are dropped."""
    pos = df.index.get_indexer(events["time"])
    o = df["open"].to_numpy()
    c = df["close"].to_numpy()
    lc = np.log(c)
    lo = np.log(o)
    n = len(df)
    ev = events.copy()
    ev["pos"] = pos
    ev = ev[(ev["pos"] >= 0) & (ev["pos"] + max(horizons.values()) < n)].copy()
    p = ev["pos"].to_numpy()
    for name, h in horizons.items():
        r = lc[p + h] - lo[p + 1]
        ev[f"r_{name}"] = r
        # same window on prior 20 days -> volatility ratio
        base = []
        for k in range(1, 21):
            q = p - k * 96
            ok = q >= 0
            v = np.full(len(p), np.nan)
            v[ok] = np.abs(lc[q[ok] + h] - lo[q[ok] + 1])
            base.append(v)
        med = np.nanmedian(np.vstack(base), axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            ev[f"abs_ratio_{name}"] = np.abs(r) / med
    sgn = ev["sign"].replace(0, 1).to_numpy()
    for name in horizons:
        ev[f"s_{name}"] = ev[f"r_{name}"] * sgn
    return ev.drop(columns="pos")


def tstat(x: np.ndarray) -> float:
    x = x[~np.isnan(x)]
    if len(x) < 3 or x.std(ddof=1) == 0:
        return np.nan
    return float(x.mean() / (x.std(ddof=1) / np.sqrt(len(x))))


def clustered(ev: pd.DataFrame, col: str) -> np.ndarray:
    return ev.groupby("time")[col].mean().to_numpy()


def summarize(ev: pd.DataFrame, horizons=HORIZONS) -> pd.DataFrame:
    """One row per (event, variant, period): count, mean signed return (bps),
    t-stat, hit rate and volatility ratio for each horizon."""
    rows = []
    for (name, var), g in ev.groupby(["event", "variant"]):
        for period, gg in (("in-sample", g[g["time"] < SPLIT]), ("out-of-sample", g[g["time"] >= SPLIT]),
                           ("all", g)):
            row = {"event": name, "variant": var, "period": period, "n": len(gg),
                   "clusters": gg["time"].nunique()}
            for h in horizons:
                x = clustered(gg, f"s_{h}") if len(gg) else np.array([])
                row[f"bps_{h}"] = float(np.nanmean(x) * 1e4) if len(x) else np.nan
                row[f"t_{h}"] = tstat(x) if len(x) else np.nan
                row[f"hit_{h}"] = float(np.nanmean(x > 0)) if len(x) else np.nan
                row[f"vol_{h}"] = float(np.nanmedian(gg[f"abs_ratio_{h}"])) if len(gg) else np.nan
            rows.append(row)
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- placebo tests

def bar_panel(data: dict[str, pd.DataFrame], horizons=HORIZONS) -> dict[str, pd.DataFrame]:
    """Per-pair arrays aligned on each bar t (decision at t's close):
    forward log returns ``r_<h>`` and three candidate event signs."""
    out = {}
    for p, df in data.items():
        lc, lo = np.log(df["close"]), np.log(df["open"])
        f = pd.DataFrame(index=df.index)
        for name, h in horizons.items():
            f[f"r_{name}"] = lc.shift(-h) - lo.shift(-1)
        f["sign_bar"] = np.sign(lc - lo).replace(0, 1)
        f["sign_1h"] = np.sign(lc.diff(4)).replace(0, 1)
        f["sign_4h"] = np.sign(lc.diff(16)).replace(0, 1)
        out[p] = f
    return out


def cross_mean(panel: dict[str, pd.DataFrame], col: str, sign_col: str | None) -> pd.Series:
    """Cross-pair average of (signed) forward return at every bar."""
    cols = []
    for f in panel.values():
        x = f[col] * (f[sign_col] if sign_col else 1.0)
        cols.append(x)
    return pd.concat(cols, axis=1).mean(axis=1, skipna=True)


def placebo(series: pd.Series, event_times: pd.DatetimeIndex, pool: pd.DatetimeIndex,
            n_perm: int = 2000, seed: int = 0) -> dict:
    """Compare the mean of ``series`` at ``event_times`` with random draws of the
    same size from ``pool`` (same clock time on non-event days). Returns the
    event mean, placebo mean and sd, and a two-sided p-value."""
    rng = np.random.default_rng(seed)
    ev = series.reindex(event_times).dropna()
    pool_vals = series.reindex(pool.difference(event_times)).dropna().to_numpy()
    n = len(ev)
    if n < 3 or len(pool_vals) < n:
        return {"n": n, "mean": np.nan, "placebo_mean": np.nan, "placebo_sd": np.nan, "p": np.nan}
    draws = np.array([rng.choice(pool_vals, n, replace=False).mean() for _ in range(n_perm)])
    m = ev.mean()
    p = (np.sum(np.abs(draws - draws.mean()) >= abs(m - draws.mean())) + 1) / (n_perm + 1)
    return {"n": n, "mean": float(m), "placebo_mean": float(draws.mean()),
            "placebo_sd": float(draws.std()), "p": float(p)}


def same_clock_pool(index: pd.DatetimeIndex, times: pd.DatetimeIndex, tz: str = "America/New_York",
                    same_weekday: bool = True) -> pd.DatetimeIndex:
    """All bars in ``index`` at the same local clock time (and weekday) as any of ``times``."""
    loc = index.tz_convert(tz)
    tl = times.tz_convert(tz)
    keys = set(zip(tl.hour, tl.minute, tl.weekday if same_weekday else [0] * len(tl)))
    wd = loc.weekday if same_weekday else np.zeros(len(loc), dtype=int)
    mask = [(h, m, w) in keys for h, m, w in zip(loc.hour, loc.minute, wd)]
    return index[np.array(mask)]


# ---------------------------------------------------------------- multiple testing

def benjamini_hochberg(p: np.ndarray, q: float = 0.10) -> np.ndarray:
    """Boolean mask of discoveries at false-discovery rate ``q``."""
    p = np.asarray(p, dtype=float)
    ok = ~np.isnan(p)
    out = np.zeros(len(p), dtype=bool)
    ps = p[ok]
    if not len(ps):
        return out
    order = np.argsort(ps)
    thresh = q * (np.arange(1, len(ps) + 1)) / len(ps)
    passed = ps[order] <= thresh
    k = np.max(np.where(passed)[0]) + 1 if passed.any() else 0
    sel = np.zeros(len(ps), dtype=bool)
    sel[order[:k]] = True
    out[np.where(ok)[0]] = sel
    return out


def signflip_p(x: np.ndarray, n_perm: int = 4000, seed: int = 0) -> float:
    """Two-sided p-value for 'mean = 0' by randomly flipping signs: needs no
    normality assumption, which matters with fat-tailed crypto returns and
    small event counts."""
    x = np.asarray(x, dtype=float)
    x = x[~np.isnan(x)]
    if len(x) < 5:
        return np.nan
    if len(x) > 500:
        # central limit theorem holds comfortably: normal approximation of the t-stat
        from math import erfc, sqrt
        t = x.mean() / (x.std(ddof=1) / np.sqrt(len(x)))
        return float(erfc(abs(t) / sqrt(2)))
    rng = np.random.default_rng(seed)
    m = abs(x.mean())
    flips = rng.choice([-1.0, 1.0], size=(n_perm, len(x)))
    null = np.abs((flips * x).mean(axis=1))
    return float((np.sum(null >= m) + 1) / (n_perm + 1))
