import os
import sys
import json
import urllib.request
import urllib.parse
from datetime import datetime


def get_required_env(key: str) -> str:
    value = os.getenv(key)
    if not value:
        print(f"[HATA] Ortam değişkeni tanımlı değil: {key}")
        sys.exit(1)
    return value.strip()


SUPABASE_URL = get_required_env("SUPABASE_URL").rstrip("/")
SUPABASE_KEY = get_required_env("SUPABASE_KEY")
TELEGRAM_TOKEN = get_required_env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = get_required_env("TELEGRAM_CHAT_ID")


def fetch_candidates(limit: int = 10):
    """v_daily_buy_candidates görünümünden ilk N kaydı çek."""
    url = f"{SUPABASE_URL}/rest/v1/v_daily_buy_candidates_v3"
    params = {
        "select": "*",
        "order": "buy_score_20d_avg.desc",
        "limit": str(limit),
    }
    full_url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        full_url,
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        # Gerçek hata gövdesini yazdır (401/403/42501 ayrımı için kritik)
        body = e.read().decode(errors="replace")
        print(f"[HATA] Supabase HTTP {e.code}: {e.reason}")
        print(f"[HATA] Yanıt gövdesi: {body}")
        print(f"[HATA] İstek URL: {full_url}")
        sys.exit(1)
    except urllib.error.URLError as e:
        print(f"[HATA] Bağlantı hatası: {e.reason}")
        sys.exit(1)


def fmt(value, digits=2):
    """None güvenli sayı formatlama."""
    if value is None:
        return "-"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def build_message(rows):
    """Telegram mesajı oluştur."""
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
    """Telegram'a mesaj gönder."""
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    # Telegram mesaj limiti 4096 karakter; güvenlik için 4000'de kes
    if len(text) > 4000:
        text = text[:3990] + "\n…<i>(kısaltıldı)</i>"

    data = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(req) as resp:
        result = json.loads(resp.read().decode())
        if not result.get("ok"):
            print(f"[HATA] Telegram yanıtı: {result}")
            sys.exit(1)
        print("Telegram mesajı gönderildi.")


def main():
    print("Supabase'den veriler çekiliyor...")
    rows = fetch_candidates(limit=10)
    print(f"{len(rows)} kayıt alındı.")

    message = build_message(rows)
    print("Mesaj oluşturuldu, Telegram'a gönderiliyor...")
    send_telegram(message)
    print("Tamamlandı.")


if __name__ == "__main__":
    main()
