import os
import sys
import json
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime

def get_env(key):
    v = os.getenv(key)
    if not v:
        print(f"Missing env: {key}")
        sys.exit(1)
    return v.strip()

SUPABASE_URL = get_env("SUPABASE_URL").rstrip("/")
SUPABASE_KEY = get_env("SUPABASE_SERVICE_KEY")
RESEND_KEY = get_env("RESEND_API_KEY")
EMAIL_TO = get_env("EMAIL_TO")

def supabase_get(path):
    url = f"{SUPABASE_URL}/rest/v1/{path}"
    req = urllib.request.Request(url, headers={
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
    })
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode())

def fmt(v, digits=2):
    if v is None:
        return "-"
    try:
        return f"{float(v):.{digits}f}"
    except (TypeError, ValueError):
        return str(v)

SIGNAL_COLORS = {
    "GÜÇLÜ ALIM SİNYALİ": "#16a34a",
    "ALIM SİNYALİ": "#ca8a04",
    "NÖTR": "#6b7280",
    "ZAYIF": "#dc2626",
}

SIGNAL_EMOJI = {
    "GÜÇLÜ ALIM SİNYALİ": "🟢",
    "ALIM SİNYALİ": "🟡",
    "NÖTR": "⚪",
    "ZAYIF": "🔴",
}

def build_html(date, rows, summary):
    """Zengin HTML e-posta gövdesi oluştur."""
    # Özet kartları
    cards = ""
    for label in ["GÜÇLÜ ALIM SİNYALİ", "ALIM SİNYALİ", "NÖTR", "ZAYIF"]:
        count = summary.get(label, 0)
        color = SIGNAL_COLORS[label]
        cards += f"""
        <td style="padding: 8px; text-align: center;">
          <div style="background: {color}15; border-left: 4px solid {color}; padding: 12px; border-radius: 6px;">
            <div style="font-size: 24px; font-weight: bold; color: {color};">{count}</div>
            <div style="font-size: 12px; color: #374151;">{SIGNAL_EMOJI[label]} {label}</div>
          </div>
        </td>
        """

    # En iyi 10 hisse satırları
    rows_html = ""
    for i, r in enumerate(rows[:10], 1):
        signal = r.get("signal_label", "-")
        color = SIGNAL_COLORS.get(signal, "#6b7280")
        emoji = SIGNAL_EMOJI.get(signal, "⚪")
        rows_html += f"""
        <tr>
          <td style="padding: 10px; border-bottom: 1px solid #e5e7eb; text-align: center;">{i}</td>
          <td style="padding: 10px; border-bottom: 1px solid #e5e7eb; font-weight: bold; font-size: 15px;">{r.get('ticker', '-')}</td>
          <td style="padding: 10px; border-bottom: 1px solid #e5e7eb; text-align: right;">{fmt(r.get('closing_price'))}</td>
          <td style="padding: 10px; border-bottom: 1px solid #e5e7eb; text-align: right;">{fmt(r.get('buy_score_20d_avg'), 1)}</td>
          <td style="padding: 10px; border-bottom: 1px solid #e5e7eb; text-align: right;">{fmt(r.get('buy_score_5d_avg'), 1)}</td>
          <td style="padding: 10px; border-bottom: 1px solid #e5e7eb; text-align: center; color: {color}; font-weight: bold;">{emoji} {signal}</td>
        </tr>
        """

    # Teknik detaylar (ilk 5 hisse için)
    details_html = ""
    for r in rows[:5]:
        signal = r.get("signal_label", "-")
        color = SIGNAL_COLORS.get(signal, "#6b7280")
        details_html += f"""
        <div style="background: #f9fafb; border-left: 4px solid {color}; padding: 12px; margin: 8px 0; border-radius: 4px;">
          <div style="font-weight: bold; font-size: 15px; margin-bottom: 4px;">{r.get('ticker', '-')} — <span style="color: {color};">{signal}</span></div>
          <div style="font-size: 13px; color: #374151; line-height: 1.6;">
            RSI: <b>{fmt(r.get('rsi_14'), 1)}</b> · ADX: <b>{fmt(r.get('adx_14'), 1)}</b> · MACD Hist: <b>{fmt(r.get('macd_hist'), 3)}</b><br>
            EMA20: <b>{fmt(r.get('ema20'))}</b> · EMA50: <b>{fmt(r.get('ema50'))}</b> · Hacim Oranı: <b>{fmt(r.get('volume_ratio'))}x</b><br>
            Destek: <b>{fmt(r.get('destek_1'))}</b> / <b>{fmt(r.get('destek_2'))}</b> · Direnç: <b>{fmt(r.get('direnc_1'))}</b> / <b>{fmt(r.get('direnc_2'))}</b>
          </div>
        </div>
        """

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8">
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
    </head>
    <body style="margin: 0; padding: 0; background: #f3f4f6; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;">
      <div style="max-width: 700px; margin: 0 auto; background: #ffffff; padding: 24px;">
        <div style="background: linear-gradient(135deg, #1e3a8a, #3b82f6); color: white; padding: 20px; border-radius: 8px; margin-bottom: 20px;">
          <h1 style="margin: 0; font-size: 22px;">📊 BIST Günlük Özet</h1>
          <div style="font-size: 14px; opacity: 0.9; margin-top: 4px;">{date}</div>
        </div>

        <h2 style="font-size: 16px; color: #1f2937; margin: 20px 0 10px;">Sinyal Dağılımı</h2>
        <table style="width: 100%; border-collapse: collapse;">
          <tr>{cards}</tr>
        </table>

        <h2 style="font-size: 16px; color: #1f2937; margin: 24px 0 10px;">🏆 En Yüksek Puanlı 10 Hisse</h2>
        <table style="width: 100%; border-collapse: collapse; font-size: 14px;">
          <thead>
            <tr style="background: #f3f4f6;">
              <th style="padding: 8px; text-align: center; border-bottom: 2px solid #d1d5db;">#</th>
              <th style="padding: 8px; text-align: left; border-bottom: 2px solid #d1d5db;">Hisse</th>
              <th style="padding: 8px; text-align: right; border-bottom: 2px solid #d1d5db;">Kapanış</th>
              <th style="padding: 8px; text-align: right; border-bottom: 2px solid #d1d5db;">20g Puan</th>
              <th style="padding: 8px; text-align: right; border-bottom: 2px solid #d1d5db;">5g Puan</th>
              <th style="padding: 8px; text-align: center; border-bottom: 2px solid #d1d5db;">Sinyal</th>
            </tr>
          </thead>
          <tbody>
            {rows_html}
          </tbody>
        </table>

        <h2 style="font-size: 16px; color: #1f2937; margin: 24px 0 10px;">🔍 Teknik Detaylar (İlk 5)</h2>
        {details_html}

        <div style="margin-top: 24px; padding: 12px; background: #fef3c7; border-left: 4px solid #f59e0b; border-radius: 4px; font-size: 12px; color: #92400e;">
          ⚠️ Bu rapor otomatik oluşturulmuştur, yatırım tavsiyesi değildir.
        </div>

        <div style="margin-top: 16px; font-size: 11px; color: #9ca3af; text-align: center;">
          Oluşturma zamanı: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}
        </div>
      </div>
    </body>
    </html>
    """
    return html

def send_email(subject, html):
    payload = json.dumps({
        "from": "BIST Bot <onboarding@resend.dev>",
        "to": [EMAIL_TO],
        "subject": subject,
        "html": html,
    }).encode()
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {RESEND_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "bist-bot/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            print("Email sent:", resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"[HATA] Resend HTTP {e.code}: {e.reason}")
        print(f"[HATA] Yanıt gövdesi: {body}")
        sys.exit(1)

def main():
    latest = supabase_get("bist_daily_scores?select=trade_date&order=trade_date.desc&limit=1")
    if not latest:
        print("No data")
        sys.exit(1)
    date = latest[0]["trade_date"]

    rows = supabase_get(
        f"bist_daily_scores?trade_date=eq.{date}&select=*&order=buy_score_20d_avg.desc&limit=10"
    )

    all_rows = supabase_get(
        f"bist_daily_scores?trade_date=eq.{date}&select=signal_label"
    )
    summary = {}
    for r in all_rows:
        label = r.get("signal_label")
        if label:
            summary[label] = summary.get(label, 0) + 1

    html = build_html(date, rows, summary)
    send_email(f"📊 BIST Günlük Özet — {date}", html)

if __name__ == "__main__":
    main()
