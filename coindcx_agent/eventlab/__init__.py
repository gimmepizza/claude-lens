"""Event-driven research: event studies and event-triggered trading rules.

Modules
-------
futures_data  download and cache CoinDCX USDT-margined perpetual candles
calendar      scheduled macro events (US CPI, FOMC) with release times in UTC
detectors     crypto-native events found in the price data itself
study         event-study statistics (drift, volatility, significance)
rules         event-triggered trading rules backtested with fees and an out-of-sample split
"""
