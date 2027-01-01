"""Supabase BIST daily scores -> Resend HTML email. pip install supabase resend"""
import os
import sys
import html
import logging
from datetime import date, datetime
from collections import defaultdict

import resend
from supabase import create_client

TABLE = "bist_daily_scores_copilot"
MAX_PER_GROUP = 8
GROUPS = ("TREND", "BIRIKIM", "TEPKI", "KIRILIM")
COLUMNS = ("trade_date,ticker,instrument_series_code,signal,candidate_type,"
           "candidate_score,trend_score,institutional_score,rebound_score,"
           "breakout_score,false_breakout_risk,accumulation_phase,bottom_phase,"
           "close_price,vwap,entry_zone_low,entry_zone_high,stop_loss,"
           "target1,target2,risk_reward,risk_level")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


def esc(value):
    return html.escape(str(value if value is not None else "-"), quote=True)


def price(value):
    try:
        return f"{float(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except (ValueError, TypeError):
        return "-"


def score(value):
    try:
        return str(round(float(value)))
    except (ValueError, TypeError):
        return "-"


def load_latest(client):
    latest = (client.table(TABLE).select("trade_date")
              .order("trade_date", desc=True).limit(1).execute().data)
    if not latest:
        raise RuntimeError("Skor tablosu bos. E-posta gonderilmedi.")
    day = str(latest[0]["trade_date"])
    age = (date.today() - date.fromisoformat(day)).days
    if age < 0 or age > 7:
        raise RuntimeError(f"Son skor tarihi guncel degil: {day} ({age} gun). E-posta gonderilmedi.")
    rows = []
    offset = 0
    page = 750
    while True:
        part = (client.table(TABLE).select(COLUMNS).eq("trade_date", day)
                .order("candidate_score", desc=True)
                .range(offset, offset + page - 1).execute().data)
        rows.extend(part)
        if len(part) < page:
            break
        offset += page
    return day, rows


def select_candidates(rows):
    grouped = defaultdict(list)
    for row in rows:
        kind = row.get("candidate_type") or row.get("setup")
        if kind not in GROUPS or row.get("signal") != "GUCLU_ADAY":
            continue
        if row.get("risk_level") == "HIGH":
            continue
        try:
            if float(row.get("candidate_score") or 0) < 75:
                continue
        except (TypeError, ValueError):
            continue
        grouped[kind].append(row)
    return {kind: sorted(grouped[kind], key=lambda r: float(r.get("candidate_score") or 0), reverse=True)[:MAX_PER_GROUP]
            for kind in GROUPS}


def build_email(day, groups, total):
    style = """<style>body{font-family:Arial,sans-serif;color:#172334;background:#f5f7fb;margin:0}
    .wrap{max-width:900px;margin:auto;padding:24px}.card{background:white;border-radius:12px;padding:20px;margin:18px 0}
    h1{color:#123c70}h2{color:#17599b}table{border-collapse:collapse;width:100%;font-size:13px}
    th,td{border-bottom:1px solid #e4eaf1;padding:9px;text-align:left}th{background:#eaf1fb}
    .scroll{overflow-x:auto}.note{color:#536477;font-size:13px;line-height:1.6}
    .pill{background:#e8f4ee;padding:5px 9px;border-radius:10px}</style>"""
    labels = {"TREND": "Yukselis Trendi", "BIRIKIM": "Birikim Adaylari",
              "TEPKI": "Dipten Tepki Adaylari", "KIRILIM": "Direnc Kirilimi Adaylari"}
    parts = [f'<html lang="tr"><head><meta charset="utf-8">{style}</head><body><div class="wrap">',
             f'<div class="card"><h1>BIST Gunluk Teknik Firsat Raporu</h1><p>Islem tarihi: <b>{esc(day)}</b></p>',
             f'<p>Analiz edilen skor kaydi: {total} | Secilen aday: {sum(map(len,groups.values()))}</p></div>']
    for kind in GROUPS:
        items = groups[kind]
        parts.append(f'<div class="card"><h2>{esc(labels[kind])} ({len(items)})</h2>')
        if not items:
            parts.append('<p>Bu kategoride filtreleri gecen aday yok.</p></div>')
            continue
        parts.append('<div class="scroll"><table><thead><tr><th>Hisse</th><th>Skor</th><th>Kapanis</th><th>VWAP</th>'
                     '<th>Giris bolgesi</th><th>Stop</th><th>Hedef 1 / 2</th><th>Risk/Odul</th><th>Risk</th></tr></thead><tbody>')
        for row in items:
            ticker = row.get("ticker") or row.get("instrument_series_code")
            entry = f'{price(row.get("entry_zone_low"))} - {price(row.get("entry_zone_high"))}'
            targets = f'{price(row.get("target1"))} / {price(row.get("target2"))}'
            vals = [esc(ticker), score(row.get("candidate_score")), price(row.get("close_price")),
                    price(row.get("vwap")), esc(entry), price(row.get("stop_loss")),
                    esc(targets), price(row.get("risk_reward")), esc(row.get("risk_level"))]
            parts.append('<tr>' + ''.join(f'<td>{v}</td>' for v in vals) + '</tr>')
        parts.append('</tbody></table></div></div>')
    parts.append('<div class="card note"><b>Uyari:</b> Bu rapor yalnizca teknik tarama sonucudur, yatirim tavsiyesi degildir. '
                 'VWAP ve hacim kurumsal alimi kanitlamaz. Giris, stop ve hedefler senaryodur; '
                 'fiyat bosluklari, likidite ve islem maliyetleri nedeniyle gerceklesme garantisi yoktur. '
                 'Adaylar yalnizca GUCLU_ADAY ve HIGH olmayan risk filtresinden secilmistir. '
                 'Ayni tarihte yeniden calistirmak tekrar e-posta gonderebilir.</div></div></body></html>')
    return ''.join(parts)


def main():
    needed = ["SUPABASE_URL", "SUPABASE_SERVICE_KEY", "RESEND_API_KEY", "EMAIL_FROM", "EMAIL_TO"]
    missing = [name for name in needed if not os.getenv(name, "").strip()]
    if missing:
        raise RuntimeError("Eksik ortam degiskenleri: " + ", ".join(missing))
    client = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
    day, rows = load_latest(client)
    groups = select_candidates(rows)
    count = sum(len(x) for x in groups.values())
    if count == 0:
        logging.warning("%s icin guclu aday bulunamadi; bilgilendirme e-postasi gonderilecek.", day)
    recipients = [x.strip() for x in os.environ["EMAIL_TO"].replace(";", ",").split(",") if x.strip()]
    if not recipients or any("@" not in x for x in recipients):
        raise RuntimeError("EMAIL_TO gecersiz")
    resend.api_key = os.environ["RESEND_API_KEY"]
    subject = f"BIST Teknik Alim Adaylari | {day} | {count} aday"
    response = resend.Emails.send({
        "from": os.environ["EMAIL_FROM"], "to": recipients,
        "subject": subject, "html": build_email(day, groups, len(rows)),
    })
    logging.info("Resend yaniti: %s", response)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logging.exception("E-posta raporu basarisiz")
        sys.exit(1)
