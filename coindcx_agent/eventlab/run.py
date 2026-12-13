"""Run the full event study and write tables to an output folder.

    python -m coindcx_agent.eventlab.run --out reports/eventlab

Steps: load candles -> validate macro dates -> detect events -> forward returns
-> statistics (sign-flip p-values, Benjamini-Hochberg) -> placebo tests ->
rule selection in-sample / evaluation out-of-sample -> event risk.
"""

from __future__ import annotations

import argparse
import json
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

from . import detectors as D
from . import rules as R
from . import study as S
from .calendar import macro_events, random_spike_baseline
from .futures_data import load
from .risk import event_risk

PAIRS = ["B-BTC_USDT", "B-ETH_USDT", "B-SOL_USDT", "B-XRP_USDT", "B-DOGE_USDT", "B-BNB_USDT",
         "B-ADA_USDT", "B-AVAX_USDT", "B-LINK_USDT", "B-LTC_USDT", "B-BCH_USDT", "B-INJ_USDT",
         "B-DOT_USDT", "B-TRX_USDT"]

# which sign each family's events carry, for placebo draws on the bar panel
CLOCK_SIGN = {"us_open": "sign_1h", "funding": "sign_1h", "opex": "sign_1h", "macro_pre": "sign_4h",
              "CPI_pre": "sign_4h", "NFP_pre": "sign_4h", "FOMC_pre": "sign_4h",
              "CPI_reaction": "sign_bar", "NFP_reaction": "sign_bar", "FOMC_reaction": "sign_bar"}


def main(out: str, start: str, end: str, data_dir: str) -> None:
    warnings.filterwarnings("ignore")
    outp = Path(out)
    outp.mkdir(parents=True, exist_ok=True)
    data = {p: load(p, start, end, data_dir=data_dir) for p in PAIRS}
    btc = data["B-BTC_USDT"]
    result: dict = {"pairs": PAIRS, "start": str(btc.index[0]), "end": str(btc.index[-1]),
                    "split": str(S.SPLIT)}

    # 1. macro dates checked against the market
    mev = macro_events(btc)
    mev.to_csv(outp / "macro_events.csv", index=False)
    result["macro_check"] = {
        "by_event": mev.groupby("event")["spike"].agg(["count", "median"]).round(2).to_dict("index"),
        "random_0830": round(random_spike_baseline(btc, 8, 30), 2),
        "random_1400": round(random_spike_baseline(btc, 14, 0), 2),
    }

    # 2. events and forward returns
    btc_shock = D.shocks(btc, 1, ks=(6,))
    frames = []
    for p, df in data.items():
        ev = D.all_events(df, mev, None if p == "B-BTC_USDT" else btc_shock)
        ev = S.forward_returns(df, ev)
        ev["pair"] = p
        frames.append(ev)
    ev = pd.concat(frames, ignore_index=True)
    # shocks split by direction: crashes and squeezes may behave differently
    sh = ev[ev["event"].isin(["shock_15m", "shock_1h", "volume_spike", "btc_shock_on_alt", "cme_gap"])].copy()
    sh["variant"] = sh["variant"] + np.where(sh["sign"] > 0, " up", " down")
    ev = pd.concat([ev, sh], ignore_index=True)
    ev.to_pickle(outp / "events.pkl")
    print("events", len(ev), flush=True)

    # 3. statistics with p-values and false-discovery control
    sm = S.summarize(ev)
    groups = {k: g for k, g in ev.groupby(["event", "variant"])}
    pcols = {h: [] for h in S.HORIZONS}
    for _, row in sm.iterrows():
        g = groups[(row["event"], row["variant"])]
        if row["period"] == "in-sample":
            g = g[g["time"] < S.SPLIT]
        elif row["period"] == "out-of-sample":
            g = g[g["time"] >= S.SPLIT]
        for h in S.HORIZONS:
            pcols[h].append(S.signflip_p(S.clustered(g, f"s_{h}")) if len(g) else np.nan)
    for h in S.HORIZONS:
        sm[f"p_{h}"] = pcols[h]
    allp = sm[sm["period"] == "all"]
    flat = allp[[f"p_{h}" for h in S.HORIZONS]].to_numpy().ravel()
    disc = S.benjamini_hochberg(flat, q=0.10).reshape(len(allp), len(S.HORIZONS))
    for j, h in enumerate(S.HORIZONS):
        sm.loc[allp.index, f"fdr_{h}"] = disc[:, j]
    sm.to_csv(outp / "summary.csv", index=False)
    print("summary done", flush=True)
    result["n_tests"] = int(np.sum(~np.isnan(flat)))
    result["n_discoveries"] = int(disc.sum())

    # 4. placebo tests on the cross-coin average (scheduled events only)
    panel = S.bar_panel(data)
    idx = btc.index
    plac = []
    series_cache = {(h, sc): S.cross_mean(panel, f"r_{h}", sc) for h in S.HORIZONS for sc in set(CLOCK_SIGN.values())}
    for name, sign_col in CLOCK_SIGN.items():
        g = ev[ev["event"] == name]
        for var, gg in g.groupby("variant"):
            times = pd.DatetimeIndex(gg["time"].unique()).sort_values()
            tz = "UTC" if name in ("funding", "opex") else "America/New_York"
            pool = S.same_clock_pool(idx, times, tz=tz, same_weekday=name != "funding")
            for h in S.HORIZONS:
                series = series_cache[(h, sign_col)]
                r = S.placebo(series, times, pool, n_perm=1000)
                plac.append({"event": name, "variant": var, "horizon": h, **r})
    plac = pd.DataFrame(plac)
    plac.to_csv(outp / "placebo.csv", index=False)
    print("placebo done", flush=True)

    # 5. rules: pick on 2023 - mid-2025, judge on mid-2025 onwards
    sel = R.select(ev)
    sel.to_csv(outp / "rules.csv", index=False)
    chosen = sel[sel["selected"]]
    sims, cost_rows = {}, []
    for _, row in chosen.iterrows():
        rule = R.Rule(row["event"], row["variant"], int(row["direction"]), row["horizon"])
        for cname, c in R.COSTS_BPS.items():
            tr = R.trades(ev[ev["time"] >= S.SPLIT], rule, c)
            sc = R.score(tr)
            eq = R.simulate(tr, leverage=1.0)
            cost_rows.append({"rule": rule.label, "cost": cname, **sc,
                              "oos_return": float(eq["equity"].iloc[-1] - 1) if len(eq) else np.nan,
                              "oos_maxdd": R.max_drawdown(eq["equity"]) if len(eq) else np.nan})
        tr_all = R.trades(ev, rule)
        eq = R.simulate(tr_all, leverage=1.0)
        sims[rule.label] = eq["equity"]
    pd.DataFrame(cost_rows).to_csv(outp / "rules_oos_costs.csv", index=False)
    if sims:
        pd.DataFrame(sims).to_csv(outp / "rules_equity.csv")

    # 6. robustness of the strongest families: by year and by coin
    rob = []
    for (e, v), g in ev.groupby(["event", "variant"]):
        for h in S.HORIZONS:
            by_year = g.groupby(g["time"].dt.year).apply(lambda x: S.clustered(x, f"s_{h}").mean() * 1e4)
            by_pair = g.groupby("pair")[f"s_{h}"].mean() * 1e4
            rob.append({"event": e, "variant": v, "horizon": h,
                        **{f"y{y}": round(val, 1) for y, val in by_year.items()},
                        "pairs_positive": int((by_pair > 0).sum()), "pairs": int(by_pair.notna().sum())})
    pd.DataFrame(rob).to_csv(outp / "robustness.csv", index=False)

    # 7. risk of holding leverage through events
    tbe, base = {}, {}
    for name in ("CPI_pre", "NFP_pre", "FOMC_pre", "opex", "us_open"):
        g = ev[ev["event"] == name]
        if name == "opex":
            g = g[g["variant"] == "monthly"]
        # *_pre bars end at the release: the next bar (entry) is the release bar
        times = pd.DatetimeIndex(g["time"].unique()) + D.BAR
        tz = "UTC" if name == "opex" else "America/New_York"
        tbe[name] = times
        base[name] = S.same_clock_pool(idx, times, tz=tz).difference(times)
    risk = event_risk(data, tbe, base)
    risk.to_csv(outp / "risk.csv", index=False)

    (outp / "result.json").write_text(json.dumps(result, indent=2, default=str))
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="reports/eventlab")
    ap.add_argument("--start", default="2023-01-01")
    ap.add_argument("--end", default=None)
    ap.add_argument("--data-dir", default="data/futures")
    a = ap.parse_args()
    main(a.out, a.start, a.end or str(pd.Timestamp.now(tz="UTC").date()), a.data_dir)
