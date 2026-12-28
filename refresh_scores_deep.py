import os
import sys
import json
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timedelta


def get_required_env(key: str) -> str:
    value = os.getenv(key)
    if not value:
        print(f"[HATA] Ortam değişkeni tanımlı değil: {key}")
        sys.exit(1)
    return value.strip()


SUPABASE_URL = get_required_env("SUPABASE_URL").rstrip("/")
SUPABASE_KEY = get_required_env("SUPABASE_SERVICE_KEY")

def cleanup_old_scores(keep_days: int = 30):
    """Son N günden eski skorları sil."""
    latest = supabase_request(
        "bist_daily_scores",
        params={"select": "trade_date", "order": "trade_date.desc", "limit": "1"},
    )
    if not latest:
        print("Temizlik: tabloda veri yok.")
        return

    max_date = latest[0]["trade_date"]
    cutoff = (
        datetime.strptime(max_date, "%Y-%m-%d") - timedelta(days=keep_days)
    ).strftime("%Y-%m-%d")

    print(f"Temizlik: {cutoff} öncesi skorlar siliniyor...")
    result = supabase_request(
        "bist_daily_scores",
        method="DELETE",
        params={"trade_date": f"lt.{cutoff}"},
    )
    print(f"Temizlik tamamlandı. (Kesim tarihi: {cutoff})")


def supabase_request(path: str, method: str = "GET", body=None, params=None):
    url = f"{SUPABASE_URL}/rest/v1/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=representation",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")
        print(f"[HATA] HTTP {e.code}: {e.reason}")
        print(f"[HATA] Yanıt: {body_text}")
        sys.exit(1)


def fetch_raw_data(days: int = 120):
    latest = supabase_request(
        "bist_daily",
        params={"select": "trade_date", "order": "trade_date.desc", "limit": "1"},
    )
    if not latest:
        print("[HATA] bist_daily tablosunda veri yok.")
        sys.exit(1)
    max_date = latest[0]["trade_date"]
    print(f"En son işlem günü: {max_date}")

    start_date = (
        datetime.strptime(max_date, "%Y-%m-%d") - timedelta(days=days)
    ).strftime("%Y-%m-%d")
    print(f"Başlangıç tarihi: {start_date}")

    all_rows = []
    offset = 0
    page_size = 1000
    while True:
        rows = supabase_request(
            "bist_daily",
            params={
                "select": "ticker,trade_date,closing_price,highest_price,lowest_price,"
                          "vwap,total_traded_value,total_traded_volume,"
                          "change_to_previous_closing_pct",
                "trade_date": f"gte.{start_date}",
                "order": "ticker.asc,trade_date.asc",
                "limit": str(page_size),
                "offset": str(offset),
            },
        )
        if not rows:
            break
        all_rows.extend(rows)
        if len(rows) < page_size:
            break
        offset += page_size
        if offset > 200000:
            break

    print(f"Toplam {len(all_rows)} satır çekildi.")
    return all_rows


def compute_indicators(rows):
    by_ticker = {}
    for r in rows:
        by_ticker.setdefault(r["ticker"], []).append(r)

    results = []
    for ticker, ticker_rows in by_ticker.items():
        ticker_rows.sort(key=lambda x: x["trade_date"])
        n = len(ticker_rows)
        if n < 20:
            continue

        closes = [float(r["closing_price"]) if r["closing_price"] else None for r in ticker_rows]
        highs = [float(r["highest_price"]) if r["highest_price"] else None for r in ticker_rows]
        lows = [float(r["lowest_price"]) if r["lowest_price"] else None for r in ticker_rows]
        vwaps = [float(r["vwap"]) if r["vwap"] else None for r in ticker_rows]
        values = [float(r["total_traded_value"]) if r["total_traded_value"] else None for r in ticker_rows]
        changes = [float(r["change_to_previous_closing_pct"]) if r["change_to_previous_closing_pct"] else None for r in ticker_rows]
        dates = [r["trade_date"] for r in ticker_rows]

        def sma(arr, end_idx, window):
            start = max(0, end_idx - window + 1)
            vals = [v for v in arr[start:end_idx + 1] if v is not None]
            return sum(vals) / len(vals) if vals else None

        daily = []
        for i in range(n):
            if closes[i] is None:
                continue
            sma12 = sma(closes, i, 12)
            sma26 = sma(closes, i, 26)
            sma20 = sma(closes, i, 20)
            sma50 = sma(closes, i, 50)

            if i >= 1:
                vals_prev = [v for v in values[max(0, i - 20):i] if v is not None]
                avg_value_20d = sum(vals_prev) / len(vals_prev) if vals_prev else None
            else:
                avg_value_20d = None

            if i >= 1:
                closes_prev = [c for c in closes[max(0, i - 5):i] if c is not None]
                avg_close_5d = sum(closes_prev) / len(closes_prev) if closes_prev else None
            else:
                avg_close_5d = None

            prev_close = closes[i - 1] if i > 0 and closes[i - 1] is not None else closes[i]
            tr = max(
                (highs[i] or closes[i]) - (lows[i] or closes[i]),
                abs((highs[i] or closes[i]) - prev_close),
                abs((lows[i] or closes[i]) - prev_close),
            ) if highs[i] is not None and lows[i] is not None else None

            gains = []
            losses = []
            for j in range(max(1, i - 13), i + 1):
                if closes[j] is None or closes[j - 1] is None:
                    continue
                diff = closes[j] - closes[j - 1]
                if diff > 0:
                    gains.append(diff)
                else:
                    losses.append(-diff)
            avg_gain = sum(gains) / len(gains) if gains else 0
            avg_loss = sum(losses) / len(losses) if losses else 0
            if avg_loss > 0:
                rsi = 100 - (100 / (1 + avg_gain / avg_loss))
            elif avg_gain > 0:
                rsi = 100
            else:
                rsi = 50

            macd_line = (sma12 - sma26) if (sma12 is not None and sma26 is not None) else None

            h = highs[i] or closes[i]
            l = lows[i] or closes[i]
            c = closes[i]
            pivot = (h + l + c) / 3.0
            direnc_1 = 2 * pivot - l
            direnc_2 = pivot + (h - l)
            destek_1 = 2 * pivot - h
            destek_2 = pivot - (h - l)

            if vwaps[i] and highs[i] is not None and lows[i] is not None and highs[i] > lows[i]:
                close_position = (c - lows[i]) / (highs[i] - lows[i])
            else:
                close_position = None

            close_vs_vwap = ((c - vwaps[i]) / vwaps[i] * 100) if vwaps[i] else None
            volume_ratio = (values[i] / avg_value_20d) if (values[i] and avg_value_20d) else None
            momentum_5d = ((c - avg_close_5d) / avg_close_5d * 100) if avg_close_5d else None

            daily.append({
                "date": dates[i],
                "close": c, "high": highs[i], "low": lows[i], "vwap": vwaps[i],
                "value": values[i], "change": changes[i],
                "sma12": sma12, "sma26": sma26, "sma20": sma20, "sma50": sma50,
                "rsi": rsi, "macd_line": macd_line,
                "pivot": pivot, "direnc_1": direnc_1, "direnc_2": direnc_2,
                "destek_1": destek_1, "destek_2": destek_2,
                "close_position": close_position,
                "close_vs_vwap": close_vs_vwap,
                "volume_ratio": volume_ratio,
                "momentum_5d": momentum_5d,
            })

        if not daily:
            continue

        macd_lines = [d["macd_line"] for d in daily]
        for i, d in enumerate(daily):
            window = [m for m in macd_lines[max(0, i - 8):i + 1] if m is not None]
            d["macd_signal"] = sum(window) / len(window) if window else None
            d["macd_hist"] = (d["macd_line"] - d["macd_signal"]) if (d["macd_line"] is not None and d["macd_signal"] is not None) else None

        # ADX (14) - son gün için
        last = daily[-1]
        trs = []
        plus_dms = []
        minus_dms = []
        for i in range(max(1, len(daily) - 14), len(daily)):
            prev_close = daily[i - 1]["close"]
            h = daily[i]["high"] or daily[i]["close"]
            l = daily[i]["low"] or daily[i]["close"]
            c = daily[i]["close"]
            tr_val = max(h - l, abs(h - prev_close), abs(l - prev_close))
            up = h - prev_close
            down = prev_close - l
            trs.append(tr_val)
            plus_dms.append(up if (up > down and up > 0) else 0)
            minus_dms.append(down if (down > up and down > 0) else 0)

        atr14 = sum(trs) / len(trs) if trs else 0
        plus_dm14 = sum(plus_dms) / len(plus_dms) if plus_dms else 0
        minus_dm14 = sum(minus_dms) / len(minus_dms) if minus_dms else 0
        plus_di = (plus_dm14 / atr14 * 100) if atr14 > 0 else 0
        minus_di = (minus_dm14 / atr14 * 100) if atr14 > 0 else 0
        dx = (abs(plus_di - minus_di) / (plus_di + minus_di) * 100) if (plus_di + minus_di) > 0 else 0
        adx14 = dx

        # Haftalık trend onayı: son 5 günlük ortalama kapanış, son 20 günlük ortalamanın üzerinde mi?
        weekly_trend_ok = None
        if len(daily) >= 20:
            last5 = [d["close"] for d in daily[-5:] if d["close"] is not None]
            last20 = [d["close"] for d in daily[-20:] if d["close"] is not None]
            if last5 and last20:
                weekly_trend_ok = (sum(last5) / len(last5)) > (sum(last20) / len(last20))

        def clamp(v, lo, hi):
            return max(lo, min(hi, v)) if v is not None else 0

        # Sinyal çakışması: hacim genişlemesi + VWAP üzerinde birlikte
        volume_expansion = (last["volume_ratio"] or 0) > 1.5
        above_vwap = (last["close_vs_vwap"] or 0) > 1.0
        signal_confluence = volume_expansion and above_vwap

        # Temel skor
        base_score = (
            clamp((last["close_vs_vwap"] or 0) * 2.5, 0, 20)
            + clamp((last["close_position"] or 0) * 15, 0, 15)
            + clamp(((last["volume_ratio"] or 0) - 1) * 40, 0, 20)
            + clamp((last["momentum_5d"] or 0) * 2, 0, 10)
            + (10 if (last["change"] is not None and 0 <= last["change"] <= 5) else
               5 if (last["change"] is not None and -2 <= last["change"] < 0) else 0)
            + (10 if (last["sma20"] and last["close"] > last["sma20"]) else 0)
            + (5 if (last["sma20"] and last["sma50"] and last["sma20"] > last["sma50"]) else 0)
            + (5 if (last["rsi"] is not None and 50 <= last["rsi"] <= 70) else
               2 if (last["rsi"] is not None and 40 <= last["rsi"] < 50) else 0)
            + (5 if (last["macd_hist"] is not None and last["macd_hist"] > 0) else 0)
            + (5 if (adx14 and adx14 > 20) else 0)
        )

        # Çoklu zaman dilimi onayı: haftalık trend yukarıysa +5, aşağıysa -5
        if weekly_trend_ok is True:
            base_score += 5
        elif weekly_trend_ok is False:
            base_score -= 5

        # Sinyal çakışması: hacim + VWAP birlikte +5
        if signal_confluence:
            base_score += 5

        # Aşırı alım filtresi: RSI > 70 ise puan düşür
        overbought = last["rsi"] is not None and last["rsi"] > 70
        if overbought:
            base_score -= 10

        # Hacim-fiyat sapması: fiyat zirve yaparken hacim düşüyorsa veya RSI zirve yapamıyorsa
        divergence = None
        if len(daily) >= 20:
            recent_high = max((d["high"] or d["close"]) for d in daily[-10:] if d["close"] is not None)
            prev_high = max((d["high"] or d["close"]) for d in daily[-20:-10] if d["close"] is not None)
            recent_vol = [d["value"] for d in daily[-5:] if d["value"] is not None]
            prev_vol = [d["value"] for d in daily[-10:-5] if d["value"] is not None]
            recent_rsi = [d["rsi"] for d in daily[-5:] if d["rsi"] is not None]
            prev_rsi = [d["rsi"] for d in daily[-10:-5] if d["rsi"] is not None]

            price_new_high = recent_high >= prev_high
            vol_lower = (sum(recent_vol) / len(recent_vol)) < (sum(prev_vol) / len(prev_vol)) if recent_vol and prev_vol else False
            rsi_lower = (sum(recent_rsi) / len(recent_rsi)) < (sum(prev_rsi) / len(prev_rsi)) if recent_rsi and prev_rsi else False

            if price_new_high and vol_lower:
                divergence = "HACİM SAPMASI"
            elif price_new_high and rsi_lower:
                divergence = "RSI SAPMASI"

        score = base_score

        # 20 günlük ortalama buy_score
        recent_scores = []
        for idx in range(max(0, len(daily) - 20), len(daily)):
            d = daily[idx]
            s = (
                clamp((d["close_vs_vwap"] or 0) * 2.5, 0, 20)
                + clamp((d["close_position"] or 0) * 15, 0, 15)
                + clamp(((d["volume_ratio"] or 0) - 1) * 40, 0, 20)
                + clamp((d["momentum_5d"] or 0) * 2, 0, 10)
                + (10 if (d["change"] is not None and 0 <= d["change"] <= 5) else
                   5 if (d["change"] is not None and -2 <= d["change"] < 0) else 0)
                + (10 if (d["sma20"] and d["close"] > d["sma20"]) else 0)
                + (5 if (d["sma20"] and d["sma50"] and d["sma20"] > d["sma50"]) else 0)
                + (5 if (d["rsi"] is not None and 50 <= d["rsi"] <= 70) else
                   2 if (d["rsi"] is not None and 40 <= d["rsi"] < 50) else 0)
                + (5 if (d["macd_hist"] is not None and d["macd_hist"] > 0) else 0)
                + (5 if (adx14 and adx14 > 20) else 0)
            )
            recent_scores.append(s)

        buy_score_20d_avg = sum(recent_scores) / len(recent_scores) if recent_scores else score
        buy_score_5d_avg = sum(recent_scores[-5:]) / len(recent_scores[-5:]) if recent_scores[-5:] else score

        # Sinyal etiketi: aşırı alım ise özel etiket
        if overbought:
            signal = "AŞIRI ALIM"
        elif buy_score_20d_avg >= 70:
            signal = "GÜÇLÜ ALIM SİNYALİ"
        elif buy_score_20d_avg >= 50:
            signal = "ALIM SİNYALİ"
        elif buy_score_20d_avg >= 30:
            signal = "NÖTR"
        else:
            signal = "ZAYIF"

        results.append({
            "ticker": ticker,
            "trade_date": last["date"],
            "closing_price": last["close"],
            "vwap": last["vwap"],
            "highest_price": last["high"],
            "lowest_price": last["low"],
            "change_to_previous_closing_pct": last["change"],
            "total_traded_value": last["value"],
            "volume_ratio": round(last["volume_ratio"], 2) if last["volume_ratio"] is not None else None,
            "close_vs_vwap_pct": round(last["close_vs_vwap"], 2) if last["close_vs_vwap"] is not None else None,
            "close_position_in_range": round(last["close_position"], 3) if last["close_position"] is not None else None,
            "momentum_5d_pct": round(last["momentum_5d"], 2) if last["momentum_5d"] is not None else None,
            "ema20": round(last["sma20"], 2) if last["sma20"] is not None else None,
            "ema50": round(last["sma50"], 2) if last["sma50"] is not None else None,
            "rsi_14": round(last["rsi"], 1) if last["rsi"] is not None else None,
            "macd_line": round(last["macd_line"], 3) if last["macd_line"] is not None else None,
            "macd_signal": round(last["macd_signal"], 3) if last["macd_signal"] is not None else None,
            "macd_hist": round(last["macd_hist"], 3) if last["macd_hist"] is not None else None,
            "adx_14": round(adx14, 1) if adx14 is not None else None,
            "plus_di": round(plus_di, 1),
            "minus_di": round(minus_di, 1),
            "pivot": round(last["pivot"], 2),
            "direnc_1": round(last["direnc_1"], 2),
            "direnc_2": round(last["direnc_2"], 2),
            "destek_1": round(last["destek_1"], 2),
            "destek_2": round(last["destek_2"], 2),
            "buy_score": round(score, 1),
            "buy_score_20d_avg": round(buy_score_20d_avg, 1),
            "buy_score_5d_avg": round(buy_score_5d_avg, 1),
            "signal_label": signal,
            "overbought_warning": "AŞIRI ALIM" if overbought else None,
            "trend_warning": "YATAY PİYASA" if (adx14 is not None and adx14 < 20) else None,
            "divergence_warning": divergence,
        })

    return results


def upsert_scores(rows):
    if not rows:
        print("Yazılacak satır yok.")
        return
    batch_size = 250
    total_written = 0
    total_batches = (len(rows) + batch_size - 1) // batch_size

    for i in range(0, len(rows), batch_size):
        batch = rows[i:i + batch_size]
        batch_no = i // batch_size + 1
        print(f"  Batch {batch_no}/{total_batches} yazılıyor ({len(batch)} satır)...")

        result = supabase_request(
            "bist_daily_scores",
            method="POST",
            body=batch,
        )

        if result is None:
            print(f"  [UYARI] Batch {batch_no}: yanıt gövdesi boş")
        else:
            written = len(result) if isinstance(result, list) else 1
            total_written += written
            print(f"  Batch {batch_no}/{total_batches}: {written} satır yazıldı.")

    print(f"Toplam yazılan satır: {total_written} / {len(rows)}")


def main():
    print("Veriler çekiliyor...")
    raw = fetch_raw_data(days=120)

    print("Göstergeler hesaplanıyor...")
    scores = compute_indicators(raw)
    print(f"{len(scores)} hisse için skor hesaplandı.")

    print("Tabloya yazılıyor...")
    upsert_scores(scores)

    print("Eski skorlar temizleniyor...")
    cleanup_old_scores(keep_days=30)
    
    print("Tamamlandı.")


if __name__ == "__main__":
    main()
