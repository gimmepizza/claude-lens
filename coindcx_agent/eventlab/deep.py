"""Deeper checks on the strongest event findings.

    python -m coindcx_agent.eventlab.deep --out reports/eventlab

* ``event_paths``: the average price path from 4 h before to 3 h after an event
  (cross-coin, signed by the event's direction), to see *where* the move happens.
* ``shift_test``: move a scheduled event's clock time by -4 h ... +4 h. An effect
  that belongs to the event peaks at shift 0; one that is a time-of-day habit
  doesn't.
* ``combined``: the frozen rules traded together, at 1x and 3x, with costs.
"""

from __future__ import annotations

import argparse
import json
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

from . import rules as R
from . import study as S
from .futures_data import load
from .risk import event_risk
from .run import PAIRS

PRE, POST = 16, 12        # bars: 4 h before, 3 h after

PATH_EVENTS = [            # (event, variant, label, sign handling)
    ("opex", "monthly", "Monthly options expiry (08:00 UTC)", "sign"),
    ("FOMC_pre", "into release", "FOMC statement", "sign"),
    ("CPI_pre", "into release", "US CPI release", "sign"),
    ("NFP_pre", "into release", "US jobs report", "sign"),
    ("shock_1h", "z>=6 down", "1-hour crash (6+ sigma)", "raw"),
    ("shock_1h", "z>=6 up", "1-hour pump (6+ sigma)", "raw"),
]


def event_paths(data: dict[str, pd.DataFrame], ev: pd.DataFrame) -> pd.DataFrame:
    """Rows: label, bar offset k (0 = event bar's close), mean cumulative log
    return since the event bar's close, in bps. For ``sign`` events the path is
    multiplied by the event's sign, so a reversal shows as a fall after 0."""
    rows = []
    lcs = {p: np.log(df["close"]) for p, df in data.items()}
    for e, v, label, mode in PATH_EVENTS:
        g = ev[(ev["event"] == e) & (ev["variant"] == v)]
        mats = {}
        for _, r in g.iterrows():
            lc = lcs[r["pair"]]
            i = lc.index.get_indexer([r["time"]])[0]
            if i < PRE or i + POST >= len(lc):
                continue
            seg = lc.to_numpy()[i - PRE:i + POST + 1] - lc.to_numpy()[i]
            sgn = (r["sign"] or 1) if mode == "sign" else 1
            mats.setdefault(r["time"], []).append(seg * sgn)
        if not mats:
            continue
        per_time = np.array([np.mean(m, axis=0) for m in mats.values()])
        mean = per_time.mean(axis=0) * 1e4
        se = per_time.std(axis=0, ddof=1) / np.sqrt(len(per_time)) * 1e4
        for k, (m, s) in enumerate(zip(mean, se)):
            rows.append({"label": label, "offset_min": (k - PRE) * 15, "bps": round(float(m), 2),
                         "lo": round(float(m - 1.96 * s), 2), "hi": round(float(m + 1.96 * s), 2),
                         "events": len(per_time)})
    return pd.DataFrame(rows)


def shift_test(panel: dict[str, pd.DataFrame], times: pd.DatetimeIndex, sign_col: str, horizon: str,
               shifts_h=range(-4, 5)) -> pd.DataFrame:
    """Mean of the fade return (−sign × forward return) at the event times moved
    by each shift, with its placebo p-value."""
    series = S.cross_mean(panel, f"r_{horizon}", sign_col)
    idx = series.index
    out = []
    for h in shifts_h:
        t = (times + pd.Timedelta(hours=h))
        t = t[t.isin(idx)]
        x = -series.reindex(t).dropna().to_numpy()
        out.append({"shift_h": h, "events": len(x), "fade_bps": round(float(np.mean(x) * 1e4), 2),
                    "t": round(float(S.tstat(x)), 2), "p": S.signflip_p(x)})
    return pd.DataFrame(out)


def combined(ev: pd.DataFrame, rules: list[R.Rule], cost_bps: float, leverage: float) -> pd.DataFrame:
    tr = pd.concat([R.trades(ev, r, cost_bps).assign(rule=r.label) for r in rules], ignore_index=True)
    # each event time: average across coins within a rule, then sum across rules firing at once
    per = tr.groupby(["time", "rule"])["net"].mean().groupby("time").sum().sort_index()
    eq = np.cumprod(1 + leverage * per.to_numpy())
    return pd.DataFrame({"equity": eq}, index=per.index)


def main(out: str, data_dir: str, end: str) -> None:
    warnings.filterwarnings("ignore")
    outp = Path(out)
    data = {p: load(p, "2023-01-01", end, data_dir=data_dir) for p in PAIRS}
    ev = pd.read_pickle(outp / "events.pkl")
    res: dict = {}

    event_paths(data, ev).to_csv(outp / "paths.csv", index=False)

    panel = S.bar_panel(data)
    shifts = []
    for e, v, sc, h in [("opex", "monthly", "sign_1h", "3h"), ("opex", "monthly", "sign_1h", "1h"),
                        ("FOMC_pre", "into release", "sign_4h", "3h"),
                        ("CPI_pre", "into release", "sign_4h", "3h")]:
        times = pd.DatetimeIndex(ev[(ev["event"] == e) & (ev["variant"] == v)]["time"].unique())
        shifts.append(shift_test(panel, times, sc, h).assign(event=e, horizon=h))
    pd.concat(shifts).to_csv(outp / "shift.csv", index=False)

    # the rules a trader could actually run, frozen from in-sample evidence
    frozen = [R.Rule("opex", "monthly", -1, "3h"),            # selected in-sample
              R.Rule("shock_1h", "z>=6 down", -1, "1h"),      # selected in-sample
              R.Rule("FOMC_pre", "into release", -1, "3h")]   # placebo-strongest, not selected
    eqs = {}
    for lev in (1.0, 3.0):
        for cname, c in R.COSTS_BPS.items():
            for period, sub in (("full", ev), ("out-of-sample", ev[ev["time"] >= S.SPLIT])):
                eq = combined(sub, frozen, c, lev)
                key = f"{period} | {lev:.0f}x | {cname}"
                res[key] = {"return": round(float(eq["equity"].iloc[-1] - 1), 4),
                            "max_drawdown": round(R.max_drawdown(eq["equity"]), 4), "events": len(eq)}
                if cname == "taker both ways":
                    eqs[f"{period} {lev:.0f}x"] = eq["equity"]
    curves = pd.DataFrame(eqs)
    curves.index.name = "time"
    curves.to_csv(outp / "combined_equity.csv")
    per_rule = []
    for r in frozen:
        for period, sub in (("in-sample", ev[ev["time"] < S.SPLIT]), ("out-of-sample", ev[ev["time"] >= S.SPLIT])):
            sc = R.score(R.trades(sub, r))
            per_rule.append({"rule": r.label, "period": period, **sc})
        yr = R.trades(ev, r)
        for y, g in yr.groupby(yr["time"].dt.year):
            per_rule.append({"rule": r.label, "period": str(y), **R.score(g)})
    pd.DataFrame(per_rule).to_csv(outp / "frozen_rules.csv", index=False)

    # US open has no non-event weekday at that time: compare with weekends instead
    idx = data["B-BTC_USDT"].index
    t_us = pd.DatetimeIndex(ev[ev["event"] == "us_open"]["time"].unique()) + pd.Timedelta(minutes=15)
    loc = idx.tz_convert("America/New_York")
    wk = idx[(loc.hour == 9) & (loc.minute == 30) & (loc.weekday >= 5)]
    event_risk(data, {"us_open": t_us}, {"us_open": wk}).to_csv(outp / "risk_us_open.csv", index=False)

    (outp / "combined.json").write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="reports/eventlab")
    ap.add_argument("--data-dir", default="data/futures")
    ap.add_argument("--end", default=None)
    a = ap.parse_args()
    main(a.out, a.data_dir, a.end or str(pd.Timestamp.now(tz="UTC").date()))
