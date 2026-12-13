"""Detect events in 15-minute perpetual candles.

Every detector returns a DataFrame with one row per event:

``time``   start of the bar in which the event is *known* (decisions are made
           at that bar's close, so trades enter at the next bar's open)
``event``  family name, ``variant`` the parameter setting
``sign``   +1 / -1 direction of the event (0 if it has none)
``mag``    size of the event in the detector's own units

Detectors only look at bars up to and including ``time``: no look-ahead.
"""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd

from .calendar import et_to_utc

BAR = pd.Timedelta(minutes=15)
DAY_BARS = 96


def _cooldown(times: pd.DatetimeIndex, bars: int) -> pd.DatetimeIndex:
    """Drop events that start within ``bars`` bars of the previous kept event."""
    keep, last = [], None
    for t in times:
        if last is None or t - last >= bars * BAR:
            keep.append(t)
            last = t
    return pd.DatetimeIndex(keep)


def _frame(times, event, variant, sign, mag) -> pd.DataFrame:
    t = pd.DatetimeIndex(times)
    t = t.tz_localize("UTC") if t.tz is None else t.tz_convert("UTC")
    return pd.DataFrame({"time": t, "event": event, "variant": variant,
                         "sign": np.asarray(sign, dtype=float), "mag": np.asarray(mag, dtype=float)})


def shocks(df: pd.DataFrame, bars: int = 1, ks=(4, 6, 8), window_days: int = 7,
           cooldown: int = 8) -> pd.DataFrame:
    """Price shocks: a ``bars``-bar log return larger than k times its trailing
    standard deviation (measured on the previous ``window_days``, excluding now).
    Big fast moves are where liquidation cascades and news land."""
    r = np.log(df["close"]).diff(bars)
    sd = np.log(df["close"]).diff().rolling(window_days * DAY_BARS, min_periods=DAY_BARS * 2).std().shift(1)
    z = r / (sd * np.sqrt(bars))
    out = []
    for k in ks:
        hit = z.index[z.abs() >= k]
        hit = _cooldown(hit, cooldown)
        name = "shock_15m" if bars == 1 else f"shock_{bars * 15 // 60}h"
        out.append(_frame(hit, name, f"z>={k}", np.sign(z.loc[hit]), z.loc[hit]))
    return pd.concat(out, ignore_index=True)


def volume_spikes(df: pd.DataFrame, ms=(5, 10), window_days: int = 7, max_z: float = 3.0,
                  cooldown: int = 8) -> pd.DataFrame:
    """Volume bursts without a matching price shock (|z| < max_z): heavy two-way
    flow, e.g. absorbed liquidations or a large player, before price commits."""
    ratio = df["volume"] / df["volume"].rolling(window_days * DAY_BARS, min_periods=DAY_BARS * 2).median().shift(1)
    r = np.log(df["close"]).diff()
    sd = r.rolling(window_days * DAY_BARS, min_periods=DAY_BARS * 2).std().shift(1)
    z = r / sd
    out = []
    for m in ms:
        hit = ratio.index[(ratio >= m) & (z.abs() < max_z)]
        hit = _cooldown(hit, cooldown)
        out.append(_frame(hit, "volume_spike", f"vol>={m}x", np.sign(z.loc[hit]).replace(0, 1), ratio.loc[hit]))
    return pd.concat(out, ignore_index=True)


def clock_events(df: pd.DataFrame) -> pd.DataFrame:
    """Recurring clock times. The event bar is the bar that *ends* at the clock
    time, so the trade enters exactly at it. Direction is the move over the
    previous hour (+1 if up), letting rules test both follow and fade."""
    idx = df.index
    prev_1h = np.log(df["close"]).diff(4)
    frames = []

    def add(times, name, variant):
        times = pd.DatetimeIndex(times) - BAR
        times = times[times.isin(idx)]
        frames.append(_frame(times, name, variant, np.sign(prev_1h.reindex(times)).fillna(0), prev_1h.reindex(times)))

    days = pd.date_range(idx[0].normalize(), idx[-1].normalize(), freq="D", tz="UTC")
    wk = [d for d in days if d.weekday() < 5]
    # US cash-equity open, 09:30 New York (13:30 or 14:30 UTC)
    add([et_to_utc(d.date(), 9, 30) for d in wk], "us_open", "09:30 ET")
    # perpetual funding settlements, 00/08/16 UTC
    for h in (0, 8, 16):
        add([d + pd.Timedelta(hours=h) for d in days], "funding", f"{h:02d} UTC")
    # monthly crypto options expiry (Deribit-style): last Friday 08:00 UTC
    lf = []
    for m in pd.date_range(idx[0], idx[-1], freq="MS", tz="UTC"):
        end = (m + pd.offsets.MonthEnd(0)).normalize()
        end -= pd.Timedelta(days=(end.weekday() - 4) % 7)
        lf.append(end + pd.Timedelta(hours=8))
    add(lf, "opex", "monthly")
    add([t for t in lf if t.month in (3, 6, 9, 12)], "opex", "quarterly")
    lf_set = {t.normalize() for t in lf}
    fr = [d + pd.Timedelta(hours=8) for d in days if d.weekday() == 4 and d not in lf_set]
    add(fr, "opex", "weekly only")
    # Asia open (00:00 UTC) and London open (08:00 UTC) are covered by funding times
    return pd.concat(frames, ignore_index=True)


def cme_gaps(df: pd.DataFrame, min_gaps=(0.005, 0.01)) -> pd.DataFrame:
    """Weekend 'CME gap': price at CME's Sunday reopen (18:00 ET) versus Friday's
    close (17:00 ET). Sign is the gap's direction; a 'fill' is a fade."""
    out = []
    fridays = pd.date_range(df.index[0], df.index[-1], freq="W-FRI", tz="UTC")
    rows = []
    for f in fridays:
        tf = et_to_utc(f.date(), 17, 0) - BAR          # last bar before the close
        ts = et_to_utc((f + timedelta(days=2)).date(), 18, 0) - BAR
        if tf in df.index and ts in df.index:
            gap = np.log(df.at[ts, "close"] / df.at[tf, "close"])
            rows.append((ts, gap))
    if not rows:
        return _frame([], "cme_gap", "", [], [])
    g = pd.DataFrame(rows, columns=["time", "gap"])
    for mg in min_gaps:
        s = g[g["gap"].abs() >= mg]
        out.append(_frame(s["time"], "cme_gap", f"|gap|>={mg:.1%}", np.sign(s["gap"]), s["gap"]))
    return pd.concat(out, ignore_index=True)


def macro(df: pd.DataFrame, macro_ev: pd.DataFrame) -> pd.DataFrame:
    """Macro releases. Two event bars per release:
    ``*_reaction``: the release bar itself (sign = its move), trade after it closes;
    ``*_pre``: the bar ending at the release, sign = the prior 4 h drift, used to
    test 'pre-announcement drift' and 'flat into the number'."""
    frames = []
    r_bar = np.log(df["close"] / df["open"])
    pre = np.log(df["close"]).diff(16)
    for name, grp in macro_ev.groupby("event"):
        t = pd.DatetimeIndex(grp["time"])
        t = t[t.isin(df.index)]
        frames.append(_frame(t, f"{name}_reaction", "release bar", np.sign(r_bar.loc[t]), r_bar.loc[t]))
        tp = t - BAR
        tp = tp[tp.isin(df.index)]
        frames.append(_frame(tp, f"{name}_pre", "into release", np.sign(pre.loc[tp]), pre.loc[tp]))
    if frames:
        pre_all = pd.concat([f for f in frames if f["event"].iloc[0].endswith("_pre")] or [_frame([], "", "", [], [])])
        pre_all = pre_all.assign(event="macro_pre", variant="CPI+NFP+FOMC")
        frames.append(pre_all)
        return pd.concat(frames, ignore_index=True)
    return _frame([], "macro", "", [], [])


def btc_lead(btc_events: pd.DataFrame, alt: pd.DataFrame) -> pd.DataFrame:
    """BTC shock -> does the altcoin follow over the next bars? Events copied
    onto the alt's clock with BTC's sign."""
    e = btc_events[btc_events["time"].isin(alt.index)].copy()
    e["event"] = "btc_shock_on_alt"
    return e


def all_events(df: pd.DataFrame, macro_ev: pd.DataFrame, btc_shock: pd.DataFrame | None = None) -> pd.DataFrame:
    parts = [shocks(df, 1), shocks(df, 4, ks=(3, 4, 6)), volume_spikes(df), clock_events(df),
             cme_gaps(df), macro(df, macro_ev)]
    if btc_shock is not None:
        parts.append(btc_lead(btc_shock, df))
    ev = pd.concat(parts, ignore_index=True)
    return ev.sort_values("time").reset_index(drop=True)
