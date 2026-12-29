"""
BIST Daily Stock Scoring & Institutional Flow Analyzer
------------------------------------------------------
Reads daily OHLCV, VWAP, closing session, short-sale, midpoint, and trade-report
data from Supabase (`public.bist_daily`), computes:
  1. Institutional Buying Score (VWAP, closing auction, ticket size, block/midpoint, short squeeze)
  2. Technical Indicator Score (EMA20/50, MACD, RSI14, MFI14, Bollinger Bands, RVOL)
  3. Oversold Rebound Score (oversold RSI/BB/drawdown + intraday VWAP/wick reversal confirmation)
and upserts the daily results into `public.bist_daily_scores_gemini`.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from supabase import Client, create_client

load_dotenv()

SELECT_COLUMNS = ",".join([
    "trade_date",
    "instrument_series_code",
    "ticker",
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
    "short_sale_vwap",
    "traded_value_of_short_sale_trades",
    "trade_report_vwap",
    "trade_report_traded_value",
    "midpoint_traded_value",
])


def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        raise RuntimeError(
            "SUPABASE_URL and SUPABASE_SERVICE_KEY environment variables must be set."
        )
    return create_client(url, key)


def resolve_target_date(supabase: Client, explicit_date: str | None) -> date:
    if explicit_date:
        return datetime.strptime(explicit_date.strip(), "%Y-%m-%d").date()

    res = (
        supabase.table("bist_daily")
        .select("trade_date")
        .like("instrument_series_code", "%.E")
        .order("trade_date", desc=True)
        .limit(1)
        .execute()
    )
    if not res.data:
        raise RuntimeError("No equity (.E) rows found in public.bist_daily.")
    return datetime.strptime(res.data[0]["trade_date"], "%Y-%m-%d").date()


def fetch_historical_data(
    supabase: Client,
    target_date: date,
    lookback_days: int = 140,
    bist100_only: bool = False,
) -> pd.DataFrame:
    start_date = target_date - timedelta(days=lookback_days)
    all_rows: list[dict[str, Any]] = []
    page_size = 1000
    offset = 0

    while True:
        query = (
            supabase.table("bist_daily")
            .select(SELECT_COLUMNS)
            .like("instrument_series_code", "%.E")
            .gte("trade_date", start_date.isoformat())
            .lte("trade_date", target_date.isoformat())
            .order("trade_date", desc=False)
            .order("instrument_series_code", desc=False)
            .range(offset, offset + page_size - 1)
        )
        if bist100_only:
            query = query.eq("bist_100_index", 1)

        res = query.execute()
        rows = res.data or []
        all_rows.extend(rows)
        if len(rows) < page_size:
            break
        offset += page_size

    if not all_rows:
        raise RuntimeError(
            f"No rows returned from bist_daily between {start_date} and {target_date}."
        )

    df = pd.DataFrame(all_rows)
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.date

    numeric_cols = [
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
        "short_sale_vwap",
        "traded_value_of_short_sale_trades",
        "trade_report_vwap",
        "trade_report_traded_value",
        "midpoint_traded_value",
    ]
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    return df


def compute_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.where(avg_loss != 0, 100.0)


def compute_mfi(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    volume: pd.Series,
    period: int = 14,
) -> pd.Series:
    typical_price = (high + low + close) / 3.0
    raw_money_flow = typical_price * volume
    tp_diff = typical_price.diff()
    pos_flow = raw_money_flow.where(tp_diff > 0, 0.0)
    neg_flow = raw_money_flow.where(tp_diff < 0, 0.0)
    pos_sum = pos_flow.rolling(period, min_periods=period).sum()
    neg_sum = neg_flow.rolling(period, min_periods=period).sum()
    mfi = 100.0 - (100.0 / (1.0 + (pos_sum / neg_sum.replace(0.0, np.nan))))
    return mfi.where(neg_sum != 0, 100.0)


def compute_atr_pct(
    high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14
) -> pd.Series:
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = tr.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    return (atr / close.replace(0.0, np.nan)) * 100.0


def safe_float(val: Any, digits: int = 4) -> float | None:
    if val is None or pd.isna(val) or np.isinf(val):
        return None
    return round(float(val), digits)


def score_stock(
    group: pd.DataFrame, target_date: date, min_traded_value: float
) -> dict[str, Any] | None:
    g = group.sort_values("trade_date").reset_index(drop=True)
    last = g.iloc[-1]

    if last["trade_date"] != target_date:
        return None

    close = last.get("closing_price")
    vwap = last.get("vwap")
    traded_value = last.get("total_traded_value") or 0.0
    traded_volume = last.get("total_traded_volume") or 0.0

    if (
        pd.isna(close)
        or close <= 0
        or pd.isna(traded_value)
        or traded_value < min_traded_value
        or traded_volume <= 0
    ):
        return None

    # Fill missing OHLC with closing_price safely
    open_p = last.get("opening_price") if pd.notna(last.get("opening_price")) else close
    high_p = last.get("highest_price") if pd.notna(last.get("highest_price")) else close
    low_p = last.get("lowest_price") if pd.notna(last.get("lowest_price")) else close
    prev_close = (
        last.get("previous_last_price")
        if pd.notna(last.get("previous_last_price"))
        else (g.iloc[-2]["closing_price"] if len(g) >= 2 else close)
    )

    change_pct = last.get("change_to_previous_closing_pct")
    if pd.isna(change_pct) and prev_close and prev_close > 0:
        change_pct = ((close - prev_close) / prev_close) * 100.0

    # Series for technical indicators
    closes = g["closing_price"].ffill()
    highs = g["highest_price"].fillna(closes)
    lows = g["lowest_price"].fillna(closes)
    volumes = g["total_traded_volume"].fillna(0.0)
    values = g["total_traded_value"].fillna(0.0)
    contracts = g["total_number_of_contracts"].replace(0.0, np.nan)

    # Technical indicators
    ema20_s = closes.ewm(span=20, adjust=False).mean()
    ema50_s = closes.ewm(span=50, adjust=False).mean()
    sma20_s = closes.rolling(20, min_periods=10).mean()
    std20_s = closes.rolling(20, min_periods=10).std()
    bb_upper_s = sma20_s + 2.0 * std20_s
    bb_lower_s = sma20_s - 2.0 * std20_s

    ema12 = closes.ewm(span=12, adjust=False).mean()
    ema26 = closes.ewm(span=26, adjust=False).mean()
    macd_s = ema12 - ema26
    macd_signal_s = macd_s.ewm(span=9, adjust=False).mean()
    macd_hist_s = macd_s - macd_signal_s

    rsi_s = compute_rsi(closes, 14)
    mfi_s = compute_mfi(highs, lows, closes, volumes, 14)
    atr_pct_s = compute_atr_pct(highs, lows, closes, 14)

    vol_sma20 = volumes.rolling(20, min_periods=5).mean()
    avg_contract_val_s = values / contracts
    avg_contract_sma20 = avg_contract_val_s.rolling(20, min_periods=5).mean()

    ema20 = ema20_s.iloc[-1]
    ema50 = ema50_s.iloc[-1]
    bb_upper = bb_upper_s.iloc[-1]
    bb_lower = bb_lower_s.iloc[-1]
    bb_width = bb_upper - bb_lower if pd.notna(bb_upper) and pd.notna(bb_lower) else np.nan
    bb_pct_b = (
        (close - bb_lower) / bb_width
        if pd.notna(bb_width) and bb_width > 0
        else np.nan
    )

    macd = macd_s.iloc[-1]
    macd_sig = macd_signal_s.iloc[-1]
    macd_hist = macd_hist_s.iloc[-1]
    prev_macd = macd_s.iloc[-2] if len(g) >= 2 else np.nan
    prev_macd_sig = macd_signal_s.iloc[-2] if len(g) >= 2 else np.nan
    prev_macd_hist = macd_hist_s.iloc[-2] if len(g) >= 2 else np.nan

    rsi_14 = rsi_s.iloc[-1]
    prev_rsi_14 = rsi_s.iloc[-2] if len(g) >= 2 else np.nan
    mfi_14 = mfi_s.iloc[-1]
    prev_mfi_14 = mfi_s.iloc[-2] if len(g) >= 2 else np.nan
    atr_14_pct = atr_pct_s.iloc[-1]

    rvol_20d = (
        traded_volume / vol_sma20.iloc[-1]
        if pd.notna(vol_sma20.iloc[-1]) and vol_sma20.iloc[-1] > 0
        else 1.0
    )
    avg_contract_val = avg_contract_val_s.iloc[-1]
    avg_contract_ratio = (
        avg_contract_val / avg_contract_sma20.iloc[-1]
        if pd.notna(avg_contract_val)
        and pd.notna(avg_contract_sma20.iloc[-1])
        and avg_contract_sma20.iloc[-1] > 0
        else 1.0
    )

    dist_ema20_pct = ((close - ema20) / ema20) * 100.0 if ema20 > 0 else 0.0
    return_5d_pct = (
        ((close - closes.iloc[-6]) / closes.iloc[-6]) * 100.0
        if len(g) >= 6 and closes.iloc[-6] > 0
        else 0.0
    )
    high_20d = highs.tail(20).max()
    low_20d = lows.tail(20).min()
    high_60d = highs.tail(60).max()
    low_60d = lows.tail(60).min()
    drawdown_20d_pct = ((close - high_20d) / high_20d) * 100.0 if high_20d > 0 else 0.0

    # Support & Resistance levels:
    # Combines Classic Pivots, EMAs, Bollinger, 20d/60d swings,
    # 5-bar Fractal Swing High/Low, Volume Profile (POC/HVN), and Fibonacci Retracements.
    pivot = (high_p + low_p + close) / 3.0
    pivot_r1 = 2.0 * pivot - low_p
    pivot_s1 = 2.0 * pivot - high_p
    pivot_r2 = pivot + (high_p - low_p)
    pivot_s2 = pivot - (high_p - low_p)

    # 1) Local 5-bar Fractal Swing Highs & Lows (last 60 days)
    swing_highs: list[float] = []
    swing_lows: list[float] = []
    h_win = highs.tail(60).to_numpy()
    l_win = lows.tail(60).to_numpy()
    if len(h_win) >= 5:
        for idx in range(2, len(h_win) - 2):
            if h_win[idx] >= max(h_win[idx - 2 : idx + 3]):
                swing_highs.append(float(h_win[idx]))
            if l_win[idx] <= min(l_win[idx - 2 : idx + 3]):
                swing_lows.append(float(l_win[idx]))

    # 2) Volume Profile (POC & top HVN) over last 60 days using VWAP & volume
    vp_levels: list[float] = []
    tail60 = g.tail(60)
    if pd.notna(high_60d) and pd.notna(low_60d) and high_60d > low_60d:
        n_bins = 20
        bin_edges = np.linspace(float(low_60d), float(high_60d), n_bins + 1)
        bin_vols = np.zeros(n_bins, dtype=float)
        tp_series = tail60["vwap"].fillna(
            (highs.tail(60) + lows.tail(60) + closes.tail(60)) / 3.0
        )
        for p_val, v_val in zip(tp_series.to_numpy(), volumes.tail(60).to_numpy()):
            if pd.notna(p_val) and pd.notna(v_val) and v_val > 0:
                b_idx = int(np.clip(np.searchsorted(bin_edges, float(p_val), side="right") - 1, 0, n_bins - 1))
                bin_vols[b_idx] += float(v_val)
        top_bins = np.argsort(bin_vols)[::-1][:2]
        for b_idx in top_bins:
            if bin_vols[b_idx] > 0:
                vp_levels.append(float((bin_edges[b_idx] + bin_edges[b_idx + 1]) / 2.0))

    # 3) Fibonacci Retracement levels (60-day range)
    fib_levels: list[float] = []
    if pd.notna(high_60d) and pd.notna(low_60d) and high_60d > low_60d:
        fib_span = float(high_60d - low_60d)
        for ratio in (0.236, 0.382, 0.500, 0.618, 0.786):
            fib_levels.append(float(low_60d) + fib_span * ratio)

    raw_supports = [
        pivot_s1,
        pivot_s2,
        ema20,
        ema50,
        bb_lower,
        low_20d,
        low_60d,
        *swing_lows,
        *vp_levels,
        *fib_levels,
    ]
    support_candidates = sorted(
        {
            float(v)
            for v in raw_supports
            if pd.notna(v) and 0 < float(v) < close * 0.995
        },
        reverse=True,
    )
    support_1 = support_candidates[0] if len(support_candidates) >= 1 else max(0.01, pivot_s1)
    support_2_list = [v for v in support_candidates if v < support_1 * 0.99]
    support_2 = (
        support_2_list[0]
        if support_2_list
        else max(0.01, min(pivot_s2, support_1 * 0.97))
    )

    raw_resistances = [
        pivot_r1,
        pivot_r2,
        bb_upper,
        high_20d,
        high_60d,
        *swing_highs,
        *vp_levels,
        *fib_levels,
    ]
    resistance_candidates = sorted(
        {
            float(v)
            for v in raw_resistances
            if pd.notna(v) and float(v) > close * 1.005
        }
    )
    resistance_1 = resistance_candidates[0] if len(resistance_candidates) >= 1 else pivot_r1
    resistance_2_list = [v for v in resistance_candidates if v > resistance_1 * 1.01]
    resistance_2 = (
        resistance_2_list[0]
        if resistance_2_list
        else max(pivot_r2, resistance_1 * 1.03)
    )

    # ---------------------------------------------------------
    # 1. INSTITUTIONAL BUYING SCORE (VWAP & Flow, 0 - 100)
    # ---------------------------------------------------------
    inst_score = 0.0
    signals: list[str] = []

    close_vs_vwap_pct = (
        ((close - vwap) / vwap) * 100.0 if pd.notna(vwap) and vwap > 0 else None
    )
    vwap_vs_open_pct = (
        ((vwap - open_p) / open_p) * 100.0
        if pd.notna(vwap) and open_p > 0
        else None
    )

    if close_vs_vwap_pct is not None:
        if 0.3 <= close_vs_vwap_pct <= 4.5:
            inst_score += 25.0
            signals.append("Kapanış VWAP Üstü Güçlü")
        elif close_vs_vwap_pct > 0:
            inst_score += 15.0
            signals.append("Kapanış VWAP Üstü")
        elif close_vs_vwap_pct > 4.5:
            inst_score += 18.0

    if vwap_vs_open_pct is not None and pd.notna(vwap) and prev_close:
        if vwap > open_p and vwap > prev_close:
            inst_score += 15.0
            signals.append("Gün İçi VWAP Yükselişi")
        elif vwap > open_p or vwap > prev_close:
            inst_score += 8.0

    if close_vs_vwap_pct is not None and close_vs_vwap_pct >= -0.2:
        if avg_contract_ratio >= 1.5:
            inst_score += 20.0
            signals.append("Yüksek Kurumsal Emir Büyüklüğü")
        elif avg_contract_ratio >= 1.2:
            inst_score += 12.0

        if rvol_20d >= 2.0:
            inst_score += 15.0
            signals.append("Yüksek Hacim Artışı (2x+)")
        elif rvol_20d >= 1.4:
            inst_score += 10.0
            signals.append("Hacim Artışı")
        elif rvol_20d >= 1.1:
            inst_score += 5.0

    closing_sess_val = last.get("traded_value_at_closing_session") or 0.0
    closing_sess_price = last.get("closing_session_price")
    closing_sess_share = (closing_sess_val / traded_value) * 100.0 if traded_value > 0 else 0.0
    if (
        closing_sess_share >= 7.0
        and pd.notna(vwap)
        and pd.notna(closing_sess_price)
        and closing_sess_price >= vwap
    ):
        inst_score += 10.0
        signals.append("Kapanış Seansı Kurumsal Alım")

    midpoint_val = last.get("midpoint_traded_value") or 0.0
    trade_rep_val = last.get("trade_report_traded_value") or 0.0
    block_trade_flag = bool(midpoint_val > 0 or trade_rep_val > 0)
    if block_trade_flag and (close_vs_vwap_pct is None or close_vs_vwap_pct >= -0.2):
        inst_score += 10.0
        signals.append("Blok/Midpoint İşlem")

    short_val = last.get("traded_value_of_short_sale_trades") or 0.0
    short_vwap = last.get("short_sale_vwap")
    short_squeeze_flag = bool(
        short_val > 0 and pd.notna(short_vwap) and close > short_vwap
    )
    if short_squeeze_flag:
        inst_score += 5.0
        signals.append("Açığa Satış Üstü Kapanış")

    rem_bid = last.get("remaining_bid") or 0.0
    rem_ask = last.get("remaining_ask") or 0.0
    if rem_bid > rem_ask and rem_bid > 0:
        inst_score += 5.0

    inst_score = min(100.0, inst_score)

    # ---------------------------------------------------------
    # 2. TECHNICAL SCORE (Trend & Momentum, 0 - 100)
    # ---------------------------------------------------------
    tech_score = 0.0
    if len(g) >= 20:
        if close > ema20 > ema50:
            tech_score += 25.0
            signals.append("EMA20 > EMA50 Yükseliş Trendi")
        elif close > ema20:
            tech_score += 15.0
        elif ema20 > ema50:
            tech_score += 10.0

        if pd.notna(macd) and pd.notna(macd_sig):
            if (
                pd.notna(prev_macd)
                and pd.notna(prev_macd_sig)
                and macd > macd_sig
                and prev_macd <= prev_macd_sig
            ):
                tech_score += 25.0
                signals.append("MACD Al Kesişimi")
            elif macd > macd_sig and pd.notna(prev_macd_hist) and macd_hist > prev_macd_hist:
                tech_score += 18.0
                signals.append("MACD Pozitif Momentum")
            elif pd.notna(prev_macd_hist) and macd_hist > prev_macd_hist:
                tech_score += 10.0

        if pd.notna(rsi_14):
            if 50.0 <= rsi_14 <= 68.0:
                tech_score += 20.0
            elif 40.0 <= rsi_14 < 50.0 and pd.notna(prev_rsi_14) and rsi_14 > prev_rsi_14:
                tech_score += 12.0
            elif 68.0 < rsi_14 <= 75.0:
                tech_score += 10.0
            elif rsi_14 > 75.0:
                tech_score += 3.0

        if pd.notna(mfi_14):
            if 50.0 <= mfi_14 <= 75.0 and pd.notna(prev_mfi_14) and mfi_14 > prev_mfi_14:
                tech_score += 15.0
                signals.append("MFI Para Girişi")
            elif pd.notna(prev_mfi_14) and mfi_14 > prev_mfi_14:
                tech_score += 8.0

        if pd.notna(bb_pct_b):
            if 0.55 <= bb_pct_b <= 0.95:
                tech_score += 15.0
            elif bb_pct_b > 0.95 and rvol_20d >= 1.5:
                tech_score += 12.0
                signals.append("Bollinger Üst Bant Kırılımı")

    tech_score = min(100.0, tech_score)

    # ---------------------------------------------------------
    # 3. OVERSOLD REBOUND SCORE (Aşırı Satım & Tepki, 0 - 100)
    # ---------------------------------------------------------
    rebound_score = 0.0
    if len(g) >= 15:
        if pd.notna(rsi_14):
            if rsi_14 <= 25.0:
                rebound_score += 30.0
                signals.append("Aşırı Satım RSI (<=25)")
            elif rsi_14 <= 30.0:
                rebound_score += 24.0
                signals.append("Aşırı Satım RSI (<=30)")
            elif rsi_14 <= 35.0:
                rebound_score += 16.0
            elif rsi_14 <= 42.0 and pd.notna(prev_rsi_14) and rsi_14 > prev_rsi_14:
                rebound_score += 10.0

        if pd.notna(bb_pct_b):
            if bb_pct_b <= 0.05:
                rebound_score += 15.0
                signals.append("Bollinger Alt Bant Teması")
            elif bb_pct_b <= 0.20:
                rebound_score += 10.0

        if dist_ema20_pct <= -10.0:
            rebound_score += 10.0
        elif dist_ema20_pct <= -6.0:
            rebound_score += 6.0

        if drawdown_20d_pct <= -15.0 or return_5d_pct <= -8.0:
            rebound_score += 15.0
        elif drawdown_20d_pct <= -10.0 or return_5d_pct <= -5.0:
            rebound_score += 10.0

        # Reversal confirmation (only meaningful if stock is actually stretched)
        if rebound_score >= 25.0:
            confirm_pts = 0.0
            if close_vs_vwap_pct is not None and close_vs_vwap_pct > 0:
                confirm_pts += 12.0
                signals.append("Tepki: VWAP Üstü Kapanış")

            candle_range = high_p - low_p
            lower_wick_ratio = (
                (min(open_p, close) - low_p) / candle_range if candle_range > 0 else 0.0
            )
            if lower_wick_ratio >= 0.40:
                confirm_pts += 10.0
                signals.append("Tepki: Alt Fitil / Çekiç Formasyonu")

            if close > open_p or (pd.notna(prev_rsi_14) and rsi_14 > prev_rsi_14):
                confirm_pts += 8.0
                signals.append("Tepki: Alıcılı Dönüş")

            if rvol_20d >= 1.3 and close >= open_p:
                confirm_pts += 5.0

            rebound_score += min(30.0, confirm_pts)

    rebound_score = min(100.0, rebound_score)

    # ---------------------------------------------------------
    # 4. COMPOSITE SCORE & RECOMMENDATION
    # ---------------------------------------------------------
    total_score = round(
        0.40 * inst_score + 0.40 * tech_score + 0.20 * rebound_score, 2
    )

    if inst_score >= 65.0 and tech_score >= 65.0:
        recommendation = "GUCLU_AL"
        primary_signal = "KURUMSAL_ALIM"
    elif rebound_score >= 65.0 and (
        (close_vs_vwap_pct is not None and close_vs_vwap_pct >= -0.3)
        or (pd.notna(prev_rsi_14) and pd.notna(rsi_14) and rsi_14 > prev_rsi_14)
        or close > open_p
    ):
        recommendation = "TEPKI_ALIMI"
        primary_signal = "ASIRI_SATIM_TEPKI"
    elif total_score >= 60.0 or (inst_score >= 60.0 and tech_score >= 50.0):
        recommendation = "AL"
        primary_signal = (
            "KURUMSAL_ALIM" if inst_score >= tech_score else "TEKNIK_KIRILIM"
        )
    elif total_score >= 45.0 or rebound_score >= 50.0:
        recommendation = "IZLE"
        primary_signal = (
            "ASIRI_SATIM_TEPKI" if rebound_score >= 50.0 else "KARMA"
        )
    else:
        recommendation = "ZAYIF"
        primary_signal = "ZAYIF_GORUNUM"

    ticker = last.get("ticker")
    if not ticker or pd.isna(ticker):
        ticker = str(last["instrument_series_code"]).split(".")[0]

    return {
        "trade_date": target_date.isoformat(),
        "instrument_series_code": str(last["instrument_series_code"]),
        "ticker": str(ticker),
        "bist_100_index": int(last["bist_100_index"]) if pd.notna(last.get("bist_100_index")) else None,
        "bist_30_index": int(last["bist_30_index"]) if pd.notna(last.get("bist_30_index")) else None,
        "closing_price": safe_float(close, 4),
        "vwap": safe_float(vwap, 4),
        "change_pct": safe_float(change_pct, 2),
        "total_traded_value": safe_float(traded_value, 2),
        "total_traded_volume": safe_float(traded_volume, 2),
        "institutional_score": round(inst_score, 2),
        "technical_score": round(tech_score, 2),
        "oversold_rebound_score": round(rebound_score, 2),
        "total_score": total_score,
        "recommendation": recommendation,
        "primary_signal": primary_signal,
        "signals": signals[:6],
        "close_vs_vwap_pct": safe_float(close_vs_vwap_pct, 2),
        "vwap_vs_open_pct": safe_float(vwap_vs_open_pct, 2),
        "closing_session_share_pct": safe_float(closing_sess_share, 2),
        "avg_contract_value": safe_float(avg_contract_val, 2),
        "avg_contract_ratio_20d": safe_float(avg_contract_ratio, 2),
        "rvol_20d": safe_float(rvol_20d, 2),
        "short_squeeze_flag": short_squeeze_flag,
        "block_trade_flag": block_trade_flag,
        "rsi_14": safe_float(rsi_14, 2),
        "macd": safe_float(macd, 4),
        "macd_signal": safe_float(macd_sig, 4),
        "macd_hist": safe_float(macd_hist, 4),
        "ema_20": safe_float(ema20, 4),
        "ema_50": safe_float(ema50, 4),
        "bb_upper": safe_float(bb_upper, 4),
        "bb_lower": safe_float(bb_lower, 4),
        "bb_pct_b": safe_float(bb_pct_b, 3),
        "atr_14_pct": safe_float(atr_14_pct, 2),
        "mfi_14": safe_float(mfi_14, 2),
        "dist_ema20_pct": safe_float(dist_ema20_pct, 2),
        "return_5d_pct": safe_float(return_5d_pct, 2),
        "drawdown_20d_pct": safe_float(drawdown_20d_pct, 2),
        "support_1": safe_float(support_1, 2),
        "support_2": safe_float(support_2, 2),
        "resistance_1": safe_float(resistance_1, 2),
        "resistance_2": safe_float(resistance_2, 2),
        "updated_at": datetime.utcnow().isoformat() + "Z",
    }


def upsert_scores(supabase: Client, records: list[dict[str, Any]], batch_size: int = 200) -> int:
    total_written = 0
    for i in range(0, len(records), batch_size):
        batch = records[i : i + batch_size]
        supabase.table("bist_daily_scores_gemini").upsert(
            batch, on_conflict="trade_date,instrument_series_code"
        ).execute()
        total_written += len(batch)
    return total_written


def main() -> int:
    parser = argparse.ArgumentParser(description="Calculate daily BIST stock scores.")
    parser.add_argument("--date", default=os.environ.get("TARGET_DATE") or None, help="YYYY-MM-DD")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=int(os.environ.get("LOOKBACK_DAYS", "140")),
    )
    parser.add_argument(
        "--bist100-only",
        action="store_true",
        default=os.environ.get("BIST100_ONLY", "false").lower() == "true",
    )
    parser.add_argument(
        "--min-traded-value",
        type=float,
        default=float(os.environ.get("MIN_TRADED_VALUE", "5000000")),
    )
    parser.add_argument("--dry-run", action="store_true", help="Compute scores without writing to Supabase.")
    args = parser.parse_args()

    supabase = get_supabase_client()
    target_date = resolve_target_date(supabase, args.date)
    print(f"[INFO] Target trade_date: {target_date}")

    df = fetch_historical_data(
        supabase,
        target_date=target_date,
        lookback_days=args.lookback_days,
        bist100_only=args.bist100_only,
    )
    print(f"[INFO] Loaded {len(df)} historical equity rows across {df['instrument_series_code'].nunique()} stocks.")

    records: list[dict[str, Any]] = []
    for _, group in df.groupby("instrument_series_code", sort=False):
        scored = score_stock(group, target_date=target_date, min_traded_value=args.min_traded_value)
        if scored is not None:
            records.append(scored)

    records.sort(key=lambda r: r["total_score"], reverse=True)
    print(f"[INFO] Scored {len(records)} liquid stocks for {target_date}.")

    if not records:
        print("[WARN] No qualifying stocks found for target_date.")
        return 0

    if args.dry_run:
        print("[DRY-RUN] Top 5 by total_score:")
        for r in records[:5]:
            print(
                f"  {r['ticker']:6s} | Total={r['total_score']:5.1f} "
                f"(Inst={r['institutional_score']:5.1f}, Tech={r['technical_score']:5.1f}, "
                f"Rebound={r['oversold_rebound_score']:5.1f}) | {r['recommendation']}"
            )
        return 0

    written = upsert_scores(supabase, records)
    print(f"[SUCCESS] Upserted {written} rows into public.bist_daily_scores_gemini for {target_date}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
