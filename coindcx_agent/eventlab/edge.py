"""Phase 2: a wider search for tradable edge, scored the way it would be traded:
20x leverage, position closed when the loss reaches 50% of margin (a 2.5%
adverse price move), fees charged on notional.

    python -m coindcx_agent.eventlab.edge --out reports/eventlab/edge

Discipline against data mining
------------------------------
* discovery  : 2023-01 .. 2024-12   (rules are chosen here only)
* validation : 2025-01 .. 2025-06   (a chosen rule must stay positive here)
* test       : 2025-07 .. end       (never used for any choice; reported as is)

Every trade enters at the open of the bar after the signal bar and is closed at
the first of: stop (gap-aware: if a bar opens beyond the stop, it fills at that
open), take-profit, or the time limit. When stop and target are both inside one
bar the stop is assumed to come first.
"""

from __future__ import annotations

import argparse
import json
import warnings
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from . import detectors as D
from .calendar import macro_events
from .futures_data import load
from .run import PAIRS
from .study import tstat

LEV = 20.0
LIQ = 0.5 / LEV                     # 2.5% adverse move = -50% of margin
COST = 12e-4                        # round trip on notional (taker both ways)
MIN_T, MIN_EVENTS = 2.0, 15
DISC_END = pd.Timestamp("2025-01-01", tz="UTC")
VAL_END = pd.Timestamp("2025-07-01", tz="UTC")
HOLDS = {"1h": 4, "2h": 8, "3h": 12, "6h": 24}
EXITS = {  # name: (stop as adverse move, take-profit as favourable move or None)
    "liq only": (LIQ, None),
    "liq, tp 1.5%": (LIQ, 0.015),
    "liq, tp 2.5%": (LIQ, 0.025),
    "stop 1.25%": (0.0125, None),
    "stop 1.25%, tp 2.5%": (0.0125, 0.025),
}


# ---------------------------------------------------------------- trade engine
def trade_outcomes(o, h, l, c, direction: int, hold: int, stop: float, tp: float | None,
                   lev: float = LEV, cost: float = COST):
    """Margin return and exit kind for a trade entered at o[t+1] after every bar t.

    Returns (ret, kind) arrays of length n; NaN where the window runs off the end.
    kind: 0 time exit, 1 stop, 2 take-profit."""
    n = len(o)
    ret = np.full(n, np.nan)
    kind = np.full(n, -1, dtype=np.int8)
    m = n - 1 - hold
    if m <= 0:
        return ret, kind
    e = o[1:m + 1]                                    # entry for t = 0..m-1
    done = np.zeros(m, dtype=bool)
    px = np.empty(m)
    kd = np.zeros(m, dtype=np.int8)
    for k in range(1, hold + 1):
        sl = slice(k, m + k)
        bo, bh, bl = o[sl] / e - 1, h[sl] / e - 1, l[sl] / e - 1
        if direction > 0:
            adv_open, adv, fav_open, fav = -bo, -bl, bo, bh
        else:
            adv_open, adv, fav_open, fav = bo, bh, -bo, -bl
        # stop: gap through at the open, else touched inside the bar
        gap = ~done & (adv_open >= stop)
        px[gap], kd[gap] = -adv_open[gap], 1
        done |= gap
        hit = ~done & (adv >= stop)
        px[hit], kd[hit] = -stop, 1
        done |= hit
        if tp is not None:
            g2 = ~done & (fav_open >= tp)
            px[g2], kd[g2] = fav_open[g2], 2
            done |= g2
            t2 = ~done & (fav >= tp)
            px[t2], kd[t2] = tp, 2
            done |= t2
    last = c[hold:m + hold] / e - 1
    rest = ~done
    px[rest] = direction * last[rest]
    r = np.maximum(lev * px, -1.0) - lev * cost         # cannot lose more than the margin
    ret[:m], kind[:m] = r, kd
    return ret, kind


# ---------------------------------------------------------------- signals
def _cool(idx: np.ndarray, gap: int) -> np.ndarray:
    keep, last = [], -10**9
    for i in idx:
        if i - last >= gap:
            keep.append(i)
            last = i
    return np.asarray(keep, dtype=int)


def signals_for(df: pd.DataFrame, btc: pd.DataFrame | None, mev: pd.DataFrame) -> list[tuple[str, np.ndarray, np.ndarray]]:
    """(name, bar positions, sign) for every candidate signal on one coin.
    Sign +1 means 'price went up' (or 'long' for clock signals)."""
    out = []
    lc = np.log(df["close"].to_numpy())
    r1 = np.diff(lc, prepend=lc[0])
    vol = pd.Series(r1).rolling(96 * 7, min_periods=96 * 3).std().shift(1).to_numpy()
    idx = df.index
    # shocks over 15m / 1h / 4h windows
    for w, wn in ((1, "15m"), (4, "1h"), (16, "4h")):
        rw = lc - np.r_[np.full(w, np.nan), lc[:-w]]
        z = rw / (vol * np.sqrt(w))
        for k in (3, 4, 5, 6, 8):
            for s, sn in ((1, "up"), (-1, "down")):
                p = _cool(np.flatnonzero(s * z >= k), w)
                if w == 1 and k == 3:  # too many tiny 15m events otherwise
                    continue
                out.append((f"shock {wn} z>={k} {sn}", p, np.full(len(p), s)))
    # breakouts of the prior N-bar range
    hi, lo, cl = df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy()
    for n, nn in ((96, "1d"), (288, "3d"), (672, "7d")):
        ph = pd.Series(hi).rolling(n).max().shift(1).to_numpy()
        pl = pd.Series(lo).rolling(n).min().shift(1).to_numpy()
        prev_c = np.r_[np.nan, cl[:-1]]
        up = np.flatnonzero((cl > ph) & ~(prev_c > np.r_[np.nan, ph[:-1]]))
        dn = np.flatnonzero((cl < pl) & ~(prev_c < np.r_[np.nan, pl[:-1]]))
        up, dn = _cool(up, 96), _cool(dn, 96)
        out.append((f"breakout {nn} high", up, np.ones(len(up))))
        out.append((f"breakout {nn} low", dn, -np.ones(len(dn))))
    # clock: the bar that ends at hh:00 UTC, split weekday / weekend
    end = idx + pd.Timedelta(minutes=15)
    wk = end.dayofweek.to_numpy() >= 5
    for hh in range(24):
        at = (end.hour.to_numpy() == hh) & (end.minute.to_numpy() == 0)
        for lab, mask in (("weekday", at & ~wk), ("weekend", at & wk)):
            p = np.flatnonzero(mask)
            out.append((f"clock {hh:02d}:00 UTC {lab}", p, np.ones(len(p))))
    # weekly open (Mon 00:00 UTC) signed by the weekend move
    mon = np.flatnonzero((end.dayofweek.to_numpy() == 0) & (end.hour.to_numpy() == 0) & (end.minute.to_numpy() == 0))
    wsign = np.sign(lc[mon] - lc[np.maximum(mon - 192, 0)])
    out.append(("week open, signed by weekend move", mon, wsign))
    # alt follows a BTC 15m shock
    if btc is not None:
        bl = np.log(btc["close"].reindex(idx).ffill().to_numpy())
        br = np.diff(bl, prepend=bl[0])
        bv = pd.Series(br).rolling(96 * 7, min_periods=96 * 3).std().shift(1).to_numpy()
        z = br / bv
        for k in (3, 4, 5):
            for s, sn in ((1, "up"), (-1, "down")):
                p = _cool(np.flatnonzero(s * z >= k), 4)
                out.append((f"BTC 15m z>={k} {sn} -> alt", p, np.full(len(p), s)))
    # the earlier event families
    ev = D.all_events(df, mev, None)
    keep = ev["event"].isin(["opex", "us_open", "FOMC_pre", "CPI_pre", "NFP_pre", "FOMC_reaction",
                              "CPI_reaction", "NFP_reaction", "cme_gap", "funding"])
    for (e, v), g in ev[keep].groupby(["event", "variant"]):
        p = idx.get_indexer(g["time"])
        ok = p >= 0
        out.append((f"{e} [{v}]", p[ok], np.where(g["sign"].to_numpy()[ok] == 0, 1, g["sign"].to_numpy()[ok])))
    return out


# ---------------------------------------------------------------- evaluation
@dataclass
class Data:
    frames: dict
    sigs: dict          # pair -> list of (name, pos, sign)

    @lru_cache(maxsize=None)
    def outcome(self, pair: str, direction: int, hold: int, exit_name: str):
        df = self.frames[pair]
        stop, tp = EXITS[exit_name]
        return trade_outcomes(df["open"].to_numpy(), df["high"].to_numpy(), df["low"].to_numpy(),
                              df["close"].to_numpy(), direction, hold, stop, tp, cost=COST)

    def __hash__(self):
        return id(self)


def trades_for(data: Data, name: str, side: int, hold: str, exit_name: str) -> pd.DataFrame:
    """side +1 = trade with the signal's sign, -1 = against it."""
    rows = []
    for pair, sigs in data.sigs.items():
        for n, pos, sgn in sigs:
            if n != name or len(pos) == 0:
                continue
            idx = data.frames[pair].index
            for d in (1, -1):
                sel = pos[(side * sgn) == d]
                if len(sel) == 0:
                    continue
                r, k = data.outcome(pair, d, HOLDS[hold], exit_name)
                rows.append(pd.DataFrame({"time": idx[sel], "pair": pair, "dir": d, "ret": r[sel], "kind": k[sel]}))
    if not rows:
        return pd.DataFrame(columns=["time", "pair", "dir", "ret", "kind"])
    return pd.concat(rows).dropna(subset=["ret"]).sort_values("time")


def stats(tr: pd.DataFrame) -> dict:
    if tr.empty:
        return {"events": 0, "trades": 0, "mean": np.nan, "t": np.nan, "hit": np.nan, "stopped": np.nan}
    c = tr.groupby("time")["ret"].mean().to_numpy()
    return {"events": len(c), "trades": len(tr), "mean": float(c.mean()), "t": tstat(c),
            "hit": float((tr["ret"] > 0).mean()), "stopped": float((tr["kind"] == 1).mean())}


def periods(tr: pd.DataFrame):
    t = tr["time"]
    return {"disc": tr[t < DISC_END], "val": tr[(t >= DISC_END) & (t < VAL_END)], "test": tr[t >= VAL_END]}


def bh(p: np.ndarray, q: float = 0.10) -> np.ndarray:
    p = np.asarray(p, float)
    ok = ~np.isnan(p)
    out = np.zeros(len(p), bool)
    ps = p[ok]
    if len(ps) == 0:
        return out
    order = np.argsort(ps)
    m = len(ps)
    passed = ps[order] <= q * (np.arange(1, m + 1) / m)
    k = np.flatnonzero(passed).max() + 1 if passed.any() else 0
    sel = np.zeros(m, bool)
    sel[order[:k]] = True
    out[np.flatnonzero(ok)] = sel
    return out


def norm_p(t: float) -> float:
    """One-sided p-value for a t-statistic (normal approximation)."""
    from math import erf, sqrt
    if np.isnan(t):
        return np.nan
    return 0.5 * (1 - erf(t / sqrt(2)))


def account_curve(tr: pd.DataFrame, margin_frac: float) -> pd.Series:
    """Each signal time puts ``margin_frac`` of the account up as margin, split
    equally among the coins that fire; trades of one rule never overlap in our
    use, and P&L is booked at the signal time."""
    g = tr.groupby("time")["ret"].mean().sort_index()
    return pd.Series(np.cumprod(1 + margin_frac * g.to_numpy()), index=g.index)


def mdd(eq: pd.Series) -> float:
    x = np.r_[1.0, eq.to_numpy()]
    return float((x / np.maximum.accumulate(x) - 1).min())


# ---------------------------------------------------------------- main
def main(out: str, start: str, end: str, data_dir: str, pairs=None, cost_bps: float | None = None) -> None:
    global COST
    if cost_bps is not None:
        COST = cost_bps / 1e4
    warnings.filterwarnings("ignore")
    outp = Path(out)
    outp.mkdir(parents=True, exist_ok=True)
    frames = {p: load(p, start, end, data_dir=data_dir) for p in (pairs or PAIRS)}
    btc = frames.get("B-BTC_USDT")
    if btc is None:
        btc = load("B-BTC_USDT", start, end, data_dir=data_dir)
    mev = macro_events(btc)
    sigs = {p: signals_for(df, None if p == "B-BTC_USDT" else btc, mev) for p, df in frames.items()}
    data = Data(frames, sigs)
    names = sorted({n for s in sigs.values() for n, _, _ in s})
    print(f"{len(names)} signals x 2 sides x {len(HOLDS)} holds = {len(names) * 2 * len(HOLDS)} stage-1 tests")

    # stage 1: signal x side x hold, liquidation stop only, scored on discovery
    rows = []
    for n in names:
        for side in (1, -1):
            for hold in HOLDS:
                tr = trades_for(data, n, side, hold, "liq only")
                ps = periods(tr)
                row = {"signal": n, "side": "with" if side > 0 else "against", "hold": hold}
                for k, v in ps.items():
                    row.update({f"{k}_{a}": b for a, b in stats(v).items()})
                rows.append(row)
    s1 = pd.DataFrame(rows)
    s1["disc_p"] = s1["disc_t"].map(norm_p)
    s1["disc_fdr10"] = bh(s1["disc_p"].to_numpy())
    s1.to_csv(outp / "stage1_all.csv", index=False)
    n_tests = int(s1["disc_p"].notna().sum())
    print(f"stage 1: {n_tests} tests, {int(s1['disc_fdr10'].sum())} pass FDR 10% on discovery")

    # candidates: strong on discovery, best hold/side per signal
    cand = s1[(s1["disc_events"] >= MIN_EVENTS) & (s1["disc_t"] >= MIN_T) & (s1["disc_mean"] > 0)]
    cand = cand.sort_values("disc_t", ascending=False).drop_duplicates("signal")
    # stage 2: pick the exit on discovery only
    rows = []
    for _, c in cand.iterrows():
        side = 1 if c["side"] == "with" else -1
        best = None
        for ex in EXITS:
            tr = trades_for(data, c["signal"], side, c["hold"], ex)
            ps = periods(tr)
            st = {k: stats(v) for k, v in ps.items()}
            if best is None or st["disc"]["t"] > best[1]["disc"]["t"]:
                best = (ex, st, tr)
        ex, st, tr = best
        row = {"signal": c["signal"], "side": c["side"], "hold": c["hold"], "exit": ex}
        for k, v in st.items():
            row.update({f"{k}_{a}": b for a, b in v.items()})
        yrs = tr.groupby(tr["time"].dt.year).apply(lambda g: g.groupby("time")["ret"].mean().mean())
        row.update({f"y{y}": v for y, v in yrs.items()})
        row["passes_validation"] = bool(st["val"]["mean"] > 0 and st["val"]["events"] >= 5)
        rows.append(row)
    if not rows:
        (outp / "result.json").write_text(json.dumps({"tests_stage1": n_tests, "candidates": 0}, indent=2))
        print("no candidates")
        return
    s2 = pd.DataFrame(rows).sort_values("disc_t", ascending=False)
    s2.to_csv(outp / "stage2_candidates.csv", index=False)
    print(f"stage 2: {len(s2)} candidates, {int(s2['passes_validation'].sum())} stay positive in validation")

    # final: the validated rules, as one portfolio, on the untouched test period
    fin = s2[s2["passes_validation"]]
    port = []
    for _, r in fin.iterrows():
        tr = trades_for(data, r["signal"], 1 if r["side"] == "with" else -1, r["hold"], r["exit"])
        tr["rule"] = r["signal"]
        port.append(tr)
    res = {"leverage": LEV, "stop_move": LIQ, "cost_bps": COST * 1e4, "tests_stage1": n_tests,
           "fdr_pass_stage1": int(s1["disc_fdr10"].sum()), "candidates": len(s2), "validated": len(fin)}
    if port:
        P = pd.concat(port)
        P.to_csv(outp / "portfolio_trades.csv", index=False)
        for per, sub in periods(P).items():
            st = stats(sub.assign(time=sub["time"]))
            res[f"portfolio_{per}"] = st
        test = P[P["time"] >= VAL_END]
        # rules may fire at the same time; per-time average across rules = one basket
        for f in (0.05, 0.10, 0.20):
            eq = account_curve(test, f)
            res[f"test_account_margin{int(f * 100)}pct"] = {"return": float(eq.iloc[-1] - 1) if len(eq) else 0.0,
                                                             "max_drawdown": mdd(eq) if len(eq) else 0.0}
            eq.to_frame("equity").to_csv(outp / f"test_equity_m{int(f * 100)}.csv")
    (outp / "result.json").write_text(json.dumps(res, indent=2, default=float))
    print(json.dumps(res, indent=2, default=float))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="reports/eventlab/edge")
    ap.add_argument("--start", default="2023-01-01")
    ap.add_argument("--end", default="2026-12-13")
    ap.add_argument("--data-dir", default="data/futures")
    ap.add_argument("--pairs", default="", help="comma list, default all 14")
    ap.add_argument("--cost-bps", type=float, default=None)
    a = ap.parse_args()
    main(a.out, a.start, a.end, a.data_dir, [p for p in a.pairs.split(",") if p] or None, a.cost_bps)
