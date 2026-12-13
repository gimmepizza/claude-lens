"""Paper-trade the event rules on live CoinDCX futures candles, and warn before
macro releases.

    python -m coindcx_agent.eventlab.live            # loop every 15 minutes
    python -m coindcx_agent.eventlab.live --once     # one scan, then exit

No orders are sent. Each signal opens a *paper* trade in ``paper_events.csv``,
closed after its holding time at the bar close, with the study's cost. The rules
are frozen exactly as tested (see ``FROZEN``); change them only with a new study.
"""

from __future__ import annotations

import argparse
import csv
import logging
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .calendar import FOMC, CPI, et_to_utc, nfp_dates
from .detectors import BAR, DAY_BARS
from .futures_data import fetch, regularize
from .run import PAIRS

log = logging.getLogger(__name__)
COST_BPS = 12.0


@dataclass(frozen=True)
class Signal:
    rule: str
    pair: str
    time: pd.Timestamp        # decision bar's start; entry at the next bar's open
    side: int                 # +1 long, -1 short
    hold_bars: int
    reason: str


def monthly_expiry(ts: pd.Timestamp) -> bool:
    """True if ``ts`` is 08:00 UTC on the last Friday of its month."""
    if ts.weekday() != 4 or ts.hour != 8 or ts.minute != 0:
        return False
    return (ts + pd.Timedelta(days=7)).month != ts.month


def fomc_times() -> set[pd.Timestamp]:
    return {et_to_utc(d, 14, 0) for d in FOMC}


def scan(df: pd.DataFrame, pair: str, last_crash: pd.Timestamp | None = None) -> list[Signal]:
    """Signals on the last closed bar of ``df`` (15-minute bars, regular grid)."""
    out: list[Signal] = []
    if len(df) < DAY_BARS * 3:
        return out
    t = df.index[-1]
    end = t + BAR                        # the clock time at the bar's close
    lc = np.log(df["close"])
    # 1. monthly options expiry: fade the hour into 08:00 UTC, hold 3 h
    if monthly_expiry(end):
        move = lc.iloc[-1] - lc.iloc[-5]
        side = -1 if move > 0 else 1
        out.append(Signal("opex_fade", pair, t, side, 12, f"last hour {move * 1e4:+.0f} bps into expiry"))
    # 2. FOMC: fade the 4 h drift into the 14:00 ET statement, hold 3 h
    if end in fomc_times():
        move = lc.iloc[-1] - lc.iloc[-17]
        side = -1 if move > 0 else 1
        out.append(Signal("fomc_fade", pair, t, side, 12, f"4 h drift {move * 1e4:+.0f} bps into FOMC"))
    # 3. crash: 1 h return below -6 sigma of the last week's 15-min sd, buy, hold 1 h
    r1 = lc.diff()
    sd = r1.iloc[-(7 * DAY_BARS) - 1:-1].std()
    z = (lc.iloc[-1] - lc.iloc[-5]) / (sd * 2)
    if z <= -6 and (last_crash is None or t - last_crash >= 8 * BAR):
        out.append(Signal("crash_bounce", pair, t, 1, 4, f"1 h move {z:.1f} sigma"))
    return out


def upcoming_macro(now: pd.Timestamp, hours: float = 24) -> list[tuple[str, pd.Timestamp]]:
    """Known US releases in the next ``hours`` (CPI dates are typed through 2025;
    add later ones to ``calendar.CPI``)."""
    ev = [("FOMC", et_to_utc(d, 14, 0)) for d in FOMC] + [("CPI", et_to_utc(d, 8, 30)) for d in CPI]
    ev += [("Jobs report", et_to_utc(d, 8, 30)) for d in nfp_dates(str((now - pd.Timedelta(days=40)).date()),
                                                                     str((now + pd.Timedelta(days=40)).date()))]
    return sorted((n, t) for n, t in ev if now <= t <= now + pd.Timedelta(hours=hours))


class PaperBook:
    FIELDS = ["rule", "pair", "side", "signal_time", "entry_time", "entry", "exit_time", "exit", "net_bps", "reason"]

    def __init__(self, path: str | Path = "paper_events.csv"):
        self.path = Path(path)
        self.rows: list[dict] = []
        if self.path.exists():
            with self.path.open() as f:
                self.rows = list(csv.DictReader(f))

    def save(self) -> None:
        with self.path.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=self.FIELDS)
            w.writeheader()
            w.writerows(self.rows)

    def open(self, s: Signal) -> None:
        if any(r["rule"] == s.rule and r["pair"] == s.pair and not r["exit_time"] for r in self.rows):
            return
        self.rows.append({"rule": s.rule, "pair": s.pair, "side": s.side, "signal_time": s.time.isoformat(),
                          "entry_time": (s.time + BAR).isoformat(), "entry": "",
                          "exit_time": "", "exit": "", "net_bps": "", "reason": s.reason,
                          "_hold": s.hold_bars})

    def update(self, data: dict[str, pd.DataFrame]) -> list[dict]:
        """Fill entries and close trades whose holding time has passed."""
        closed = []
        for r in self.rows:
            if r["exit_time"]:
                continue
            df = data.get(r["pair"])
            if df is None:
                continue
            et = pd.Timestamp(r["entry_time"])
            if not r["entry"] and et in df.index:
                r["entry"] = f"{df.at[et, 'open']:.6g}"
            hold = int(r.get("_hold") or {"crash_bounce": 4}.get(r["rule"], 12))
            xt = et + (hold - 1) * BAR
            if r["entry"] and xt in df.index:
                px = df.at[xt, "close"]
                g = int(r["side"]) * np.log(px / float(r["entry"]))
                r.update(exit_time=(xt + BAR).isoformat(), exit=f"{px:.6g}", net_bps=f"{g * 1e4 - COST_BPS:.1f}")
                closed.append(r)
        for r in self.rows:
            r.pop("_hold", None) if r["exit_time"] else None
        return closed


def run_once(book: PaperBook, pairs=PAIRS, state: dict | None = None) -> None:
    state = {} if state is None else state
    now = pd.Timestamp.now(tz="UTC")
    data = {}
    for p in pairs:
        try:
            data[p] = regularize(fetch(p, now - pd.Timedelta(days=9), now))
        except Exception as e:      # network hiccup: skip this coin this round
            log.warning("fetch %s failed: %s", p, e)
    for p, df in data.items():
        for s in scan(df, p, state.get(("crash", p))):
            if s.rule == "crash_bounce":
                state[("crash", p)] = s.time
            log.info("SIGNAL %s %s %s (%s)", s.rule, p, "LONG" if s.side > 0 else "SHORT", s.reason)
            book.open(s)
    for r in book.update(data):
        log.info("CLOSED %s %s net %s bps", r["rule"], r["pair"], r["net_bps"])
    for name, t in upcoming_macro(now):
        log.warning("RISK: %s at %s UTC - in the study, a 2%%+ move against one side happened in "
                    "about 45%% of CPI/FOMC hours; close or cut leverage first.", name, t.strftime("%Y-%m-%d %H:%M"))
    book.save()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--book", default="paper_events.csv")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    book, state = PaperBook(a.book), {}
    while True:
        run_once(book, state=state)
        if a.once:
            break
        # wake 20 s after each 15-minute bar closes
        nxt = (pd.Timestamp.now(tz="UTC").floor("15min") + BAR + pd.Timedelta(seconds=20))
        time.sleep(max(5.0, (nxt - pd.Timestamp.now(tz="UTC")).total_seconds()))


if __name__ == "__main__":
    main()
