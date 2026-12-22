"""
BIST Daily Recommendation Sender - Supabase -> Telegram / Email / WhatsApp
===========================================================================
What it does:
  1. Queries bist_daily (+ English enrichment tables if present) in Supabase Postgres
  2. Computes the same style score used in Streamlit v3 (trend, RS, RSI, ATR,
     support/resistance, POC, weekly alignment, liquidity)
  3. Builds a Top 10 list and sends it to every configured channel:
       - Telegram Bot API        (free, recommended)
       - Resend email API        (free tier)
       - CallMeBot WhatsApp      (free, personal use only, send to yourself)
  4. Logs each send in bist_notification_log (English table/columns)
     so a re-run on the same trade_date does not send duplicates.

Required environment variables (GitHub Secrets / local .env):
  SUPABASE_DB_URL       Supabase pooler connection string (see notes below)
  TELEGRAM_BOT_TOKEN    from @BotFather
  TELEGRAM_CHAT_ID      your chat id
Optional:
  RESEND_API_KEY, EMAIL_FROM, EMAIL_TO
  CALLMEBOT_PHONE, CALLMEBOT_APIKEY
  FORCE_SEND=1          ignore duplicate log and stale-date check
  SKIP_IF_NOT_TODAY=1   exit if latest trade_date is not today (holiday guard)

IMPORTANT - Supabase connection:
  Use the *pooler* URI from Supabase Dashboard > Connect > Transaction pooler
  (host looks like aws-0-...pooler.supabase.com, port 6543).
  The direct db.<ref>.supabase.co host is IPv6-oriented and often unreachable
  from GitHub Actions runners.

Install:
  pip install pandas numpy psycopg2-binary requests
Run:
  python bist_daily_sender.py
"""

import hashlib
import html
import os
import sys
from datetime import date

import numpy as np
import pandas as pd
import requests

# ---------------------------------------------------------------- settings
SUPABASE_DB_URL = os.getenv("SUPABASE_DB_URL", "")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
EMAIL_FROM = os.getenv("EMAIL_FROM", "onboarding@resend.dev")
EMAIL_TO = os.getenv("EMAIL_TO", "")
CALLMEBOT_PHONE = os.getenv("CALLMEBOT_PHONE", "")
CALLMEBOT_APIKEY = os.getenv("CALLMEBOT_APIKEY", "")
FORCE_SEND = os.getenv("FORCE_SEND", "") == "1"
SKIP_IF_NOT_TODAY = os.getenv("SKIP_IF_NOT_TODAY", "1") == "1"
TOP_N = int(os.getenv("TOP_N", "10"))


# ---------------------------------------------------------------- indicators
def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, 0.000001)
    return (100 - (100 / (1 + rs))).fillna(50)


def volume_profile_poc(g: pd.DataFrame, period: int = 60, bins: int = 20):
    """Return (poc, vah, val) using daily close-price bins, same as v3 app."""
    if len(g) < 20:
        return None
    recent = g.tail(period)
    lo = float(recent["lowest_price"].min())
    hi = float(recent["highest_price"].max())
    if hi <= lo:
        return None
    edges = np.linspace(lo, hi, bins + 1)
    centers = (edges[:-1] + edges[1:]) / 2
    volumes = np.zeros(bins)
    for _, r in recent.iterrows():
        idx = int(np.searchsorted(edges, float(r["closing_price"])) - 1)
        idx = max(0, min(bins - 1, idx))
        vol = float(r["total_traded_volume"]) if pd.notna(r.get("total_traded_volume")) else 0
        if vol == 0 and pd.notna(r.get("total_traded_value")) and float(r["closing_price"]) > 0:
            vol = float(r["total_traded_value"]) / float(r["closing_price"])
        volumes[idx] += vol
    total = volumes.sum()
    if total == 0:
        return None
    poc = float(centers[int(np.argmax(volumes))])
    order = np.argsort(volumes)[::-1]
    picked, acc = [], 0.0
    for idx in order:
        acc += volumes[idx]
        picked.append(idx)
        if acc >= total * 0.70:
            break
    return poc, float(centers[max(picked)]), float(centers[min(picked)])


def weekly_sma50(g: pd.DataFrame):
    if len(g) < 60:
        return None, 50.0
    gg = g.copy()
    gg["trade_date"] = pd.to_datetime(gg["trade_date"])
    weekly = (
        gg.set_index("trade_date")
        .sort_index()
        .resample("W-FRI")["closing_price"]
        .last()
        .dropna()
    )
    if len(weekly) < 10:
        return None, 50.0
    return float(weekly.tail(50).mean()), float(rsi(weekly, 14).iloc[-1])


# ---------------------------------------------------------------- data + scoring
def load_from_supabase():
    import psycopg2

    if not SUPABASE_DB_URL:
        sys.exit("SUPABASE_DB_URL is missing. Add it as a GitHub Secret / env var.")
    conn = psycopg2.connect(SUPABASE_DB_URL)
    query = """
        SELECT trade_date, instrument_series_code,
               opening_price, lowest_price, highest_price, closing_price,
               total_traded_value, total_traded_volume, bist_100_index
        FROM bist_daily
        WHERE instrument_group = 'EQT'
          AND closing_price > 0
          AND trade_date >= (SELECT MAX(trade_date) FROM bist_daily) - INTERVAL '450 days'
        ORDER BY instrument_series_code, trade_date
    """
    df = pd.read_sql(query, conn)
    return conn, df


def build_recommendations(df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    df = df.copy()
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    df = df.sort_values(["instrument_series_code", "trade_date"])
    latest_date = df["trade_date"].max()

    bist = df.groupby("trade_date")["bist_100_index"].first().sort_index().dropna()
    bist_last = float(bist.iloc[-1]) if len(bist) else 0
    bist_3m = (bist.iloc[-1] / bist.iloc[-64] - 1) * 100 if len(bist) > 63 else 0

    rows = []
    for code, g in df.groupby("instrument_series_code"):
        if len(g) < 60:
            continue
        g = g.reset_index(drop=True)
        close = g["closing_price"]
        price = float(close.iloc[-1])
        if (latest_date - g["trade_date"].iloc[-1]).days > 5:
            continue

        def ret(days):
            return (price / close.iloc[-days - 1] - 1) * 100 if len(close) > days and close.iloc[-days - 1] else 0

        ret_3m, ret_6m = ret(63), ret(126)
        rs_3m = ret_3m - bist_3m
        sma50 = float(close.tail(50).mean())
        sma200 = float(close.tail(200).mean()) if len(close) >= 200 else 0
        rsi_value = float(rsi(close, 14).iloc[-1])

        prev = close.shift(1)
        true_range = pd.concat(
            [g["highest_price"] - g["lowest_price"],
             (g["highest_price"] - prev).abs(),
             (g["lowest_price"] - prev).abs()], axis=1).max(axis=1)
        atr_pct = float(true_range.tail(14).mean() / price * 100) if price else 0

        high20 = float(g["highest_price"].tail(20).max())
        low20 = float(g["lowest_price"].tail(20).min())
        resistance_dist = (high20 / price - 1) * 100
        support_dist = (low20 / price - 1) * 100

        vp = volume_profile_poc(g)
        poc, vah, val = vp if vp else (price, price, price)
        w_sma50, w_rsi = weekly_sma50(g)
        weekly_up = bool(w_sma50 and price > w_sma50)
        aligned = (price > sma50) == weekly_up

        avg_value_20 = float(g["total_traded_value"].tail(20).mean())
        avg_value_50 = float(g["total_traded_value"].tail(50).mean())
        volume_ratio = float(g["total_traded_value"].tail(10).mean() / avg_value_50) if avg_value_50 else 0

        score = 0
        if price > sma50: score += 10
        if sma200 and sma50 > sma200: score += 10
        if sma200 and price > sma200: score += 10
        if rs_3m > 0: score += 10
        if ret_3m > 0: score += 5
        if 40 <= rsi_value <= 70: score += 10
        if atr_pct < 4: score += 10
        if avg_value_20 >= 50_000_000: score += 15
        elif avg_value_20 >= 20_000_000: score += 10
        elif avg_value_20 >= 5_000_000: score += 5
        if price > sma50 and weekly_up: score += 10
        elif not aligned: score -= 5
        if price > poc and val <= price <= vah: score += 5

        breakout = 0 <= resistance_dist < 5 and volume_ratio > 1.1 and 50 <= rsi_value <= 75

        rows.append({
            "symbol": str(code).replace(".E", ""),
            "price": round(price, 2),
            "ret_3m": round(ret_3m, 1),
            "rs_3m": round(rs_3m, 1),
            "rsi": round(rsi_value, 1),
            "weekly_rsi": round(w_rsi, 1),
            "atr_pct": round(atr_pct, 2),
            "support": round(low20, 2),
            "support_dist": round(support_dist, 1),
            "resistance": round(high20, 2),
            "resistance_dist": round(resistance_dist, 1),
            "poc": round(poc, 2),
            "poc_above": price > poc,
            "weekly_up": weekly_up,
            "aligned": aligned,
            "avg_value_20": int(avg_value_20),
            "volume_ratio": round(volume_ratio, 2),
            "score": score,
            "breakout": breakout,
        })

    result = pd.DataFrame(rows).sort_values("score", ascending=False)
    meta = {"latest_date": latest_date, "bist_last": bist_last, "bist_3m": float(bist_3m)}
    return result, meta


def filtered_top(result: pd.DataFrame) -> pd.DataFrame:
    liquid = result[
        (result["avg_value_20"] >= 5_000_000)
        & (result["atr_pct"] <= 6)
        & (result["rsi"].between(30, 80))
    ]
    return liquid.head(TOP_N)


# ---------------------------------------------------------------- messages
def format_text(top: pd.DataFrame, result: pd.DataFrame, meta: dict, short: bool = False) -> str:
    d = meta["latest_date"].strftime("%d.%m.%Y")
    lines = [
        f"📊 BIST Günlük Tarama - {d}",
        f"BIST100: {meta['bist_last']:,.0f} | 3A %{meta['bist_3m']:.1f}",
        "",
        f"🏆 En güçlü {min(TOP_N, len(top))} hisse (skor sırası)",
    ]
    shown = top.head(5) if short else top
    for i, (_, r) in enumerate(shown.iterrows(), 1):
        align = "Uyumlu ✅" if r["aligned"] else "Uyumsuz ⚠️"
        poc_txt = "POC üstü 🟢" if r["poc_above"] else "POC altı 🔴"
        lines.append(
            f"{i}. {r['symbol']} {r['price']:.2f} TL | Skor {int(r['score'])} | "
            f"3A %{r['ret_3m']:.1f} RS %{r['rs_3m']:.1f} | RSI {r['rsi']:.0f}/{r['weekly_rsi']:.0f}H"
        )
        if not short:
            lines.append(
                f"   Destek {r['support']:.2f} (%{r['support_dist']:.1f}) | "
                f"Direnç {r['resistance']:.2f} (%{r['resistance_dist']:.1f}) | "
                f"POC {r['poc']:.2f} {poc_txt} | {align}"
            )
    breakouts = result[result["breakout"]].head(8)
    lines += ["", "🚀 Kırılım adayları: " + (", ".join(breakouts["symbol"]) if len(breakouts) else "yok")]
    lines += ["", "Yatırım tavsiyesi değildir. KAP ve temel veriyi kontrol et."]
    return "\n".join(lines)


def format_html(top: pd.DataFrame, meta: dict) -> str:
    d = meta["latest_date"].strftime("%d.%m.%Y")
    rows = ""
    for _, r in top.iterrows():
        rows += (
            f"<tr><td><b>{html.escape(r['symbol'])}</b></td><td>{r['price']:.2f}</td>"
            f"<td>{int(r['score'])}</td><td>%{r['ret_3m']:.1f}</td><td>{r['rsi']:.0f}</td>"
            f"<td>{r['support']:.2f}</td><td>{r['resistance']:.2f}</td><td>{r['poc']:.2f}</td>"
            f"<td>{'Uyumlu' if r['aligned'] else 'Uyumsuz'}</td></tr>"
        )
    return f"""
    <h2>BIST Günlük Tarama - {d}</h2>
    <p>BIST100: {meta['bist_last']:,.0f} | 3A %{meta['bist_3m']:.1f}</p>
    <table border="1" cellspacing="0" cellpadding="6">
      <tr><th>Sembol</th><th>Fiyat</th><th>Skor</th><th>3A</th><th>RSI</th>
          <th>Destek</th><th>Direnç</th><th>POC</th><th>Uyum</th></tr>
      {rows}
    </table>
    <p>Yatırım tavsiyesi değildir.</p>
    """


# ---------------------------------------------------------------- senders
def send_telegram(text: str) -> bool:
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        print("Telegram skipped: token/chat_id missing")
        return False
    # Telegram limit is 4096 chars per message
    for start in range(0, len(text), 3900):
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text[start:start + 3900],
                  "disable_web_page_preview": True},
            timeout=30,
        )
        resp.raise_for_status()
    print("Telegram sent")
    return True


def send_email(subject: str, text: str, html_body: str) -> bool:
    if not (RESEND_API_KEY and EMAIL_TO):
        print("Email skipped: RESEND_API_KEY/EMAIL_TO missing")
        return False
    resp = requests.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {RESEND_API_KEY}"},
        json={"from": EMAIL_FROM, "to": [x.strip() for x in EMAIL_TO.split(",")],
              "subject": subject, "text": text, "html": html_body},
        timeout=30,
    )
    resp.raise_for_status()
    print("Email sent via Resend")
    return True


def send_whatsapp_callmebot(short_text: str) -> bool:
    """Free, personal use only: sends to your own number via CallMeBot."""
    if not (CALLMEBOT_PHONE and CALLMEBOT_APIKEY):
        print("WhatsApp skipped: CALLMEBOT_PHONE/APIKEY missing")
        return False
    resp = requests.get(
        "https://api.callmebot.com/whatsapp.php",
        params={"phone": CALLMEBOT_PHONE, "text": short_text, "apikey": CALLMEBOT_APIKEY},
        timeout=30,
    )
    resp.raise_for_status()
    print("WhatsApp sent via CallMeBot")
    return True


# ---------------------------------------------------------------- duplicate guard
def ensure_log_table(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bist_notification_log (
                id BIGSERIAL PRIMARY KEY,
                trade_date DATE NOT NULL,
                channel VARCHAR(30) NOT NULL,
                status VARCHAR(20) NOT NULL,
                message_hash VARCHAR(64),
                sent_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE (trade_date, channel)
            )
        """)
    conn.commit()


def already_sent(conn, trade_date, channel: str) -> bool:
    if FORCE_SEND:
        return False
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM bist_notification_log WHERE trade_date=%s AND channel=%s AND status='sent'",
            (trade_date, channel),
        )
        return cur.fetchone() is not None


def log_sent(conn, trade_date, channel: str, text: str):
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO bist_notification_log (trade_date, channel, status, message_hash)
            VALUES (%s, %s, 'sent', %s)
            ON CONFLICT (trade_date, channel)
            DO UPDATE SET status='sent', message_hash=EXCLUDED.message_hash, sent_at=NOW()
        """, (trade_date, channel, digest))
    conn.commit()


# ---------------------------------------------------------------- main
def main():
    conn, df = load_from_supabase()
    try:
        ensure_log_table(conn)
        result, meta = build_recommendations(df)
        latest = meta["latest_date"].date()
        print(f"Latest trade_date in Supabase: {latest} | scanned: {len(result)}")

        if SKIP_IF_NOT_TODAY and not FORCE_SEND and latest != date.today():
            print("Latest data is not from today (holiday or data not loaded yet). "
                  "Skipping send. Set FORCE_SEND=1 to test.")
            return

        top = filtered_top(result)
        text = format_text(top, result, meta)
        short_text = format_text(top, result, meta, short=True)
        subject = f"BIST Günlük Tarama - {meta['latest_date'].strftime('%d.%m.%Y')}"
        print("\n" + text + "\n")

        channels = [
            ("telegram", lambda: send_telegram(text)),
            ("email", lambda: send_email(subject, text, format_html(top, meta))),
            ("whatsapp", lambda: send_whatsapp_callmebot(short_text)),
        ]
        for channel, sender in channels:
            if already_sent(conn, latest, channel):
                print(f"{channel} skipped: already sent for {latest}")
                continue
            try:
                if sender():
                    log_sent(conn, latest, channel, text)
            except Exception as exc:
                print(f"{channel} FAILED: {exc}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
