import numpy as np
import pandas as pd
import pytest

from coindcx_agent.eventlab import calendar as C
from coindcx_agent.eventlab import detectors as D
from coindcx_agent.eventlab import rules as R
from coindcx_agent.eventlab import study as S
from coindcx_agent.eventlab.futures_data import regularize
from coindcx_agent.eventlab.risk import excursions, liq_move


def walk(n=96 * 40, seed=1, start="2024-01-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="15min", tz="UTC", name="time")
    lc = np.cumsum(rng.normal(0, 0.002, n)) + np.log(40000)
    c = np.exp(lc)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.0005, "low": np.minimum(o, c) * 0.9995,
                         "close": c, "volume": rng.uniform(90, 110, n)}, index=idx)


# ---------------------------------------------------------------- calendar

def test_et_to_utc_handles_daylight_saving():
    assert C.et_to_utc("2024-01-11", 8, 30) == pd.Timestamp("2024-01-11 13:30", tz="UTC")
    assert C.et_to_utc("2024-03-12", 8, 30) == pd.Timestamp("2024-03-12 12:30", tz="UTC")
    assert C.et_to_utc("2024-11-07", 14, 0) == pd.Timestamp("2024-11-07 19:00", tz="UTC")


def test_nfp_dates_rules_and_exceptions():
    d = [str(x) for x in C.nfp_dates("2025-06-01", "2026-01-31")]
    assert "2025-06-06" in d            # plain first Friday
    assert "2025-07-03" in d            # July 4th holiday: Thursday
    assert not any(x.startswith("2025-10") for x in d)   # shutdown: no October release
    assert "2025-11-20" in d and "2025-12-16" in d
    assert "2026-01-09" in d            # Jan 2 too early: moved a week


def test_typed_dates_are_weekdays_and_unique():
    for lst in (C.FOMC, C.CPI):
        ds = pd.to_datetime(lst)
        assert ds.is_unique and (ds.weekday < 5).all()


def test_spike_ratio_detects_planted_release():
    df = walk()
    t = pd.Timestamp("2024-02-01 13:30", tz="UTC")
    df.loc[t, "close"] = df.loc[t, "open"] * 1.02
    assert C.spike_ratio(df, t) > 5


# ---------------------------------------------------------------- data

def test_regularize_fills_gaps_flat_and_trims_long_outages():
    df = walk(96 * 5)
    holed = df.drop(df.index[100:110])
    r = regularize(holed)
    assert len(r) == len(df)
    assert (r["volume"].iloc[100:110] == 0).all()
    assert (r["close"].iloc[100:110] == holed["close"].iloc[99]).all()
    long = df.drop(df.index[10:200])          # ~2 day outage at the start
    assert regularize(long).index[0] == df.index[200]


# ---------------------------------------------------------------- detectors

def test_shock_detected_at_right_bar_with_sign():
    df = walk()
    t = df.index[96 * 20]
    df.loc[t:, ["open", "high", "low", "close"]] *= 0.97      # 3% crash at t
    df.loc[t, "open"] = df["close"].iloc[96 * 20 - 1]
    ev = D.shocks(df, 1, ks=(6,))
    hit = ev[ev["time"] == t]
    assert len(hit) == 1 and hit["sign"].iloc[0] == -1


def test_detectors_do_not_look_ahead():
    df = walk()
    cut = df.index[96 * 25]
    a = D.shocks(df, 1, ks=(4,))
    changed = df.copy()
    changed.loc[cut:, "close"] *= np.random.default_rng(5).uniform(0.9, 1.1, len(changed.loc[cut:]))
    b = D.shocks(changed, 1, ks=(4,))
    before = lambda e: e[e["time"] < cut].reset_index(drop=True).astype({"time": "datetime64[ns, UTC]"})
    pd.testing.assert_frame_equal(before(a), before(b))


def test_clock_event_bar_ends_at_clock_time():
    df = walk(96 * 40, start="2024-03-01")
    ev = D.clock_events(df)
    us = ev[ev["event"] == "us_open"]
    # 2024-03-04 (Mon, EST): 09:30 ET = 14:30 UTC, so the event bar starts 14:15
    assert pd.Timestamp("2024-03-04 14:15", tz="UTC") in set(us["time"])
    opex = ev[(ev["event"] == "opex") & (ev["variant"] == "monthly")]
    assert pd.Timestamp("2024-03-29 07:45", tz="UTC") in set(opex["time"])


# ---------------------------------------------------------------- study

def test_forward_returns_enter_next_open_exit_close():
    df = walk(96 * 30)
    t = df.index[96 * 25]
    ev = pd.DataFrame({"time": [t], "event": ["x"], "variant": ["v"], "sign": [-1.0], "mag": [1.0]})
    out = S.forward_returns(df, ev)
    i = df.index.get_loc(t)
    exp = np.log(df["close"].iloc[i + 4]) - np.log(df["open"].iloc[i + 1])
    assert out["r_1h"].iloc[0] == pytest.approx(exp)
    assert out["s_1h"].iloc[0] == pytest.approx(-exp)


def test_signflip_p():
    rng = np.random.default_rng(0)
    assert S.signflip_p(rng.normal(0, 1, 200)) > 0.05
    assert S.signflip_p(rng.normal(0.5, 1, 200)) < 0.01


def test_benjamini_hochberg():
    p = np.array([0.001, 0.008, 0.039, 0.041, 0.042, 0.06, 0.074, 0.205, 0.212, 0.216])
    assert S.benjamini_hochberg(p, q=0.05).sum() == 2
    assert not S.benjamini_hochberg(np.array([0.5, 0.9])).any()


def test_placebo_flags_planted_effect():
    idx = pd.date_range("2024-01-01", periods=96 * 200, freq="15min", tz="UTC")
    rng = np.random.default_rng(2)
    s = pd.Series(rng.normal(0, 1e-3, len(idx)), index=idx)
    ev = idx[(idx.hour == 8) & (idx.minute == 0) & (idx.weekday == 4)]
    s[ev] += 2e-3
    pool = S.same_clock_pool(idx, ev, tz="UTC", same_weekday=False)
    assert S.placebo(s, ev, pool, n_perm=300)["p"] < 0.01


# ---------------------------------------------------------------- rules / risk

def test_rule_costs_and_compounding():
    ev = pd.DataFrame({"time": pd.to_datetime(["2024-01-01", "2024-01-02"], utc=True), "pair": "A",
                       "event": "e", "variant": "v", "s_1h": [0.01, -0.01]})
    tr = R.trades(ev, R.Rule("e", "v", -1, "1h"), cost_bps=10)
    assert tr["net"].tolist() == pytest.approx([-0.011, 0.009])
    eq = R.simulate(tr, leverage=2)
    assert eq["equity"].iloc[-1] == pytest.approx((1 - 0.022) * (1 + 0.018))
    assert R.max_drawdown(eq["equity"]) == pytest.approx(-0.022)


def test_liquidation_distance_and_excursions():
    assert liq_move(50) == pytest.approx(0.015)
    assert liq_move(3) == pytest.approx(1 / 3 - 0.005)
    df = walk(20)
    x = excursions(df, 4)
    i = 3
    assert x["long_mae"].iloc[i] == pytest.approx(df["low"].iloc[i:i + 4].min() / df["open"].iloc[i] - 1)


# ---------------------------------------------------------------- live scanner

from coindcx_agent.eventlab import live as L  # noqa: E402


def test_monthly_expiry_clock():
    assert L.monthly_expiry(pd.Timestamp("2026-11-27 08:00", tz="UTC"))
    assert not L.monthly_expiry(pd.Timestamp("2026-11-20 08:00", tz="UTC"))
    assert not L.monthly_expiry(pd.Timestamp("2026-11-27 09:00", tz="UTC"))


def test_scan_fades_the_hour_into_expiry():
    df = walk(96 * 10, start="2026-11-17 08:00")
    df = df.loc[:"2026-11-27 07:45"]
    df.loc[df.index[-4]:, ["open", "high", "low", "close"]] *= 1.01    # rally into expiry
    sig = [s for s in L.scan(df, "B-BTC_USDT") if s.rule == "opex_fade"]
    assert len(sig) == 1 and sig[0].side == -1 and sig[0].hold_bars == 12


def test_scan_buys_a_crash_once_per_cooldown():
    df = walk(96 * 10)
    df.loc[df.index[-4]:, ["open", "high", "low", "close"]] *= 0.92
    sig = [s for s in L.scan(df, "X") if s.rule == "crash_bounce"]
    assert len(sig) == 1 and sig[0].side == 1
    assert not [s for s in L.scan(df, "X", last_crash=df.index[-2]) if s.rule == "crash_bounce"]


def test_paper_book_round_trip(tmp_path):
    df = walk(96 * 3)
    book = L.PaperBook(tmp_path / "b.csv")
    s = L.Signal("crash_bounce", "X", df.index[100], 1, 4, "test")
    book.open(s)
    book.open(s)                          # duplicate while open is ignored
    closed = book.update({"X": df})
    assert len(book.rows) == 1 and len(closed) == 1
    exp = np.log(df["close"].iloc[104] / df["open"].iloc[101]) * 1e4 - L.COST_BPS
    assert float(closed[0]["net_bps"]) == pytest.approx(exp, abs=0.1)
    book.save()
    assert L.PaperBook(tmp_path / "b.csv").rows[0]["exit"]


def test_upcoming_macro_lists_jobs_report():
    now = pd.Timestamp("2026-12-03 18:00", tz="UTC")
    names = [n for n, _ in L.upcoming_macro(now, hours=24)]
    assert "Jobs report" in names


# ---------------------------------------------------------------- 20x engine
def _ohlc(rows):
    a = np.array(rows, float)
    return a[:, 0], a[:, 1], a[:, 2], a[:, 3]


def test_leveraged_stop_is_minus_half_margin_plus_fees():
    from coindcx_agent.eventlab.edge import trade_outcomes
    # signal at bar 0, entry at bar 1 open = 100, bar 2 dips to 97 (-3%)
    o, h, l, c = _ohlc([[100, 100, 100, 100], [100, 100.5, 99.5, 100], [100, 100, 97, 98],
                        [98, 99, 98, 99], [99, 99, 99, 99]])
    r, k = trade_outcomes(o, h, l, c, 1, 2, 0.025, None, lev=20, cost=12e-4)
    assert k[0] == 1
    assert abs(r[0] - (-0.5 - 20 * 12e-4)) < 1e-12


def test_leveraged_gap_through_stop_fills_at_open_and_caps_at_margin():
    from coindcx_agent.eventlab.edge import trade_outcomes
    o, h, l, c = _ohlc([[100, 100, 100, 100], [100, 100, 100, 100], [90, 90, 89, 89],
                        [89, 89, 89, 89], [89, 89, 89, 89]])
    r, k = trade_outcomes(o, h, l, c, 1, 2, 0.025, None, lev=20, cost=0.0)
    assert k[0] == 1 and r[0] == -1.0          # -10% x 20 = -200%, capped at the margin


def test_leveraged_take_profit_and_time_exit_for_short():
    from coindcx_agent.eventlab.edge import trade_outcomes
    o, h, l, c = _ohlc([[100, 100, 100, 100], [100, 100.2, 99.8, 100], [100, 100.1, 97, 98],
                        [98, 99, 98, 99], [99, 99, 99, 99]])
    r, k = trade_outcomes(o, h, l, c, -1, 2, 0.025, 0.02, lev=20, cost=0.0)
    assert k[0] == 2 and abs(r[0] - 0.4) < 1e-12   # +2% x 20
    r, k = trade_outcomes(o, h, l, c, -1, 2, 0.025, None, lev=20, cost=0.0)
    assert k[0] == 0 and abs(r[0] - 20 * 0.02) < 1e-12  # closes at 98 after 2 bars
