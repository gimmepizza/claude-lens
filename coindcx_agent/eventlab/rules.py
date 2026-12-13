"""Event-triggered trading rules: selection in-sample, evaluation out-of-sample.

A rule is (event, variant, direction, horizon). ``follow`` trades in the event's
direction, ``fade`` against it. Each trade enters at the next bar's open and
exits at the close ``horizon`` later; the cost is charged per round trip.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .study import HORIZONS, SPLIT, tstat

COSTS_BPS = {"maker entry + taker exit": 7.0, "taker both ways": 12.0, "taker + slippage": 20.0}
BASE_COST_BPS = 12.0


@dataclass(frozen=True)
class Rule:
    event: str
    variant: str
    direction: int        # +1 follow, -1 fade
    horizon: str          # key of HORIZONS

    @property
    def label(self) -> str:
        d = "follow" if self.direction > 0 else "fade"
        return f"{self.event} [{self.variant}] {d}, hold {self.horizon}"


def trades(ev: pd.DataFrame, rule: Rule, cost_bps: float = BASE_COST_BPS) -> pd.DataFrame:
    g = ev[(ev["event"] == rule.event) & (ev["variant"] == rule.variant)]
    out = g[["time", "pair"]].copy()
    out["gross"] = rule.direction * g[f"s_{rule.horizon}"]
    out["net"] = out["gross"] - cost_bps / 1e4
    return out


def score(tr: pd.DataFrame) -> dict:
    c = tr.groupby("time")["net"].mean().to_numpy()
    return {"events": len(c), "trades": len(tr), "net_bps": float(np.mean(c) * 1e4) if len(c) else np.nan,
            "t": tstat(c), "hit": float(np.mean(c > 0)) if len(c) else np.nan}


def grid(ev: pd.DataFrame) -> list[Rule]:
    pairs = ev[["event", "variant"]].drop_duplicates().itertuples(index=False)
    return [Rule(e, v, d, h) for e, v in pairs for d in (1, -1) for h in HORIZONS]


def select(ev: pd.DataFrame, min_t: float = 2.0, cost_bps: float = BASE_COST_BPS,
           min_events: int = 15) -> pd.DataFrame:
    """Score every rule on the in-sample period after costs; mark the ones that
    clear ``min_t``, and attach their out-of-sample result."""
    ins, oos = ev[ev["time"] < SPLIT], ev[ev["time"] >= SPLIT]
    rows = []
    for r in grid(ev):
        a = score(trades(ins, r, cost_bps))
        b = score(trades(oos, r, cost_bps))
        rows.append({"rule": r.label, "event": r.event, "variant": r.variant, "direction": r.direction,
                     "horizon": r.horizon, **{f"is_{k}": v for k, v in a.items()},
                     **{f"oos_{k}": v for k, v in b.items()}})
    df = pd.DataFrame(rows)
    df["selected"] = (df["is_t"] >= min_t) & (df["is_events"] >= min_events)
    # keep only the best horizon/direction per event family among selected rules
    best = (df[df["selected"]].sort_values("is_t", ascending=False)
            .drop_duplicates(["event", "variant"]).index)
    df["selected"] = df.index.isin(best)
    return df.sort_values("is_t", ascending=False).reset_index(drop=True)


def simulate(tr: pd.DataFrame, leverage: float = 1.0, max_gross: float = 3.0,
             start_equity: float = 1.0) -> pd.DataFrame:
    """Compounding equity curve. At each event time the coins that fire share
    ``leverage`` x equity of notional equally; total notional is capped at
    ``max_gross`` x equity. Positions are short-lived and closed before the next
    event of the same family, so we book each event's P&L at its own time."""
    if tr.empty:
        return pd.DataFrame(columns=["equity"])
    g = tr.groupby("time")["net"].mean().sort_index()
    lev = min(leverage, max_gross)
    eq = start_equity * np.cumprod(1 + lev * g.to_numpy())
    return pd.DataFrame({"equity": eq}, index=g.index)


def max_drawdown(eq: pd.Series) -> float:
    """Worst peak-to-trough fall, counting the starting equity of 1 as a peak."""
    if eq.empty:
        return np.nan
    x = np.r_[1.0, eq.to_numpy()]
    return float((x / np.maximum.accumulate(x) - 1).min())
