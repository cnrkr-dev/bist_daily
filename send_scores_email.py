import os
import sys
import json
import urllib.request
import urllib.parse
import urllib.error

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
        f"bist_daily_scores?trade_date=eq.{date}&select=ticker,signal_label,buy_score_20d_avg,closing_price&order=buy_score_20d_avg.desc&limit=20"
    )

    html = f"<h2>BIST Günlük Özet — {date}</h2><ul>"
    for r in rows:
        html += f"<li><b>{r['ticker']}</b> — Puan: {r.get('buy_score_20d_avg','-')} | {r.get('signal_label','-')} | Kapanış: {r.get('closing_price','-')}</li>"
    html += "</ul>"

    send_email(f"BIST Günlük Özet — {date}", html)

if __name__ == "__main__":
    main()
