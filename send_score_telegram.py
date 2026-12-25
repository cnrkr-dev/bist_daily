import os
import sys
import json
import urllib.request
import urllib.parse
import urllib.error


def get_required_env(key: str) -> str:
    value = os.getenv(key)
    if not value:
        print(f"[HATA] Ortam değişkeni tanımlı değil: {key}")
        sys.exit(1)
    return value.strip()


SUPABASE_URL = get_required_env("SUPABASE_URL").rstrip("/")
SUPABASE_KEY = get_required_env("SUPABASE_SERVICE_KEY")
TELEGRAM_TOKEN = get_required_env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = get_required_env("TELEGRAM_CHAT_ID")


def supabase_request(path: str, method: str = "GET", body=None, params=None):
    """Supabase REST API'ye genel istek."""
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
            "Prefer": "return=representation",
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

def fetch_latest_date():
    """bist_daily_scores tablosundaki en son trade_date'i bul."""
    result = supabase_request(
        "bist_daily_scores",
        method="GET",
        params={
            "select": "trade_date",
            "order": "trade_date.desc",
            "limit": "1",
        },
    )
    if not result:
        print("[HATA] bist_daily_scores tablosunda veri yok.")
        sys.exit(1)
    return result[0]["trade_date"]

def fetch_candidates(limit: int = 10):
    """En son işlem gününe ait en yüksek puanlı N hisseyi çek."""
    latest_date = fetch_latest_date()
    print(f"En son skor tarihi: {latest_date}")
    
    """bist_daily_scores tablosundan en iyi N kaydı çek."""
    return supabase_request(
        "bist_daily_scores",
        method="GET",
        params={
            "select": "*",
            "trade_date": f"eq.{latest_date}",
            "order": "buy_score_20d_avg.desc",
            "limit": str(limit),
        },
    )


def fmt(value, digits=2):
    if value is None:
        return "-"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def build_message(rows):
    if not rows:
        return "📊 <b>BIST Günlük Alım Sinyalleri</b>\n\nBugün için uygun sinyal bulunamadı."

    lines = []
    lines.append("📊 <b>BIST Günlük Alım Sinyalleri</b>")
    lines.append(f"📅 Tarih: <code>{rows[0].get('trade_date', '-')}</code>")
    lines.append(f"🔢 Toplam: <b>{len(rows)}</b> hisse")
    lines.append("")

    for i, r in enumerate(rows, 1):
        signal = r.get("signal_label", "-")
        emoji = {
            "GÜÇLÜ ALIM SİNYALİ": "🟢",
            "ALIM SİNYALİ": "🟡",
            "NÖTR": "⚪",
            "ZAYIF": "🔴",
        }.get(signal, "⚪")

        lines.append(f"{emoji} <b>{i}. {r.get('ticker', '-')}</b>")
        lines.append(
            f"   💰 Kapanış: <code>{fmt(r.get('closing_price'))}</code> | "
            f"VWAP: <code>{fmt(r.get('vwap'))}</code>"
        )
        lines.append(
            f"   📈 Puan: <b>{fmt(r.get('buy_score_20d_avg'), 1)}</b> "
            f"(5g: {fmt(r.get('buy_score_5d_avg'), 1)}) — {signal}"
        )
        lines.append(
            f"   📊 RSI: <code>{fmt(r.get('rsi_14'), 1)}</code> | "
            f"MACD: <code>{fmt(r.get('macd_hist'), 3)}</code> | "
            f"ADX: <code>{fmt(r.get('adx_14'), 1)}</code>"
        )
        lines.append(
            f"   🔄 EMA20: <code>{fmt(r.get('ema20'))}</code> | "
            f"EMA50: <code>{fmt(r.get('ema50'))}</code>"
        )
        lines.append(
            f"   🎯 Direnç: <code>{fmt(r.get('direnc_1'))}</code> / "
            f"<code>{fmt(r.get('direnc_2'))}</code>"
        )
        lines.append(
            f"   🛡️ Destek: <code>{fmt(r.get('destek_1'))}</code> / "
            f"<code>{fmt(r.get('destek_2'))}</code>"
        )

        warnings = []
        if r.get("overbought_warning"):
            warnings.append("⚠️ Aşırı alım")
        if r.get("trend_warning"):
            warnings.append("⚠️ Yatay piyasa")
        if warnings:
            lines.append(f"   {' | '.join(warnings)}")

        lines.append("")

    lines.append("<i>Bu mesaj otomatik oluşturulmuştur, yatırım tavsiyesi değildir.</i>")
    return "\n".join(lines)


def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    if len(text) > 4000:
        text = text[:3990] + "\n…<i>(kısaltıldı)</i>"
    data = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read().decode())
            if not result.get("ok"):
                print(f"[HATA] Telegram: {result}")
                sys.exit(1)
            print("Telegram mesajı gönderildi.")
    except urllib.error.HTTPError as e:
        print(f"[HATA] Telegram HTTP {e.code}: {e.read().decode(errors='replace')}")
        sys.exit(1)


def main():

    print("Adaylar çekiliyor...")
    rows = fetch_candidates(limit=10)
    print(f"{len(rows)} kayıt alındı.")

    message = build_message(rows)
    send_telegram(message)
    print("Tamamlandı.")


if __name__ == "__main__":
    main()
