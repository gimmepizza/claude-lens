# Event lab: event-driven analysis and paper trading

Tests whether scheduled and market events give a tradable edge at a
30-minute to 3-hour horizon on CoinDCX USDT perpetual futures, and paper-trades
the rules that held up.

## Data and method

- **Data:** 15-minute candles for 14 CoinDCX USDT perpetuals (BTC, ETH, SOL, XRP,
  DOGE, BNB, ADA, AVAX, LINK, LTC, BCH, INJ, DOT, TRX), Jan 2023 – Dec 2026,
  from CoinDCX's public API. Contracts with long early outages start after them.
- **Events:**
  - US CPI, the jobs report and FOMC. Dates were typed from the official
    schedules and checked against the market: the 15-minute BTC move on release
    bars is 4.5× normal for CPI, 3.0× for the jobs report and 2.3× for FOMC,
    against about 1.25× on random days.
  - Monthly, quarterly and weekly options expiry at 08:00 UTC.
  - The US open (09:30 ET) and funding settlements (00, 08 and 16 UTC).
  - Weekend CME gaps.
  - 15-minute and 1-hour price shocks (4–8σ) and volume spikes.
  - BTC shocks, to see whether altcoins follow.
- **Trades:** a decision is made at a bar's close. The trade enters at the next
  bar's open and exits at a close 30 minutes, 1, 2 or 3 hours later. When several
  coins fire at once, that counts as one observation.
- **Tests:**
  - Sign-flip p-values, with Benjamini-Hochberg control across all 188 tests.
  - Placebo tests: the same clock time on other days.
  - Hour-shift tests.
  - Results by year and by coin.
  - An in-sample (to Jun 2025) / out-of-sample (Jul 2025 on) split.
  - Fees of 7, 12 and 20 bps per round trip; the base case is 12 bps, taker both ways.

## Findings (Dec 2026 run)

1. **Most events have no edge after fees.** Of 188 event × horizon tests, none
   survives a 10% false-discovery correction. This covers price shocks, volume
   spikes, CME gaps, funding times, the US open, and CPI or jobs-report
   reactions: none beats 12 bps of costs reliably.
2. **Monthly options expiry.** Coins tend to fall into 08:00 UTC on the last
   Friday and bounce afterwards. Fading the last hour and holding 3 h made
   +36 bps net per event in-sample and +16 out-of-sample.
   - Moving the event time by ±1 h kills the effect, so it belongs to the
     expiry itself.
   - Weekly expiries show nothing.
   - It is fading: +66 bps net in 2024, +15 in 2025, +4 in 2026.
3. **The drift into FOMC reverses.** Fading the 4 h move into the 14:00 ET
   statement and holding 3 h made +74 bps net in-sample and +49 out-of-sample
   (12 meetings). Placebo p = 0.001. This rule was chosen after seeing the full
   sample, so treat it as a hypothesis.
4. **Crash bounce.** After a 1-hour fall of 6σ or more, buying and holding 1 h
   made +18 to +33 bps net in every year. The t-statistics are weak, and the
   later data alone isn't significant.
5. **Risk is the clearest result.** In the hour after a CPI or FOMC release, a
   2%+ move against one side happens about 45% of the time, against about 9%
   at the same time on other days. A 50× position is liquidated 58–64% of the
   time, and a 20× position 7–10% of the time against under 1% normally. The
   US open is also 2–8× riskier than the same time at weekends. **Don't hold
   leverage into these releases.**

All three rules together, at 1× leverage with 12 bps fees, made +25% from
Jul 2025 to Dec 2026, with a −17% worst drawdown. That's encouraging but thin
evidence: under 50 independent event days for two of the three rules, and the
expiry effect is decaying. Paper-trade before risking money.

## Run it

```bash
python -m coindcx_agent.eventlab.run  --out reports/eventlab   # full study (~10 min)
python -m coindcx_agent.eventlab.deep --out reports/eventlab   # paths, shift tests, combined rules
python -m coindcx_agent.eventlab.live                          # paper-trade + macro warnings, every 15 min
```

Results are in `reports/eventlab/`. The live scanner sends no orders: it writes
`paper_events.csv`. Add 2026+ CPI dates and 2027+ FOMC dates to `calendar.py`
when they are published.
