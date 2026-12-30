"""
BIST Daily Recommendations Email Sender (Resend)
------------------------------------------------
Reads the latest (or specified) daily analysis from Supabase `public.bist_daily_scores_gemini`,
formats a clean HTML report with:
  1. Top Buy Recommendations (GÜÇLÜ AL / AL)
  2. Top Institutional Buying Signals (VWAP & Flow)
  3. Oversold Rebound Candidates (Aşırı Düşmüş / Tepki Alımı)
and sends it via Resend API.
"""

from __future__ import annotations

import argparse
import html
import os
import sys
from datetime import datetime
from typing import Any

import resend
from dotenv import load_dotenv
from supabase import Client, create_client

load_dotenv()


def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_KEY")
    if not url or not key:
        raise RuntimeError(
            "SUPABASE_URL and SUPABASE_SERVICE_KEY environment variables must be set."
        )
    return create_client(url, key)


def resolve_latest_score_date(supabase: Client, explicit_date: str | None) -> str:
    if explicit_date:
        datetime.strptime(explicit_date.strip(), "%Y-%m-%d")
        return explicit_date.strip()

    res = (
        supabase.table("bist_daily_scores_gemini")
        .select("trade_date")
        .order("trade_date", desc=True)
        .limit(1)
        .execute()
    )
    if not res.data:
        raise RuntimeError("No rows found in public.bist_daily_scores_gemini.")
    return res.data[0]["trade_date"]


def fetch_scores_for_date(supabase: Client, trade_date: str) -> list[dict[str, Any]]:
    all_rows: list[dict[str, Any]] = []
    page_size = 1000
    offset = 0

    while True:
        res = (
            supabase.table("bist_daily_scores_gemini")
            .select("*")
            .eq("trade_date", trade_date)
            .order("total_score", desc=True)
            .range(offset, offset + page_size - 1)
            .execute()
        )
        rows = res.data or []
        all_rows.extend(rows)
        if len(rows) < page_size:
            break
        offset += page_size

    return all_rows


def fmt_num(val: Any, decimals: int = 2, suffix: str = "") -> str:
    if val is None:
        return "-"
    try:
        return f"{float(val):.{decimals}f}{suffix}"
    except (TypeError, ValueError):
        return "-"


def fmt_signed_pct(val: Any) -> str:
    if val is None:
        return "-"
    v = float(val)
    color = "#15803d" if v > 0 else ("#b91c1c" if v < 0 else "#4b5563")
    sign = "+" if v > 0 else ""
    return f'<span style="color:{color};font-weight:600;">{sign}{v:.2f}%</span>'


def fmt_badge(rec: str) -> str:
    styles = {
        "GUCLU_AL": ("GÜÇLÜ AL", "#dcfce7", "#166534"),
        "AL": ("AL", "#dbeafe", "#1e40af"),
        "TEPKI_ALIMI": ("TEPKİ ALIMI", "#fef3c7", "#92400e"),
        "IZLE": ("İZLE", "#f3f4f6", "#374151"),
        "ZAYIF": ("ZAYIF", "#fee2e2", "#991b1b"),
    }
    label, bg, fg = styles.get(rec, (rec, "#f3f4f6", "#374151"))
    return (
        f'<span style="display:inline-block;padding:2px 8px;border-radius:9999px;'
        f'font-size:11px;font-weight:700;background:{bg};color:{fg};">{label}</span>'
    )


def render_table_rows(rows: list[dict[str, Any]], score_key: str) -> str:
    if not rows:
        return (
            '<tr><td colspan="9" style="padding:14px;text-align:center;color:#6b7280;">'
            "Bu kriterde bugün için öne çıkan hisse bulunamadı.</td></tr>"
        )

    html_rows: list[str] = []
    for r in rows:
        ticker = html.escape(str(r.get("ticker", "")))
        bist_tag = (
            ' <span style="font-size:10px;color:#6b7280;">(B100)</span>'
            if r.get("bist_100_index") == 1
            else ""
        )
        signals_list = r.get("signals") or []
        signals_text = html.escape(", ".join(signals_list[:3])) if signals_list else "-"
        s1 = fmt_num(r.get("support_1"), 2)
        s2 = fmt_num(r.get("support_2"), 2)
        r1 = fmt_num(r.get("resistance_1"), 2)
        r2 = fmt_num(r.get("resistance_2"), 2)
        sr_cell = (
            f'<div style="font-size:11px;line-height:1.4;white-space:nowrap;">'
            f'<span style="color:#15803d;font-weight:600;">D: {s1} / {s2}</span><br>'
            f'<span style="color:#b91c1c;font-weight:600;">R: {r1} / {r2}</span>'
            f"</div>"
        )

        html_rows.append(
            f"""
            <tr style="border-bottom:1px solid #e5e7eb;">
              <td style="padding:10px 8px;font-weight:700;color:#111827;">{ticker}{bist_tag}</td>
              <td style="padding:10px 8px;">{fmt_badge(str(r.get("recommendation", "")))}</td>
              <td style="padding:10px 8px;text-align:right;font-weight:700;color:#111827;">{fmt_num(r.get(score_key), 1)}</td>
              <td style="padding:10px 8px;text-align:right;">{fmt_num(r.get("closing_price"), 2)} ₺</td>
              <td style="padding:10px 8px;text-align:right;">{fmt_signed_pct(r.get("change_pct"))}</td>
              <td style="padding:10px 8px;text-align:right;">{fmt_signed_pct(r.get("close_vs_vwap_pct"))}</td>
              <td style="padding:10px 8px;text-align:right;">{fmt_num(r.get("rsi_14"), 1)}</td>
              <td style="padding:10px 8px;">{sr_cell}</td>
              <td style="padding:10px 8px;font-size:12px;color:#4b5563;">{signals_text}</td>
            </tr>
            """
        )
    return "\n".join(html_rows)


def build_html_email(
    trade_date: str, all_rows: list[dict[str, Any]], top_n: int
) -> str:
    strong_buys = [
        r for r in all_rows if r.get("recommendation") in ("GUCLU_AL", "AL")
    ][:top_n]
    inst_buys = sorted(
        [r for r in all_rows if (r.get("institutional_score") or 0) >= 55],
        key=lambda x: (x.get("institutional_score") or 0, x.get("total_score") or 0),
        reverse=True,
    )[:top_n]
    rebound_picks = sorted(
        [
            r
            for r in all_rows
            if (r.get("oversold_rebound_score") or 0) >= 50
            or r.get("recommendation") == "TEPKI_ALIMI"
        ],
        key=lambda x: x.get("oversold_rebound_score") or 0,
        reverse=True,
    )[:top_n]

    cnt_guclu = sum(1 for r in all_rows if r.get("recommendation") == "GUCLU_AL")
    cnt_al = sum(1 for r in all_rows if r.get("recommendation") == "AL")
    cnt_tepki = sum(1 for r in all_rows if r.get("recommendation") == "TEPKI_ALIMI")

    def section_block(
        title: str, subtitle: str, rows: list[dict[str, Any]], score_col: str, score_label: str
    ) -> str:
        return f"""
        <div style="margin-top:24px;">
          <h2 style="margin:0 0 4px 0;font-size:16px;color:#111827;">{title}</h2>
          <p style="margin:0 0 10px 0;font-size:12px;color:#6b7280;">{subtitle}</p>
          <table style="width:100%;border-collapse:collapse;font-size:13px;background:#ffffff;border:1px solid #e5e7eb;border-radius:8px;overflow:hidden;">
            <thead>
              <tr style="background:#f9fafb;border-bottom:1px solid #e5e7eb;color:#374151;font-size:11px;text-transform:uppercase;">
                <th style="padding:10px 8px;text-align:left;">Hisse</th>
                <th style="padding:10px 8px;text-align:left;">Öneri</th>
                <th style="padding:10px 8px;text-align:right;">{score_label}</th>
                <th style="padding:10px 8px;text-align:right;">Kapanış</th>
                <th style="padding:10px 8px;text-align:right;">Günlük</th>
                <th style="padding:10px 8px;text-align:right;">VWAP Fark</th>
                <th style="padding:10px 8px;text-align:right;">RSI(14)</th>
                <th style="padding:10px 8px;text-align:left;">Destek / Direnç</th>
                <th style="padding:10px 8px;text-align:left;">Öne Çıkan Sinyaller</th>
              </tr>
            </thead>
            <tbody>
              {render_table_rows(rows, score_col)}
            </tbody>
          </table>
        </div>
        """

    return f"""
    <!DOCTYPE html>
    <html lang="tr">
    <head><meta charset="utf-8"></head>
    <body style="margin:0;padding:20px;background:#f3f4f6;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#111827;">
      <div style="max-width:860px;margin:0 auto;background:#ffffff;border-radius:12px;padding:24px;border:1px solid #e5e7eb;">
        <div style="border-bottom:2px solid #111827;padding-bottom:14px;">
          <h1 style="margin:0;font-size:20px;color:#111827;">BIST Günlük Hisse Analiz &amp; Alım Önerileri</h1>
          <p style="margin:6px 0 0 0;font-size:13px;color:#4b5563;">
            İşlem Tarihi: <strong>{html.escape(trade_date)}</strong> &bull;
            Analiz Edilen Hisse: <strong>{len(all_rows)}</strong> &bull;
            Güçlü Al: <strong>{cnt_guclu}</strong> &bull;
            Al: <strong>{cnt_al}</strong> &bull;
            Tepki Alımı: <strong>{cnt_tepki}</strong>
          </p>
        </div>

        {section_block(
            "1. En Yüksek Toplam Skorlu Alım Önerileri",
            "Kurumsal VWAP akımı, teknik trend ve momentum göstergelerinin birleşik sıralaması.",
            strong_buys,
            "total_score",
            "Toplam Skor",
        )}

        {section_block(
            "2. Kurumsal Alım &amp; VWAP Gücü Öne Çıkanlar",
            "VWAP üzeri kapanış, yüksek emir büyüklüğü, kapanış seansı ve blok/midpoint akımı.",
            inst_buys,
            "institutional_score",
            "Kurumsal Skor",
        )}

        {section_block(
            "3. Aşırı Düşmüş Potansiyel Tepki Hisseleri",
            "Düşük RSI / Bollinger alt bandı bölgesinde olup VWAP veya alt fitil ile dönüş sinyali verenler.",
            rebound_picks,
            "oversold_rebound_score",
            "Tepki Skoru",
        )}

        <p style="margin-top:24px;padding-top:14px;border-top:1px solid #e5e7eb;font-size:11px;color:#6b7280;line-height:1.5;">
          <strong>Yasal Uyarı:</strong> Bu rapor Supabase <code>bist_daily</code> verileri üzerinden otomatik hesaplanan
          nicel/teknik göstergelere dayanmaktadır ve yatırım danışmanlığı kapsamında değildir.
        </p>
      </div>
    </body>
    </html>
    """


def main() -> int:
    parser = argparse.ArgumentParser(description="Send BIST daily stock recommendations via Resend.")
    parser.add_argument("--date", default=os.environ.get("TARGET_DATE") or None, help="YYYY-MM-DD")
    parser.add_argument("--top-n", type=int, default=int(os.environ.get("EMAIL_TOP_N", "10")))
    parser.add_argument("--dry-run", action="store_true", help="Build HTML without sending email.")
    args = parser.parse_args()

    supabase = get_supabase_client()
    trade_date = resolve_latest_score_date(supabase, args.date)
    rows = fetch_scores_for_date(supabase, trade_date)
    if not rows:
        raise RuntimeError(f"No scored rows found in public.bist_daily_scores_gemini for {trade_date}.")

    print(f"[INFO] Loaded {len(rows)} scored stocks for {trade_date}.")
    html_body = build_html_email(trade_date, rows, top_n=args.top_n)

    if args.dry_run:
        print(f"[DRY-RUN] HTML email built ({len(html_body)} chars) for {trade_date}.")
        return 0

    resend_api_key = os.environ.get("RESEND_API_KEY")
    email_from = "BIST Bot <onboarding@resend.dev>"
    email_to_raw = os.environ.get("EMAIL_TO")

    if not resend_api_key or not email_from or not email_to_raw:
        raise RuntimeError(
            "RESEND_API_KEY, EMAIL_FROM, and EMAIL_TO environment variables must be set."
        )

    recipients = [e.strip() for e in email_to_raw.split(",") if e.strip()]
    if not recipients:
        raise RuntimeError("EMAIL_TO must contain at least one valid email address.")

    resend.api_key = resend_api_key
    response = resend.Emails.send(
        {
            "from": email_from,
            "to": recipients,
            "subject": f"BIST Günlük Öneriler Gemini ({trade_date})",
            "html": html_body,
        }
    )
    print(f"[SUCCESS] Email sent via Resend to {recipients}. Response: {response}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
