import os
import sys
import json
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone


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
    "AŞIRI ALIM": "#f97316",
}

SIGNAL_EMOJI = {
    "GÜÇLÜ ALIM SİNYALİ": "🟢",
    "ALIM SİNYALİ": "🟡",
    "NÖTR": "⚪",
    "ZAYIF": "🔴",
    "AŞIRI ALIM": "🟠",
}


def change_html(change):
    if change is None:
        return "<span style='color:#6b7280;'>-</span>"
    try:
        v = float(change)
    except (TypeError, ValueError):
        return "<span style='color:#6b7280;'>-</span>"
    color = "#16a34a" if v > 0 else ("#dc2626" if v < 0 else "#6b7280")
    sign = "+" if v > 0 else ""
    return f"<span style='color:{color};font-weight:bold;'>{sign}{v:.2f}%</span>"


def detect_rebound_candidates(rows):
    """
    Aşırı düşen ve tepki verme potansiyeli olan hisseleri tespit et.
    rows: bist_daily_scores tablosundan gelen tüm satırlar (select=*)
    """
    candidates = []
    for r in rows:
        score = 0
        reasons = []

        momentum = r.get("momentum_5d_pct")
        rsi = r.get("rsi_14")
        close_pos = r.get("close_position_in_range")
        volume = r.get("volume_ratio")
        closing = r.get("closing_price")
        destek1 = r.get("destek_1")
        change = r.get("change_to_previous_closing_pct")

        # 1) Aşırı düşüş: son 5 günde %10+ düşüş
        if momentum is not None and momentum < -10:
            score += 3
            reasons.append(f"5g düşüş: {momentum:.1f}%")
        elif momentum is not None and momentum < -5:
            score += 1
            reasons.append(f"5g düşüş: {momentum:.1f}%")

        # 2) RSI aşırı satım
        if rsi is not None and rsi < 30:
            score += 3
            reasons.append(f"RSI aşırı satım: {rsi:.1f}")
        elif rsi is not None and rsi < 40:
            score += 1
            reasons.append(f"RSI düşük: {rsi:.1f}")

        # 3) Destek seviyesine yakınlık
        if closing and destek1 and destek1 > 0:
            dist = (closing - destek1) / closing
            if 0 <= dist <= 0.03:
                score += 2
                reasons.append(f"Destek yakın: {destek1:.2f}")
            elif 0 <= dist <= 0.06:
                score += 1
                reasons.append(f"Destek yakın: {destek1:.2f}")

        # 4) Düşüş sırasında hacim artışı (panik satışı)
        if volume is not None and volume > 1.2:
            score += 2
            reasons.append(f"Hacim: {volume:.2f}x")

        # 5) Toparlanma sinyali: kapanış gün içi düşüğün üzerinde
        if close_pos is not None and close_pos > 0.5:
            score += 2
            reasons.append(f"Kapanış güçlü: %{close_pos*100:.0f}")
        elif close_pos is not None and close_pos > 0.3:
            score += 1

        # 6) Günlük değişim pozitif (dönüş başlangıcı)
        if change is not None and change > 0:
            score += 1
            reasons.append(f"Günlük: +{change:.1f}%")

        if score >= 5:
            candidates.append({
                "ticker": r.get("ticker"),
                "score": score,
                "reasons": reasons,
                "closing": closing,
                "rsi": rsi,
                "momentum": momentum,
                "volume": volume,
                "destek1": destek1,
                "direnc1": r.get("direnc_1"),
                "change": change,
                "close_pos": close_pos,
            })

    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates[:10]


def build_html(date, rows, summary, prev_date=None, changes=None, rebounds=None):
    # Özet kartları
    cards = ""
    for label in ["GÜÇLÜ ALIM SİNYALİ", "ALIM SİNYALİ", "AŞIRI ALIM", "NÖTR", "ZAYIF"]:
        count = summary.get(label, 0)
        color = SIGNAL_COLORS[label]
        cards += f"""
        <td style="padding: 6px; text-align: center; width: 25%;">
          <div style="background: {color}15; border-left: 4px solid {color}; padding: 10px; border-radius: 6px;">
            <div style="font-size: 22px; font-weight: bold; color: {color};">{count}</div>
            <div style="font-size: 11px; color: #374151;">{SIGNAL_EMOJI[label]} {label}</div>
          </div>
        </td>
        """

    # En iyi 30 hisse tablosu
    rows_html = ""
    for i, r in enumerate(rows[:30], 1):
        signal = r.get("signal_label", "-")
        color = SIGNAL_COLORS.get(signal, "#6b7280")
        emoji = SIGNAL_EMOJI.get(signal, "⚪")
        bg = "#f0fdf4" if signal == "GÜÇLÜ ALIM SİNYALİ" else "#ffffff"
        rows_html += f"""
        <tr style="background: {bg};">
          <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; text-align: center; color: #6b7280;">{i}</td>
          <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; font-weight: bold; font-size: 14px;">{r.get('ticker', '-')}</td>
          <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; text-align: right;">{fmt(r.get('closing_price'))}</td>
          <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; text-align: right;">{change_html(r.get('change_to_previous_closing_pct'))}</td>
          <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; text-align: right; font-weight: bold;">{fmt(r.get('buy_score_20d_avg'), 1)}</td>
          <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; text-align: right;">{fmt(r.get('buy_score_5d_avg'), 1)}</td>
          <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; text-align: right;">{fmt(r.get('rsi_14'), 1)}</td>
          <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; text-align: right;">{fmt(r.get('volume_ratio'))}x</td>
          <td style="padding: 8px; border-bottom: 1px solid #e5e7eb; text-align: center; color: {color}; font-weight: bold; font-size: 12px;">{emoji} {signal}</td>
        </tr>
        """

    # Teknik detaylar (30 hisse)
    details_html = ""
    for r in rows[:30]:
        signal = r.get("signal_label", "-")
        color = SIGNAL_COLORS.get(signal, "#6b7280")
        warnings = []
        if r.get("overbought_warning"):
            warnings.append("⚠️ Aşırı alım")
        if r.get("trend_warning"):
            warnings.append("⚠️ Yatay piyasa")
        if r.get("divergence_warning"):
            warnings.append(f"⚠️ {r['divergence_warning']}")  
        warn_html = (
            f"<div style='font-size:12px;color:#b45309;margin-top:4px;'>{' | '.join(warnings)}</div>"
            if warnings else ""
        )

        details_html += f"""
        <div style="background: #f9fafb; border-left: 4px solid {color}; padding: 10px; margin: 6px 0; border-radius: 4px;">
          <div style="font-weight: bold; font-size: 14px; margin-bottom: 3px;">
            {r.get('ticker', '-')} — <span style="color: {color};">{signal}</span>
            <span style="float: right; color: #374151;">Puan: {fmt(r.get('buy_score_20d_avg'), 1)}</span>
          </div>
          <div style="font-size: 12px; color: #374151; line-height: 1.5;">
            Değişim: {change_html(r.get('change_to_previous_closing_pct'))} · RSI: <b>{fmt(r.get('rsi_14'), 1)}</b> · ADX: <b>{fmt(r.get('adx_14'), 1)}</b> · MACD: <b>{fmt(r.get('macd_hist'), 3)}</b> · Hacim: <b>{fmt(r.get('volume_ratio'))}x</b><br>
            EMA20: <b>{fmt(r.get('ema20'))}</b> · EMA50: <b>{fmt(r.get('ema50'))}</b> · Momentum: <b>{fmt(r.get('momentum_5d_pct'))}%</b><br>
            Destek: <b>{fmt(r.get('destek_1'))}</b> / <b>{fmt(r.get('destek_2'))}</b> · Direnç: <b>{fmt(r.get('direnc_1'))}</b> / <b>{fmt(r.get('direnc_2'))}</b>
          </div>
          {warn_html}
        </div>
        """

    # Sinyal değişimleri
    changes_html = ""
    if changes and (changes.get("upgrades") or changes.get("downgrades")):
        changes_html = "<h2 style='font-size:16px;color:#1f2937;margin:24px 0 10px;'>🔄 Sinyal Değişimleri</h2>"
        if changes.get("upgrades"):
            changes_html += "<div style='font-size:13px;color:#166534;font-weight:bold;margin-bottom:4px;'>📈 Yükselenler</div><ul style='margin:0 0 10px 20px;font-size:13px;color:#374151;'>"
            for u in changes["upgrades"][:10]:
                changes_html += f"<li><b>{u['ticker']}</b>: {u['from']} → {u['to']} (Puan: {fmt(u['score'], 1)})</li>"
            changes_html += "</ul>"
        if changes.get("downgrades"):
            changes_html += "<div style='font-size:13px;color:#991b1b;font-weight:bold;margin-bottom:4px;'>📉 Düşenler</div><ul style='margin:0 0 10px 20px;font-size:13px;color:#374151;'>"
            for d in changes["downgrades"][:10]:
                changes_html += f"<li><b>{d['ticker']}</b>: {d['from']} → {d['to']} (Puan: {fmt(d['score'], 1)})</li>"
            changes_html += "</ul>"

    # Aşırı düşen tepki adayları
    rebound_html = ""
    if rebounds:
        rebound_html = """
        <h2 style="font-size:16px;color:#1f2937;margin:24px 0 10px;">🔄 Aşırı Düşen Tepki Adayları</h2>
        <div style="background:#fef2f2;border-left:4px solid #dc2626;padding:10px;border-radius:4px;font-size:12px;color:#991b1b;margin-bottom:10px;">
          Bu hisseler aşırı düşmüş ve teknik olarak tepki verme potansiyeli taşıyor olabilir. Yüksek risk içerir.
        </div>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
          <thead>
            <tr style="background:#f3f4f6;">
              <th style="padding:8px;text-align:center;border-bottom:2px solid #d1d5db;">#</th>
              <th style="padding:8px;text-align:left;border-bottom:2px solid #d1d5db;">Hisse</th>
              <th style="padding:8px;text-align:right;border-bottom:2px solid #d1d5db;">Kapanış</th>
              <th style="padding:8px;text-align:right;border-bottom:2px solid #d1d5db;">Değişim</th>
              <th style="padding:8px;text-align:right;border-bottom:2px solid #d1d5db;">RSI</th>
              <th style="padding:8px;text-align:right;border-bottom:2px solid #d1d5db;">5g Mom.</th>
              <th style="padding:8px;text-align:right;border-bottom:2px solid #d1d5db;">Puan</th>
              <th style="padding:8px;text-align:left;border-bottom:2px solid #d1d5db;">Nedenler</th>
            </tr>
          </thead>
          <tbody>
        """
        for i, c in enumerate(rebounds, 1):
            rebound_html += f"""
            <tr>
              <td style="padding:8px;border-bottom:1px solid #e5e7eb;text-align:center;">{i}</td>
              <td style="padding:8px;border-bottom:1px solid #e5e7eb;font-weight:bold;">{c['ticker']}</td>
              <td style="padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;">{fmt(c['closing'])}</td>
              <td style="padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;">{fmt(c['change_to_previous_closing_pct'])}</td>
              <td style="padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;color:#dc2626;font-weight:bold;">{fmt(c['rsi'], 1)}</td>
              <td style="padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;color:#dc2626;">{fmt(c['momentum'])}%</td>
              <td style="padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:bold;">{c['score']}</td>
              <td style="padding:8px;border-bottom:1px solid #e5e7eb;font-size:12px;color:#4b5563;">{', '.join(c['reasons'])}</td>
            </tr>
            """
        rebound_html += """
          </tbody>
        </table>
        """

    # Puan dağılımı
    score_buckets = {"80+": 0, "70-79": 0, "60-69": 0, "50-59": 0, "40-49": 0, "<40": 0}
    for r in rows:
        s = r.get("buy_score_20d_avg")
        if s is None:
            continue
        if s >= 80:
            score_buckets["80+"] += 1
        elif s >= 70:
            score_buckets["70-79"] += 1
        elif s >= 60:
            score_buckets["60-69"] += 1
        elif s >= 50:
            score_buckets["50-59"] += 1
        elif s >= 40:
            score_buckets["40-49"] += 1
        else:
            score_buckets["<40"] += 1

    max_bucket = max(score_buckets.values()) or 1
    hist_html = ""
    for bucket, count in score_buckets.items():
        width = int(count / max_bucket * 100)
        hist_html += f"""
        <div style="display:flex;align-items:center;margin:3px 0;font-size:12px;">
          <div style="width:50px;color:#6b7280;">{bucket}</div>
          <div style="flex:1;background:#e5e7eb;height:14px;border-radius:3px;overflow:hidden;">
            <div style="background:#3b82f6;height:14px;width:{width}%;"></div>
          </div>
          <div style="width:30px;text-align:right;color:#374151;font-weight:bold;">{count}</div>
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
      <div style="max-width: 800px; margin: 0 auto; background: #ffffff; padding: 24px;">
        <div style="background: linear-gradient(135deg, #1e3a8a, #3b82f6); color: white; padding: 20px; border-radius: 8px; margin-bottom: 20px;">
          <h1 style="margin: 0; font-size: 22px;">📊 BIST Günlük Özet</h1>
          <div style="font-size: 14px; opacity: 0.9; margin-top: 4px;">{date}</div>
        </div>

        <h2 style="font-size: 16px; color: #1f2937; margin: 20px 0 10px;">Sinyal Dağılımı</h2>
        <table style="width: 100%; border-collapse: collapse;">
          <tr>{cards}</tr>
        </table>

        <h2 style="font-size: 16px; color: #1f2937; margin: 24px 0 10px;">📊 Puan Dağılımı</h2>
        {hist_html}

        <h2 style="font-size: 16px; color: #1f2937; margin: 24px 0 10px;">🏆 En Yüksek Puanlı 30 Hisse</h2>
        <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
          <thead>
            <tr style="background: #f3f4f6;">
              <th style="padding: 8px; text-align: center; border-bottom: 2px solid #d1d5db;">#</th>
              <th style="padding: 8px; text-align: left; border-bottom: 2px solid #d1d5db;">Hisse</th>
              <th style="padding: 8px; text-align: right; border-bottom: 2px solid #d1d5db;">Kapanış</th>
              <th style="padding: 8px; text-align: right; border-bottom: 2px solid #d1d5db;">Değişim</th>
              <th style="padding: 8px; text-align: right; border-bottom: 2px solid #d1d5db;">20g</th>
              <th style="padding: 8px; text-align: right; border-bottom: 2px solid #d1d5db;">5g</th>
              <th style="padding: 8px; text-align: right; border-bottom: 2px solid #d1d5db;">RSI</th>
              <th style="padding: 8px; text-align: right; border-bottom: 2px solid #d1d5db;">Hacim</th>
              <th style="padding: 8px; text-align: center; border-bottom: 2px solid #d1d5db;">Sinyal</th>
            </tr>
          </thead>
          <tbody>
            {rows_html}
          </tbody>
        </table>

        {rebound_html}

        {changes_html}

        <h2 style="font-size: 16px; color: #1f2937; margin: 24px 0 10px;">🔍 Teknik Detaylar (30 Hisse)</h2>
        {details_html}

        <div style="margin-top: 24px; padding: 12px; background: #fef3c7; border-left: 4px solid #f59e0b; border-radius: 4px; font-size: 12px; color: #92400e;">
          ⚠️ Bu rapor otomatik oluşturulmuştur, yatırım tavsiyesi değildir. "Aşırı Düşen Tepki Adayları" bölümü yüksek risk içerir.
        </div>

        <div style="margin-top: 16px; font-size: 11px; color: #9ca3af; text-align: center;">
          Oluşturma zamanı: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}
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


def detect_changes(prev_rows, curr_rows):
    prev_map = {r["ticker"]: r for r in prev_rows}
    rank = {"ZAYIF": 0, "NÖTR": 1, "ALIM SİNYALİ": 2, "GÜÇLÜ ALIM SİNYALİ": 3}
    upgrades, downgrades = [], []
    for curr in curr_rows:
        prev = prev_map.get(curr["ticker"])
        if not prev or not prev.get("signal_label") or not curr.get("signal_label"):
            continue
        pr, cr = rank.get(prev["signal_label"]), rank.get(curr["signal_label"])
        if pr is None or cr is None:
            continue
        if cr > pr:
            upgrades.append({
                "ticker": curr["ticker"],
                "from": prev["signal_label"],
                "to": curr["signal_label"],
                "score": curr.get("buy_score_20d_avg"),
            })
        elif cr < pr:
            downgrades.append({
                "ticker": curr["ticker"],
                "from": prev["signal_label"],
                "to": curr["signal_label"],
                "score": curr.get("buy_score_20d_avg"),
            })
    upgrades.sort(key=lambda x: x.get("score") or 0, reverse=True)
    downgrades.sort(key=lambda x: x.get("score") or 0, reverse=True)
    return {"upgrades": upgrades, "downgrades": downgrades}


def main():
    latest = supabase_get("bist_daily_scores?select=trade_date&order=trade_date.desc&limit=1")
    if not latest:
        print("No data")
        sys.exit(1)
    date = latest[0]["trade_date"]

    # En iyi 30 hisse (tam sütunlar)
    rows = supabase_get(
        f"bist_daily_scores?trade_date=eq.{date}&select=*&order=buy_score_20d_avg.desc&limit=30"
    )

    # Aşırı düşen adaylar için tüm hisselerin tam verisi
    all_full = supabase_get(
        f"bist_daily_scores?trade_date=eq.{date}&select=*"
    )
    rebounds = detect_rebound_candidates(all_full)

    # Sinyal dağılımı
    summary = {}
    for r in all_full:
        label = r.get("signal_label")
        if label:
            summary[label] = summary.get(label, 0) + 1

    # Sinyal değişimi
    prev_date = None
    changes = None
    prev_date_rows = supabase_get(
        f"bist_daily_scores?select=trade_date&trade_date=lt.{date}&order=trade_date.desc&limit=1"
    )
    if prev_date_rows:
        prev_date = prev_date_rows[0]["trade_date"]
        prev_all = supabase_get(
            f"bist_daily_scores?trade_date=eq.{prev_date}&select=ticker,signal_label,buy_score_20d_avg"
        )
        curr_all = supabase_get(
            f"bist_daily_scores?trade_date=eq.{date}&select=ticker,signal_label,buy_score_20d_avg"
        )
        changes = detect_changes(prev_all, curr_all)

    html = build_html(date, rows, summary, prev_date, changes, rebounds)
    send_email(f"📊 BIST Günlük Öneriler Deep — {date}", html)


if __name__ == "__main__":
    main()
