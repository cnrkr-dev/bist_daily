#!/usr/bin/env python3
"""
BIST daily technical analysis and recommendation scoring.

Reads public.bist_daily through the Supabase REST API, calculates technical
indicators, VWAP based institutional accumulation proxies, volume profile
POC, weekly alignment and oversold bounce scores, then upserts one row per
ticker into public.bist_daily_scores_meta. After writing, rows older
than the last 30 calendar days are deleted from the target table.

The target table must already exist. Create it once by running
bist_daily_signal_create.sql in the Supabase SQL Editor. No database
view is used: latest recommendations are read directly from
public.bist_daily_scores_meta by fetch_latest_recommendations().

Required environment variables:
    SUPABASE_URL          Supabase project URL, https://PROJECT_REF.supabase.co
    SUPABASE_SERVICE_KEY  Supabase service role or secret key

Examples:
    python bist_daily_analysis.py
    python bist_daily_analysis.py --date 2026-12-28 --top 15
    python bist_daily_analysis.py --dry-run
    python bist_daily_analysis.py --show-latest

This is a technical screening tool, not investment advice.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd

try:
    from supabase import create_client
except ImportError:  # Allows importing indicator functions without the client.
    create_client = None


# ---------------------------------------------------------------------------
# Configuration: tune these values for your own risk and liquidity preference.
# ---------------------------------------------------------------------------
LOOKBACK_CALENDAR_DAYS = 620          # About 420 trading sessions.
MIN_HISTORY_TREND = 120               # Sessions needed for trend recommendation.
MIN_HISTORY_OVERSOLD = 60             # Sessions needed for oversold bounce.
MIN_AVG_TRADED_VALUE_20 = 5_000_000   # TL, 20 session average.
MIN_CLOSE_PRICE = 1.0
TOP_TREND_COUNT = 15
TOP_OVERSOLD_COUNT = 5
MIN_TREND_SCORE_FOR_RECOMMENDATION = 62.0
MIN_OVERSOLD_SCORE_FOR_RECOMMENDATION = 68.0

TARGET_TABLE = "bist_daily_scores_meta"
RETENTION_DAYS = 30  # Keep only the last 30 calendar days in TARGET_TABLE.

SOURCE_COLUMNS = [
    "trade_date",
    "instrument_series_code",
    "bist_100_index",
    "bist_30_index",
    "previous_last_price",
    "opening_price",
    "lowest_price",
    "highest_price",
    "closing_price",
    "closing_session_price",
    "change_to_previous_closing_pct",
    "remaining_bid",
    "remaining_ask",
    "vwap",
    "total_traded_value",
    "total_traded_volume",
    "total_number_of_contracts",
    "traded_value_at_closing_session",
    "traded_value_of_trades_at_closing_price",
    "short_sale_vwap",
    "traded_value_of_short_sale_trades",
    "trade_report_traded_value",
    "midpoint_traded_value",
    "short_sell",
    "ticker",
]

NUMERIC_COLUMNS = [c for c in SOURCE_COLUMNS if c not in ("trade_date", "instrument_series_code", "ticker")]

SIGNAL_COLUMNS = [
    "trade_date", "ticker", "instrument_series_code", "close_price", "vwap",
    "score_total", "score_trend", "score_momentum", "score_volume",
    "score_institutional", "score_weekly", "score_entry_risk",
    "score_oversold_bounce", "signal_type", "recommendation_group",
    "is_recommended", "rank_overall", "rank_in_group", "rank_institutional",
    "rank_oversold", "is_liquid", "history_sessions",
    "return_1d_pct", "return_5d_pct", "return_20d_pct", "return_60d_pct",
    "return_120d_pct", "relative_strength_60d_pct",
    "ema_20", "ema_50", "ema_200", "rsi_14", "rsi_weekly",
    "macd", "macd_signal", "macd_histogram", "stochastic_k", "stochastic_d",
    "bollinger_percent_b", "atr_14", "atr_pct", "adx_14", "plus_di", "minus_di",
    "cmf_20", "mfi_14", "volume_ratio_20", "traded_value_ratio_20",
    "avg_traded_value_20", "close_vs_vwap_pct", "close_vs_vwap_20d_pct",
    "vwap_20d", "close_above_vwap_days_10", "avg_trade_size_ratio_20",
    "closing_session_value_ratio", "closing_session_ratio_to_median",
    "block_trade_value_ratio", "block_trade_ratio_to_median",
    "short_sale_value_ratio", "remaining_bid_ratio",
    "support_1", "resistance_1", "support_distance_pct",
    "resistance_distance_pct", "poc_price", "poc_distance_pct",
    "distance_from_52w_high_pct", "reference_stop_price",
    "weekly_aligned", "is_breakout", "is_oversold_bounce_trigger",
    "reasons", "risk_flags",
]


# ---------------------------------------------------------------------------
# Small scoring helpers
# ---------------------------------------------------------------------------
def clip(value: float, low: float = 0.0, high: float = 100.0) -> float:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return (low + high) / 2.0
    return float(max(low, min(high, value)))


def scale(value: float, low: float, high: float, points: float) -> float:
    """Linear score. Works in reverse too, for example scale(rsi, 55, 25, 20)."""
    if value is None or pd.isna(value):
        return points / 2.0
    if high == low:
        return points / 2.0
    return clip((float(value) - low) / (high - low), 0.0, 1.0) * points


def ideal_range_score(value: float, ideal_low: float, ideal_high: float,
                      hard_low: float, hard_high: float, points: float) -> float:
    """Full points inside the ideal range, fading to zero at hard limits."""
    if value is None or pd.isna(value):
        return points / 2.0
    value = float(value)
    if ideal_low <= value <= ideal_high:
        return points
    if value < ideal_low:
        return scale(value, hard_low, ideal_low, points)
    return scale(value, hard_high, ideal_high, points)


def pct_change_value(current: float, reference: float) -> float:
    if current is None or reference is None or pd.isna(current) or pd.isna(reference) or reference == 0:
        return np.nan
    return (float(current) / float(reference) - 1.0) * 100.0


def last_value(series: pd.Series, default=np.nan):
    clean = series.dropna()
    return clean.iloc[-1] if len(clean) else default


def value_ago(series: pd.Series, periods: int, default=np.nan):
    clean = series.dropna()
    return clean.iloc[-1 - periods] if len(clean) > periods else default


# ---------------------------------------------------------------------------
# Technical indicators, implemented with pandas and numpy only
# ---------------------------------------------------------------------------
def ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False, min_periods=span).mean()


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    result = 100 - (100 / (1 + rs))
    result = result.where(avg_loss != 0, 100.0)
    result = result.where(~((avg_gain == 0) & (avg_loss == 0)), 50.0)
    return result


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    prev_close = close.shift(1)
    return pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    return true_range(high, low, close).ewm(
        alpha=1 / period, adjust=False, min_periods=period
    ).mean()


def adx(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14):
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=close.index
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=close.index
    )
    tr_smooth = true_range(high, low, close).ewm(
        alpha=1 / period, adjust=False, min_periods=period
    ).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / tr_smooth
    minus_di = 100 * minus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / tr_smooth
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    adx_value = dx.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    return adx_value, plus_di, minus_di


def stochastic(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14):
    lowest = low.rolling(period).min()
    highest = high.rolling(period).max()
    k = 100 * (close - lowest) / (highest - lowest).replace(0, np.nan)
    k_smooth = k.rolling(3).mean()
    d = k_smooth.rolling(3).mean()
    return k_smooth, d


def cmf(high: pd.Series, low: pd.Series, close: pd.Series,
        volume: pd.Series, period: int = 20) -> pd.Series:
    price_range = (high - low).replace(0, np.nan)
    money_flow_multiplier = ((close - low) - (high - close)) / price_range
    money_flow_volume = money_flow_multiplier.fillna(0) * volume
    return money_flow_volume.rolling(period).sum() / volume.rolling(period).sum().replace(0, np.nan)


def mfi(high: pd.Series, low: pd.Series, close: pd.Series,
        volume: pd.Series, period: int = 14) -> pd.Series:
    typical = (high + low + close) / 3.0
    money_flow = typical * volume
    positive = money_flow.where(typical.diff() > 0, 0.0)
    negative = money_flow.where(typical.diff() < 0, 0.0)
    ratio = positive.rolling(period).sum() / negative.rolling(period).sum().replace(0, np.nan)
    return 100 - (100 / (1 + ratio))


def ratio_to_prior_median(series: pd.Series, window: int = 20) -> float:
    """Today divided by the median of the previous sessions, today excluded."""
    if len(series) < 6 or pd.isna(series.iloc[-1]):
        return np.nan
    prior = series.iloc[:-1].tail(window).replace(0, np.nan).dropna()
    if len(prior) < 5 or prior.median() == 0:
        return np.nan
    return float(series.iloc[-1] / prior.median())


def window_return_pct(group: pd.DataFrame, sessions: int) -> float:
    """
    Prefer the official daily percentage change. This reduces distortion from
    splits and bonus issues compared with a raw close to close calculation.
    """
    changes = group["change_to_previous_closing_pct"].tail(sessions)
    if len(changes) == sessions and changes.notna().mean() >= 0.8:
        clean = changes.fillna(0).clip(-30, 30)
        return float((np.prod(1 + clean / 100.0) - 1) * 100)
    close = group["closing_price"]
    if len(close) > sessions:
        return pct_change_value(close.iloc[-1], close.iloc[-1 - sessions])
    return np.nan


def volume_profile_poc(group: pd.DataFrame, sessions: int = 90, bins: int = 24) -> float:
    """
    Approximate daily volume profile. Each session contributes its volume at
    that session VWAP, which is more realistic than using only the close.
    """
    data = group.tail(sessions).copy()
    typical = (data["highest_price"] + data["lowest_price"] + data["closing_price"]) / 3.0
    data["profile_price"] = data["vwap"].fillna(typical)
    data["profile_volume"] = data["total_traded_volume"].fillna(
        data["total_traded_value"] / data["profile_price"].replace(0, np.nan)
    )
    data = data.dropna(subset=["profile_price", "profile_volume"])
    data = data[(data["profile_price"] > 0) & (data["profile_volume"] > 0)]
    if len(data) < 20:
        return np.nan
    low = data["profile_price"].quantile(0.02)
    high = data["profile_price"].quantile(0.98)
    if pd.isna(low) or pd.isna(high) or high <= low:
        return float(last_value(data["profile_price"]))
    edges = np.linspace(low, high, bins + 1)
    bucket = np.clip(np.digitize(data["profile_price"], edges) - 1, 0, bins - 1)
    volume_by_bucket = np.bincount(bucket, weights=data["profile_volume"], minlength=bins)
    poc_bucket = int(np.argmax(volume_by_bucket))
    return float((edges[poc_bucket] + edges[poc_bucket + 1]) / 2.0)


def support_resistance(group: pd.DataFrame, close_price: float, atr_value: float):
    """Nearest swing support and resistance from the last 120 sessions."""
    data = group.tail(120).reset_index(drop=True)
    supports, resistances = [], []
    window = 5
    for i in range(window, len(data) - window):
        segment_high = data["highest_price"].iloc[i - window:i + window + 1]
        segment_low = data["lowest_price"].iloc[i - window:i + window + 1]
        if data["highest_price"].iloc[i] >= segment_high.max():
            resistances.append(float(data["highest_price"].iloc[i]))
        if data["lowest_price"].iloc[i] <= segment_low.min():
            supports.append(float(data["lowest_price"].iloc[i]))

    support_candidates = sorted({s for s in supports if s < close_price * 0.997}, reverse=True)
    resistance_candidates = sorted({r for r in resistances if r > close_price * 1.003})

    if support_candidates:
        support = support_candidates[0]
    else:
        prior_low = group["lowest_price"].iloc[:-1].tail(60).min()
        support = float(prior_low) if pd.notna(prior_low) and prior_low < close_price else close_price - 2 * atr_value

    if resistance_candidates:
        resistance = resistance_candidates[0]
    else:
        prior_high = group["highest_price"].iloc[:-1].tail(250).max()
        if pd.notna(prior_high) and prior_high > close_price * 1.003:
            resistance = float(prior_high)
        else:
            # New high area: use an ATR based reference instead of inventing a level.
            resistance = close_price + 2 * atr_value
    return float(support), float(resistance)


# ---------------------------------------------------------------------------
# Data preparation and benchmark
# ---------------------------------------------------------------------------
def prepare_data(df: pd.DataFrame) -> pd.DataFrame:
    data = df.copy()
    for column in SOURCE_COLUMNS:
        if column not in data.columns:
            data[column] = np.nan
    data["trade_date"] = pd.to_datetime(data["trade_date"]).dt.normalize()
    for column in NUMERIC_COLUMNS:
        data[column] = pd.to_numeric(data[column], errors="coerce")

    derived_ticker = (
        data["instrument_series_code"].astype(str).str.upper().str.split(".").str[0].str.strip()
    )
    data["ticker"] = data["ticker"].fillna(derived_ticker)
    data["ticker"] = data["ticker"].astype(str).str.upper().str.strip()
    data = data[data["ticker"].str.match(r"^[A-Z0-9]{3,8}$", na=False)]

    # Borsa Istanbul equity series normally end with .E. If this filter would
    # remove almost everything, the source format is different, so keep all.
    series = data["instrument_series_code"].astype(str).str.upper()
    equity_mask = ~series.str.contains(".", regex=False) | series.str.endswith(".E")
    if len(data) and equity_mask.mean() >= 0.30:
        data = data[equity_mask]

    data["closing_price"] = data["closing_price"].fillna(data["closing_session_price"])
    data = data[data["closing_price"] > 0]
    for column in ("opening_price", "highest_price", "lowest_price"):
        data[column] = data[column].fillna(data["closing_price"])
    data["highest_price"] = data[["highest_price", "opening_price", "closing_price"]].max(axis=1)
    data["lowest_price"] = data[["lowest_price", "opening_price", "closing_price"]].min(axis=1)

    implied_volume = data["total_traded_value"] / data["closing_price"]
    data["total_traded_volume"] = data["total_traded_volume"].fillna(implied_volume)
    data["total_traded_value"] = data["total_traded_value"].fillna(
        data["total_traded_volume"] * data["closing_price"]
    )
    implied_vwap = data["total_traded_value"] / data["total_traded_volume"].replace(0, np.nan)
    typical = (data["highest_price"] + data["lowest_price"] + data["closing_price"]) / 3.0
    data["vwap"] = data["vwap"].fillna(implied_vwap).fillna(typical)

    data = data.sort_values(["trade_date", "ticker", "total_traded_value"])
    data = data.drop_duplicates(subset=["trade_date", "ticker"], keep="last")
    data = data.sort_values(["ticker", "trade_date"]).reset_index(drop=True)

    calculated_change = data.groupby("ticker")["closing_price"].pct_change() * 100
    data["change_to_previous_closing_pct"] = data[
        "change_to_previous_closing_pct"
    ].fillna(calculated_change)
    return data


def benchmark_returns(data: pd.DataFrame) -> dict[int, float]:
    """
    bist_100_index is treated as a membership flag when values are 0 or 1.
    If it contains index levels instead, those levels are used directly.
    The benchmark return is the median BIST 100 member return when possible.
    """
    daily_return = None
    flag = data["bist_100_index"]
    if flag.notna().any() and flag.max() > 10:
        index_level = data.groupby("trade_date")["bist_100_index"].median().sort_index()
        daily_return = index_level.pct_change()
    else:
        members = data[data["bist_100_index"] == 1] if flag.notna().any() else data
        if members["ticker"].nunique() < 20:
            members = data
        daily_return = (
            members.groupby("trade_date")["change_to_previous_closing_pct"].median().sort_index() / 100.0
        )
    daily_return = daily_return.dropna().clip(-0.20, 0.20)
    result = {}
    for sessions in (5, 20, 60, 120):
        tail = daily_return.tail(sessions)
        result[sessions] = float((np.prod(1 + tail) - 1) * 100) if len(tail) else np.nan
    return result


# ---------------------------------------------------------------------------
# Per ticker analysis
# ---------------------------------------------------------------------------
def analyze_ticker(ticker: str, group: pd.DataFrame, target_date: pd.Timestamp,
                   bench: dict[int, float], min_avg_traded_value: float):
    group = group[group["trade_date"] <= target_date].sort_values("trade_date").copy()
    if len(group) < 40 or group["trade_date"].iloc[-1] != target_date:
        return None

    close = group["closing_price"]
    high = group["highest_price"]
    low = group["lowest_price"]
    open_price = group["opening_price"]
    volume = group["total_traded_volume"].fillna(0)
    traded_value = group["total_traded_value"].fillna(0)
    vwap = group["vwap"]

    ema20, ema50, ema100, ema200 = ema(close, 20), ema(close, 50), ema(close, 100), ema(close, 200)
    rsi14 = rsi(close, 14)
    macd_line = ema(close, 12) - ema(close, 26)
    macd_signal = macd_line.ewm(span=9, adjust=False, min_periods=9).mean()
    macd_hist = macd_line - macd_signal
    stoch_k, stoch_d = stochastic(high, low, close)
    atr14 = atr(high, low, close)
    adx14, plus_di, minus_di = adx(high, low, close)
    cmf20 = cmf(high, low, close, volume)
    mfi14 = mfi(high, low, close, volume)

    sma20 = close.rolling(20).mean()
    std20 = close.rolling(20).std()
    bollinger_percent_b = (close - (sma20 - 2 * std20)) / (4 * std20).replace(0, np.nan)
    obv = (np.sign(close.diff()).fillna(0) * volume).cumsum()
    obv_slope = (obv - obv.shift(20)) / volume.rolling(20).sum().replace(0, np.nan)

    last = group.iloc[-1]
    close_price = float(last["closing_price"])
    open_value = float(last["opening_price"])
    high_value = float(last["highest_price"])
    low_value = float(last["lowest_price"])
    prev_close = float(close.iloc[-2]) if len(close) > 1 else close_price
    change_1d = float(last["change_to_previous_closing_pct"]) if pd.notna(
        last["change_to_previous_closing_pct"]
    ) else pct_change_value(close_price, prev_close)

    returns = {sessions: window_return_pct(group, sessions) for sessions in (5, 20, 60, 120)}
    relative_strength_60 = returns[60] - bench.get(60, np.nan)

    volume_ratio = ratio_to_prior_median(volume, 20)
    traded_value_ratio = ratio_to_prior_median(traded_value, 20)
    avg_traded_value_20 = float(traded_value.tail(20).mean())
    is_liquid = avg_traded_value_20 >= min_avg_traded_value and close_price >= MIN_CLOSE_PRICE

    # VWAP and institutional accumulation proxies.
    vwap_today = float(last["vwap"]) if pd.notna(last["vwap"]) else np.nan
    close_vs_vwap = pct_change_value(close_price, vwap_today)
    vwap_20d_series = traded_value.rolling(20).sum() / volume.rolling(20).sum().replace(0, np.nan)
    vwap_20d = float(last_value(vwap_20d_series))
    close_vs_vwap_20d = pct_change_value(close_price, vwap_20d)
    vwap_20d_slope = pct_change_value(vwap_20d, value_ago(vwap_20d_series, 5))
    close_above_vwap_days_10 = int((close.tail(10) > vwap.tail(10)).sum())

    contracts = group["total_number_of_contracts"].replace(0, np.nan)
    avg_trade_size = traded_value / contracts
    avg_trade_size_ratio = ratio_to_prior_median(avg_trade_size, 20)

    closing_ratio_series = group["traded_value_at_closing_session"] / traded_value.replace(0, np.nan)
    closing_ratio = float(last_value(closing_ratio_series))
    closing_ratio_to_median = ratio_to_prior_median(closing_ratio_series, 20)

    block_value = group["midpoint_traded_value"].fillna(0) + group["trade_report_traded_value"].fillna(0)
    block_ratio_series = block_value / traded_value.replace(0, np.nan)
    block_ratio = float(last_value(block_ratio_series))
    block_ratio_to_median = ratio_to_prior_median(block_ratio_series, 20)

    short_ratio_series = group["traded_value_of_short_sale_trades"] / traded_value.replace(0, np.nan)
    short_ratio = float(last_value(short_ratio_series))
    short_vwap = float(last["short_sale_vwap"]) if pd.notna(last["short_sale_vwap"]) else np.nan

    bid = last["remaining_bid"]
    ask = last["remaining_ask"]
    remaining_bid_ratio = float(bid / (bid + ask)) if pd.notna(bid) and pd.notna(ask) and (bid + ask) > 0 else np.nan

    price_range = high_value - low_value
    close_location = ((close_price - low_value) - (high_value - close_price)) / price_range if price_range > 0 else 0.0
    direction_multiplier = 1.0 if change_1d >= 0 else 0.35
    close_direction_multiplier = 1.0 if close_price >= vwap_today else 0.45

    institutional_parts = [
        scale(close_vs_vwap, -1.5, 1.5, 18),
        scale(close_vs_vwap_20d, -3, 3, 14),
        scale(vwap_20d_slope, -1, 2, 8),
        scale(close_above_vwap_days_10, 3, 8, 10),
        scale(avg_trade_size_ratio, 0.8, 1.6, 15) * direction_multiplier,
        scale(closing_ratio_to_median, 0.8, 1.8, 12) * close_direction_multiplier,
        scale(block_ratio_to_median, 0.8, 2.0, 8) * direction_multiplier,
        scale(remaining_bid_ratio, 0.35, 0.65, 5),
        scale(close_location, -0.5, 0.8, 5),
    ]
    # Shorts being absorbed: heavy shorting, price still rises, close above
    # the average short sale price. Heavy shorting on a down day is negative.
    if pd.notna(short_ratio) and short_ratio > 0:
        if change_1d > 0 and (pd.isna(short_vwap) or close_price > short_vwap):
            institutional_parts.append(scale(short_ratio, 0.01, 0.15, 5))
        elif change_1d < 0:
            institutional_parts.append(scale(short_ratio, 0.15, 0.01, 5))
        else:
            institutional_parts.append(2.5)
    else:
        institutional_parts.append(2.5)
    score_institutional = clip(sum(institutional_parts))

    # Weekly alignment.
    weekly = group.set_index("trade_date").resample("W-FRI").agg(
        close=("closing_price", "last"), volume=("total_traded_volume", "sum")
    ).dropna(subset=["close"])
    weekly_ema10 = ema(weekly["close"], 10)
    weekly_ema30 = ema(weekly["close"], 30)
    weekly_rsi = rsi(weekly["close"], 14)
    weekly_close = float(last_value(weekly["close"], close_price))
    weekly_ema10_value = float(last_value(weekly_ema10))
    weekly_ema30_value = float(last_value(weekly_ema30))
    rsi_weekly_value = float(last_value(weekly_rsi))
    weekly_return_4 = pct_change_value(weekly_close, value_ago(weekly["close"], 4))
    weekly_aligned = bool(
        pd.notna(weekly_ema10_value) and pd.notna(weekly_ema30_value)
        and weekly_close > weekly_ema10_value > weekly_ema30_value
    )
    score_weekly = clip(
        scale(pct_change_value(weekly_close, weekly_ema10_value), -5, 5, 35)
        + scale(pct_change_value(weekly_ema10_value, weekly_ema30_value), -5, 5, 30)
        + ideal_range_score(rsi_weekly_value, 48, 68, 30, 82, 20)
        + scale(weekly_return_4, -6, 10, 15)
    )

    # Support, resistance and volume profile.
    atr_value = float(last_value(atr14, close_price * 0.02))
    support, resistance = support_resistance(group, close_price, atr_value)
    support_distance = pct_change_value(close_price, support)
    resistance_distance = pct_change_value(resistance, close_price)
    poc = volume_profile_poc(group)
    poc_distance = pct_change_value(close_price, poc)
    high_52w = float(high.tail(250).max())
    distance_52w_high = pct_change_value(close_price, high_52w)
    prior_high_60 = float(high.iloc[:-1].tail(60).max()) if len(high) > 1 else np.nan
    is_breakout = bool(pd.notna(prior_high_60) and close_price > prior_high_60 and volume_ratio >= 1.4)

    ema20_value, ema50_value, ema200_value = (float(last_value(x)) for x in (ema20, ema50, ema200))
    long_average = ema200_value if pd.notna(ema200_value) else float(last_value(ema100))
    ema20_slope_10 = pct_change_value(ema20_value, value_ago(ema20, 10))
    adx_value = float(last_value(adx14))
    plus_di_value = float(last_value(plus_di))
    minus_di_value = float(last_value(minus_di))
    trend_strength_points = scale(adx_value, 15, 35, 15) if plus_di_value >= minus_di_value else scale(adx_value, 35, 15, 15) * 0.4

    score_trend = clip(
        scale(pct_change_value(close_price, ema50_value), -5, 5, 25)
        + scale(pct_change_value(close_price, long_average), -10, 10, 25)
        + scale(pct_change_value(ema50_value, long_average), -5, 5, 20)
        + scale(ema20_slope_10, -3, 3, 15)
        + trend_strength_points
    )
    macd_hist_value = float(last_value(macd_hist))
    score_momentum = clip(
        scale(returns[20], -5, 15, 25)
        + scale(returns[60], -10, 30, 25)
        + scale(relative_strength_60, -10, 20, 30)
        + scale(macd_hist_value / close_price * 100 if close_price else np.nan, -0.5, 1.0, 20)
    )
    volume_points = scale(volume_ratio, 0.7, 2.0, 35)
    if pd.notna(volume_ratio) and volume_ratio > 3.5:
        volume_points *= 0.75  # Possible climax rather than healthy confirmation.
    score_volume = clip(
        volume_points
        + scale(traded_value_ratio, 0.7, 2.0, 25)
        + scale(float(last_value(cmf20)), -0.10, 0.25, 20)
        + scale(float(last_value(obv_slope)), -0.20, 0.40, 20)
    )

    rsi_value = float(last_value(rsi14))
    atr_pct = atr_value / close_price * 100 if close_price else np.nan
    distance_ema20 = pct_change_value(close_price, ema20_value)
    score_entry_risk = clip(
        ideal_range_score(rsi_value, 48, 66, 30, 82, 30)
        + ideal_range_score(distance_ema20, 0, 5, -10, 14, 25)
        + ideal_range_score(atr_pct, 1.2, 3.5, 0.4, 8, 20)
        + (25 if is_breakout else scale(resistance_distance, 1.0, 8.0, 25))
    )

    score_total = clip(
        0.25 * score_trend
        + 0.20 * score_momentum
        + 0.15 * score_volume
        + 0.20 * score_institutional
        + 0.10 * score_weekly
        + 0.10 * score_entry_risk
    )

    # Oversold bounce: separate from the trend score on purpose.
    stoch_k_value = float(last_value(stoch_k))
    stoch_d_value = float(last_value(stoch_d))
    percent_b_value = float(last_value(bollinger_percent_b))
    rsi_3d_ago = float(value_ago(rsi14, 3))
    rsi_turning_up = pd.notna(rsi_value) and pd.notna(rsi_3d_ago) and rsi_value > rsi_3d_ago + 2
    near_20d_low = close_price <= float(close.tail(20).min()) * 1.02
    bullish_divergence = bool(near_20d_low and rsi_turning_up and rsi_value < 48)
    lower_shadow = min(open_value, close_price) - low_value
    body = abs(close_price - open_value)
    bullish_candle = close_price > open_value and close_price > prev_close and (
        lower_shadow > body or close_price > float(open_price.iloc[-2])
    )
    bounce_trigger = bool(
        change_1d > 0 and close_price > vwap_today
        and (rsi_turning_up or bullish_candle or stoch_k_value > stoch_d_value)
        and (pd.isna(volume_ratio) or volume_ratio >= 1.0)
    )
    trigger_points = 0
    trigger_points += 5 if change_1d > 0 else 0
    trigger_points += 4 if close_price > vwap_today else 0
    trigger_points += 3 if bullish_candle else 0
    trigger_points += 2 if pd.notna(volume_ratio) and volume_ratio >= 1.3 else 0

    support_proximity_points = scale(abs(support_distance), 10, 0, 10) if pd.notna(support_distance) else 5
    if pd.notna(support_distance) and support_distance < -3:
        support_proximity_points *= 0.35  # Support already lost by a wide margin.

    score_oversold = clip(
        scale(rsi_value, 55, 25, 22)
        + scale(stoch_k_value, 50, 10, 12)
        + scale(percent_b_value, 0.60, 0.0, 10)
        + scale(distance_ema20, 0, -12, 12)
        + scale(returns[20], -2, -20, 12)
        + support_proximity_points
        + trigger_points
        + (8 if bullish_divergence else 4 if rsi_turning_up else 0)
    )

    if is_breakout and score_total >= 60:
        signal_type = "BREAKOUT_CANDIDATE"
    elif score_oversold >= 68 and bounce_trigger:
        signal_type = "OVERSOLD_BOUNCE"
    elif score_institutional >= 75 and -6 <= returns[20] <= 10 and score_trend >= 50:
        signal_type = "INSTITUTIONAL_ACCUMULATION"
    elif score_total >= 70 and score_trend >= 65:
        signal_type = "TREND_BUY_CANDIDATE"
    elif score_oversold >= 62:
        signal_type = "OVERSOLD_WATCH"
    elif score_total >= 55:
        signal_type = "WATCH"
    elif score_trend < 40 and score_total < 45:
        signal_type = "WEAK_AVOID"
    else:
        signal_type = "NEUTRAL"

    reasons = []
    if pd.notna(ema50_value) and pd.notna(long_average) and close_price > ema50_value > long_average:
        reasons.append("Fiyat EMA50 ve uzun ortalamanın üstünde")
    if weekly_aligned:
        reasons.append("Haftalık trend uyumlu")
    if pd.notna(close_vs_vwap) and close_vs_vwap > 0:
        reasons.append(f"Kapanış VWAP üstünde (%{close_vs_vwap:.1f})")
    if pd.notna(close_vs_vwap_20d) and close_vs_vwap_20d > 0:
        reasons.append(f"20 günlük VWAP üstünde (%{close_vs_vwap_20d:.1f})")
    if pd.notna(volume_ratio) and volume_ratio >= 1.4:
        reasons.append(f"Hacim 20 gün medyanının {volume_ratio:.1f} katı")
    if pd.notna(avg_trade_size_ratio) and avg_trade_size_ratio >= 1.3 and change_1d >= 0:
        reasons.append(f"Ortalama işlem büyüklüğü {avg_trade_size_ratio:.1f} kat")
    if pd.notna(closing_ratio_to_median) and closing_ratio_to_median >= 1.4 and close_price >= vwap_today:
        reasons.append("Kapanış seansı yoğunluğu yüksek")
    if pd.notna(poc_distance) and poc_distance > 0:
        reasons.append(f"Hacim profili POC üstünde (%{poc_distance:.1f})")
    if pd.notna(relative_strength_60) and relative_strength_60 > 5:
        reasons.append(f"60 gün göreceli güç +%{relative_strength_60:.1f}")
    if is_breakout:
        reasons.append("60 gün zirvesi hacimle kırıldı")
    if score_oversold >= 62:
        reasons.append(f"Aşırı satım tepki skoru {score_oversold:.0f}")
    if bullish_divergence:
        reasons.append("RSI pozitif uyumsuzluk ihtimali")

    risk_flags = []
    if pd.notna(rsi_value) and rsi_value >= 75:
        risk_flags.append(f"RSI {rsi_value:.0f} aşırı alım")
    if pd.notna(distance_ema20) and distance_ema20 >= 10:
        risk_flags.append(f"EMA20den %{distance_ema20:.1f} uzak")
    if pd.notna(resistance_distance) and resistance_distance < 2 and not is_breakout:
        risk_flags.append(f"Dirence sadece %{resistance_distance:.1f} kaldı")
    if pd.notna(atr_pct) and atr_pct >= 5:
        risk_flags.append(f"ATR %{atr_pct:.1f} yüksek oynaklık")
    if not is_liquid:
        risk_flags.append("Likidite filtresi altında")
    if pd.notna(support_distance) and support_distance < -3:
        risk_flags.append("Destek belirgin şekilde kırılmış")
    if score_oversold >= 62 and not bounce_trigger:
        risk_flags.append("Tepki tetiği henüz yok, düşen bıçak riski")

    return {
        "trade_date": target_date.date(),
        "ticker": ticker,
        "instrument_series_code": last["instrument_series_code"],
        "close_price": close_price,
        "vwap": vwap_today,
        "score_total": round(score_total, 2),
        "score_trend": round(score_trend, 2),
        "score_momentum": round(score_momentum, 2),
        "score_volume": round(score_volume, 2),
        "score_institutional": round(score_institutional, 2),
        "score_weekly": round(score_weekly, 2),
        "score_entry_risk": round(score_entry_risk, 2),
        "score_oversold_bounce": round(score_oversold, 2),
        "signal_type": signal_type,
        "recommendation_group": None,
        "is_recommended": False,
        "rank_overall": None,
        "rank_in_group": None,
        "rank_institutional": None,
        "rank_oversold": None,
        "is_liquid": bool(is_liquid),
        "history_sessions": int(len(group)),
        "return_1d_pct": round(change_1d, 2) if pd.notna(change_1d) else np.nan,
        "return_5d_pct": round(returns[5], 2) if pd.notna(returns[5]) else np.nan,
        "return_20d_pct": round(returns[20], 2) if pd.notna(returns[20]) else np.nan,
        "return_60d_pct": round(returns[60], 2) if pd.notna(returns[60]) else np.nan,
        "return_120d_pct": round(returns[120], 2) if pd.notna(returns[120]) else np.nan,
        "relative_strength_60d_pct": round(relative_strength_60, 2) if pd.notna(relative_strength_60) else np.nan,
        "ema_20": ema20_value, "ema_50": ema50_value, "ema_200": ema200_value,
        "rsi_14": rsi_value, "rsi_weekly": rsi_weekly_value,
        "macd": float(last_value(macd_line)), "macd_signal": float(last_value(macd_signal)),
        "macd_histogram": macd_hist_value,
        "stochastic_k": stoch_k_value, "stochastic_d": stoch_d_value,
        "bollinger_percent_b": percent_b_value,
        "atr_14": atr_value, "atr_pct": atr_pct, "adx_14": adx_value,
        "plus_di": plus_di_value, "minus_di": minus_di_value,
        "cmf_20": float(last_value(cmf20)), "mfi_14": float(last_value(mfi14)),
        "volume_ratio_20": volume_ratio, "traded_value_ratio_20": traded_value_ratio,
        "avg_traded_value_20": avg_traded_value_20,
        "close_vs_vwap_pct": close_vs_vwap,
        "close_vs_vwap_20d_pct": close_vs_vwap_20d,
        "vwap_20d": vwap_20d,
        "close_above_vwap_days_10": close_above_vwap_days_10,
        "avg_trade_size_ratio_20": avg_trade_size_ratio,
        "closing_session_value_ratio": closing_ratio,
        "closing_session_ratio_to_median": closing_ratio_to_median,
        "block_trade_value_ratio": block_ratio,
        "block_trade_ratio_to_median": block_ratio_to_median,
        "short_sale_value_ratio": short_ratio,
        "remaining_bid_ratio": remaining_bid_ratio,
        "support_1": support, "resistance_1": resistance,
        "support_distance_pct": support_distance,
        "resistance_distance_pct": resistance_distance,
        "poc_price": poc, "poc_distance_pct": poc_distance,
        "distance_from_52w_high_pct": distance_52w_high,
        "reference_stop_price": max(close_price - 2 * atr_value, 0),
        "weekly_aligned": weekly_aligned,
        "is_breakout": is_breakout,
        "is_oversold_bounce_trigger": bounce_trigger,
        "reasons": "; ".join(reasons),
        "risk_flags": "; ".join(risk_flags),
    }


def build_signals(data: pd.DataFrame, target_date: pd.Timestamp,
                  top_trend: int = TOP_TREND_COUNT,
                  min_avg_traded_value: float = MIN_AVG_TRADED_VALUE_20) -> pd.DataFrame:
    bench = benchmark_returns(data[data["trade_date"] <= target_date])
    rows = []
    for ticker, group in data.groupby("ticker", sort=False):
        row = analyze_ticker(ticker, group, target_date, bench, min_avg_traded_value)
        if row:
            rows.append(row)
    if not rows:
        return pd.DataFrame(columns=SIGNAL_COLUMNS)

    signals = pd.DataFrame(rows)
    signals["rank_overall"] = signals["score_total"].rank(ascending=False, method="min").astype(int)
    signals["rank_institutional"] = signals["score_institutional"].rank(ascending=False, method="min").astype(int)
    signals["rank_oversold"] = signals["score_oversold_bounce"].rank(ascending=False, method="min").astype(int)

    trend_eligible = signals[
        signals["is_liquid"]
        & (signals["history_sessions"] >= MIN_HISTORY_TREND)
        & (signals["score_total"] >= MIN_TREND_SCORE_FOR_RECOMMENDATION)
        & (signals["score_trend"] >= 55)
        & (signals["rsi_14"] <= 78)
    ].sort_values(["score_total", "score_institutional"], ascending=False)

    oversold_eligible = signals[
        signals["is_liquid"]
        & (signals["history_sessions"] >= MIN_HISTORY_OVERSOLD)
        & (signals["score_oversold_bounce"] >= MIN_OVERSOLD_SCORE_FOR_RECOMMENDATION)
        & signals["is_oversold_bounce_trigger"]
    ].sort_values(["score_oversold_bounce", "score_institutional"], ascending=False)

    rank_in_group = {}
    recommendation_group = {}
    for rank, index in enumerate(trend_eligible.head(top_trend).index, start=1):
        recommendation_group[index] = "TREND"
        rank_in_group[index] = rank
    for rank, index in enumerate(oversold_eligible.head(TOP_OVERSOLD_COUNT).index, start=1):
        if index not in recommendation_group:
            recommendation_group[index] = "OVERSOLD_BOUNCE"
            rank_in_group[index] = rank

    signals["recommendation_group"] = signals.index.map(recommendation_group)
    signals["rank_in_group"] = signals.index.map(rank_in_group)
    signals["is_recommended"] = signals["recommendation_group"].notna()
    return signals.sort_values(["score_total", "score_institutional"], ascending=False).reset_index(drop=True)


# ---------------------------------------------------------------------------
# Supabase read and write
# ---------------------------------------------------------------------------



@contextmanager
def connect():
    """Yield a Supabase REST client from SUPABASE_URL and SUPABASE_SERVICE_KEY."""
    if create_client is None:
        raise RuntimeError("supabase is not installed. Run: pip install supabase")
    url = os.getenv("SUPABASE_URL")
    service_key = os.getenv("SUPABASE_SERVICE_KEY")
    if not url or not service_key:
        raise RuntimeError(
            "SUPABASE_URL and SUPABASE_SERVICE_KEY environment variables are missing."
        )
    if not url.startswith(("https://", "http://")):
        raise RuntimeError(
            "SUPABASE_URL must be the project URL, for example "
            "https://PROJECT_REF.supabase.co"
        )
    yield create_client(url, service_key)


def _latest_trade_date(client, table_name: str, requested_date: date | None):
    query = client.table(table_name).select("trade_date")
    if requested_date is not None:
        query = query.lte("trade_date", requested_date.isoformat())
    response = query.order("trade_date", desc=True).limit(1).execute()
    if not response.data:
        return None
    return pd.Timestamp(response.data[0]["trade_date"])


def fetch_data(client, requested_date: date | None, lookback_days: int):
    target = _latest_trade_date(client, "bist_daily", requested_date)
    if target is None:
        raise RuntimeError("No data found in public.bist_daily for the requested date.")

    start_date = target - pd.Timedelta(days=lookback_days)
    columns = ",".join(SOURCE_COLUMNS)
    rows = []
    page_size = 1000  # PostgREST returns at most 1000 rows per request by default.
    offset = 0
    while True:
        response = (
            client.table("bist_daily")
            .select(columns)
            .gte("trade_date", start_date.date().isoformat())
            .lte("trade_date", target.date().isoformat())
            .order("trade_date")
            .order("instrument_series_code")
            .range(offset, offset + page_size - 1)
            .execute()
        )
        batch = response.data or []
        rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return target, pd.DataFrame(rows)



# Column types in public.bist_daily_scores_meta. Values are converted to these
# types before upsert, because pandas often turns integer columns such as
# rank_in_group into floats (1.0), which Postgres rejects for integer
# columns with error 22P02.
SIGNAL_INTEGER_COLUMNS = {
    "rank_overall",
    "rank_in_group",
    "rank_institutional",
    "rank_oversold",
    "history_sessions",
    "close_above_vwap_days_10",
}
SIGNAL_BOOLEAN_COLUMNS = {
    "is_recommended",
    "is_liquid",
    "weekly_aligned",
    "is_breakout",
    "is_oversold_bounce_trigger",
}
SIGNAL_TEXT_COLUMNS = {
    "ticker",
    "instrument_series_code",
    "signal_type",
    "recommendation_group",
    "reasons",
    "risk_flags",
}
SIGNAL_NUMERIC_COLUMNS = (
    set(SIGNAL_COLUMNS)
    - SIGNAL_INTEGER_COLUMNS
    - SIGNAL_BOOLEAN_COLUMNS
    - SIGNAL_TEXT_COLUMNS
    - {"trade_date"}
)


def _is_missing(value) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _to_float(value) -> float:
    if isinstance(value, (np.bool_, bool)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace(" ", "")
        if "," in text and "." in text:
            text = text.replace(".", "").replace(",", ".")
        elif "," in text:
            text = text.replace(",", ".")
        value = text
    return float(value)


def clean_value(value, column: str | None = None):
    """
    Convert a value to the type of its signal table column.

    Integer columns receive real integers, so 1.0 becomes 1 instead of
    causing a 22P02 error. A numeric value that cannot be converted at
    all is accepted as zero. Missing values stay None.
    """
    if column in SIGNAL_INTEGER_COLUMNS:
        if _is_missing(value) or value == "":
            return None
        try:
            number = _to_float(value)
        except (TypeError, ValueError):
            return 0
        if math.isnan(number) or math.isinf(number):
            return 0
        return int(round(number))

    if column in SIGNAL_NUMERIC_COLUMNS:
        if _is_missing(value) or value == "":
            return None
        try:
            number = _to_float(value)
        except (TypeError, ValueError):
            return 0.0
        return None if math.isnan(number) or math.isinf(number) else number

    if column in SIGNAL_BOOLEAN_COLUMNS:
        if _is_missing(value) or value == "":
            return False if column == "is_recommended" else None
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("true", "t", "1", "yes", "evet"):
                return True
            return False
        return bool(value)

    if column == "trade_date" and isinstance(value, pd.Timestamp):
        return value.date().isoformat()
    if _is_missing(value):
        return None
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return None if math.isnan(float(value)) or math.isinf(float(value)) else float(value)
    return value


def _is_numeric_syntax_error(exc: Exception) -> bool:
    code = str(getattr(exc, "code", "") or "")
    message = str(exc).lower()
    return code == "22P02" or "22p02" in message or "invalid input syntax" in message


def _zero_numeric_values(record: dict) -> dict:
    zeroed = dict(record)
    for column in SIGNAL_INTEGER_COLUMNS:
        if zeroed.get(column) is not None:
            zeroed[column] = 0
    for column in SIGNAL_NUMERIC_COLUMNS:
        if zeroed.get(column) is not None:
            zeroed[column] = 0.0
    return zeroed


def _upsert_signal_rows(client, rows: list[dict]) -> None:
    client.table(TARGET_TABLE).upsert(
        rows,
        on_conflict="trade_date,ticker",
    ).execute()


def write_signals(client, signals: pd.DataFrame) -> None:
    updated_at = datetime.now(timezone.utc).isoformat()
    rows = []
    for _, row in signals.iterrows():
        record = {}
        for column in SIGNAL_COLUMNS:
            value = clean_value(row[column], column)
            if isinstance(value, date):
                value = value.isoformat()
            record[column] = value
        record["updated_at"] = updated_at
        rows.append(record)

    try:
        for start in range(0, len(rows), 500):
            batch = rows[start:start + 500]
            try:
                _upsert_signal_rows(client, batch)
            except Exception as exc:
                if not _is_numeric_syntax_error(exc):
                    raise
                # A numeric value still does not fit its column. Retry row
                # by row so only the failing rows are affected, and accept
                # their numeric values as zero.
                print("Uyarı: 22P02 sayısal değer hatası alındı, satırlar tek tek deneniyor.")
                for record in batch:
                    try:
                        _upsert_signal_rows(client, [record])
                    except Exception as row_exc:
                        if not _is_numeric_syntax_error(row_exc):
                            raise
                        print(
                            f"Uyarı: {record.get('ticker')} satırında sayısal "
                            "alanlar sıfırlanarak tekrar yazılıyor."
                        )
                        _upsert_signal_rows(client, [_zero_numeric_values(record)])
    except Exception as exc:
        message = str(exc).lower()
        if TARGET_TABLE in message and (
            "does not exist" in message
            or "could not find" in message
            or "pgrst205" in message
        ):
            raise RuntimeError(
                f"public.{TARGET_TABLE} table does not exist or is not "
                "visible to the Supabase API. Run bist_daily_signal_create.sql "
                "in Supabase SQL Editor first."
            ) from exc
        raise


def cleanup_old_scores(
    client,
    target_date: date,
    retention_days: int = RETENTION_DAYS,
) -> int:
    """
    Delete score rows older than the last retention_days calendar days.

    target_date itself is included in the retained window. For example,
    with target_date=2026-12-28 and retention_days=30, rows before
    2026-11-29 are deleted and 2026-11-29 to 2026-12-28 are kept.
    Returns the number of deleted rows.
    """
    if retention_days <= 0:
        return 0
    if isinstance(target_date, pd.Timestamp):
        target_date = target_date.date()
    elif isinstance(target_date, datetime):
        target_date = target_date.date()

    cutoff_date = target_date - timedelta(days=retention_days - 1)
    count_response = (
        client.table(TARGET_TABLE)
        .select("ticker", count="exact")
        .lt("trade_date", cutoff_date.isoformat())
        .limit(1)
        .execute()
    )
    delete_response = (
        client.table(TARGET_TABLE)
        .delete()
        .lt("trade_date", cutoff_date.isoformat())
        .execute()
    )
    deleted_count = count_response.count
    if deleted_count is None:
        deleted_count = len(delete_response.data or [])
    return int(deleted_count)


def fetch_latest_recommendations(client, requested_date: date | None = None) -> pd.DataFrame:
    """
    Return stored recommendations for the latest signal date.

    This replaces any database view: the latest date is found from the
    table and rows are filtered and ordered in this query. If
    requested_date is given, the latest signal date on or before that
    date is used.
    """
    latest_date = _latest_trade_date(client, TARGET_TABLE, requested_date)
    if latest_date is None:
        return pd.DataFrame(columns=SIGNAL_COLUMNS)
    response = (
        client.table(TARGET_TABLE)
        .select(",".join(SIGNAL_COLUMNS))
        .eq("trade_date", latest_date.date().isoformat())
        .eq("is_recommended", True)
        .order("recommendation_group")
        .order("rank_in_group")
        .execute()
    )
    return pd.DataFrame(response.data or [], columns=SIGNAL_COLUMNS)


# ---------------------------------------------------------------------------
# Console output and main
# ---------------------------------------------------------------------------
def print_section(title: str, frame: pd.DataFrame, columns: list[str]) -> None:
    print(f"\n{title}")
    print("-" * len(title))
    if frame.empty:
        print("Sonuç yok.")
        return
    print(frame[columns].to_string(index=False))


def parse_args():
    parser = argparse.ArgumentParser(description="BIST daily technical scoring")
    parser.add_argument("--date", help="Analysis date, YYYY-MM-DD. Default: latest date in bist_daily")
    parser.add_argument("--top", type=int, default=int(os.getenv("TOP_TREND_COUNT", TOP_TREND_COUNT)))
    parser.add_argument("--lookback-days", type=int, default=LOOKBACK_CALENDAR_DAYS)
    parser.add_argument(
        "--min-avg-traded-value", type=float, default=MIN_AVG_TRADED_VALUE_20,
        help="Minimum 20 session average traded value in TL",
    )
    parser.add_argument("--dry-run", action="store_true", help="Do not write to Supabase")
    parser.add_argument(
        "--show-latest", action="store_true",
        help="Only print stored latest recommendations, without analysis or writing",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    requested_date = date.fromisoformat(args.date) if args.date else None

    with connect() as client:
        if args.show_latest:
            latest = fetch_latest_recommendations(client, requested_date)
            if latest.empty:
                print(f"No stored recommendation found in public.{TARGET_TABLE}.")
                return 1
            print(f"Latest recommendation date: {latest['trade_date'].iloc[0]}")
            print_section(
                "LATEST RECOMMENDATIONS",
                latest,
                ["recommendation_group", "rank_in_group", "ticker", "close_price",
                 "score_total", "score_institutional", "score_oversold_bounce",
                 "rsi_14", "signal_type"],
            )
            return 0

        target_date, raw_data = fetch_data(client, requested_date, args.lookback_days)
        print(f"Analysis date: {target_date.date()} | Raw rows: {len(raw_data):,}")
        data = prepare_data(raw_data)
        print(f"Clean rows: {len(data):,} | Tickers: {data['ticker'].nunique():,}")
        signals = build_signals(data, target_date, args.top, args.min_avg_traded_value)
        if signals.empty:
            print("No ticker could be scored. Check history length and target date.")
            return 1

        print(f"Scored tickers: {len(signals):,}")

        trend = signals[signals["recommendation_group"] == "TREND"].sort_values("rank_in_group")
        oversold = signals[signals["recommendation_group"] == "OVERSOLD_BOUNCE"].sort_values("rank_in_group")
        institutional = signals[signals["is_liquid"]].nlargest(15, "score_institutional")
        oversold_watch = signals[signals["is_liquid"]].nlargest(15, "score_oversold_bounce")

        print_section(
            "TREND RECOMMENDATIONS",
            trend,
            ["rank_in_group", "ticker", "close_price", "score_total", "score_trend",
             "score_institutional", "rsi_14", "return_60d_pct", "signal_type"],
        )
        print_section(
            "OVERSOLD BOUNCE RECOMMENDATIONS",
            oversold,
            ["rank_in_group", "ticker", "close_price", "score_oversold_bounce",
             "score_institutional", "rsi_14", "return_20d_pct", "volume_ratio_20"],
        )
        print_section(
            "HIGHEST INSTITUTIONAL ACCUMULATION PROXY",
            institutional,
            ["ticker", "close_price", "score_institutional", "score_total",
             "close_vs_vwap_pct", "avg_trade_size_ratio_20", "volume_ratio_20", "signal_type"],
        )
        print_section(
            "HIGHEST OVERSOLD BOUNCE SCORE",
            oversold_watch,
            ["ticker", "close_price", "score_oversold_bounce", "rsi_14",
             "return_20d_pct", "is_oversold_bounce_trigger", "signal_type"],
        )

        if args.dry_run:
            print("\nDry run: Supabase write and retention cleanup skipped.")
        else:
            write_signals(client, signals)
            print(f"\nWritten to public.{TARGET_TABLE}: {len(signals):,} rows")
            deleted_count = cleanup_old_scores(client, target_date.date())
            print(
                f"Eski kayıt temizliği: son {RETENTION_DAYS} günden eski "
                f"{deleted_count:,} satır silindi."
            )
            latest = fetch_latest_recommendations(client, target_date.date())
            print(f"Recommendations read back from table: {len(latest)} rows")
        print("\nTamamlandı.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
