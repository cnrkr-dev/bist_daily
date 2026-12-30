#!/usr/bin/env python3
"""
Send BIST recommended stocks by email through Resend.

Reads recommended rows for one exact trade_date from
public.bist_daily_scores_meta in Supabase, builds an HTML and plain text
email, then sends it with the Resend API.

Required environment variables:
    SUPABASE_URL          Supabase project URL, https://PROJECT_REF.supabase.co
    SUPABASE_SERVICE_KEY  Supabase service role or secret key
    RESEND_API_KEY        Resend API key
    EMAIL_TO              Recipient email, or comma separated recipients
    EMAIL_FROM            Sender, for example "BIST Günlük <rapor@alanadiniz.com>"

Examples:
    python bist_recommendations_email.py
    python bist_recommendations_email.py --date 2026-12-28
    python bist_recommendations_email.py --date 2026-12-28 --dry-run

If --date is omitted, the current date in Europe/Istanbul is used.
This is a technical screening report, not investment advice.
"""

from __future__ import annotations

import argparse
import html
import math
import os
import re
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

import requests

try:
    from supabase import create_client
except ImportError:
    create_client = None


TARGET_TABLE = "bist_daily_scores_meta"
RESEND_API_URL = "https://api.resend.com/emails"
ISTANBUL = ZoneInfo("Europe/Istanbul")

COLUMNS = [
    "trade_date",
    "ticker",
    "close_price",
    "score_total",
    "score_institutional",
    "score_oversold_bounce",
    "signal_type",
    "recommendation_group",
    "rank_in_group",
    "return_20d_pct",
    "rsi_14",
    "volume_ratio_20",
    "close_vs_vwap_pct",
    "support_1",
    "resistance_1",
    "reference_stop_price",
    "reasons",
    "risk_flags",
]

GROUP_ORDER = ["TREND", "OVERSOLD_BOUNCE"]
GROUP_LABELS = {
    "TREND": "Trend Önerileri",
    "OVERSOLD_BOUNCE": "Aşırı Satım Tepkisi Önerileri",
}


def required_env(names: list[str]) -> dict[str, str]:
    values = {name: os.getenv(name, "").strip() for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise RuntimeError(
            "Missing environment variables: " + ", ".join(missing)
        )
    return values


def supabase_client():
    if create_client is None:
        raise RuntimeError("supabase is not installed. Run: pip install supabase")
    env = required_env(["SUPABASE_URL", "SUPABASE_SERVICE_KEY"])
    if not env["SUPABASE_URL"].startswith(("https://", "http://")):
        raise RuntimeError(
            "SUPABASE_URL must be the project URL, for example "
            "https://PROJECT_REF.supabase.co"
        )
    return create_client(env["SUPABASE_URL"], env["SUPABASE_SERVICE_KEY"])


def fetch_recommendations(client, target_date: date) -> list[dict]:
    """Return recommended rows for the exact target_date."""
    response = (
        client.table(TARGET_TABLE)
        .select(",".join(COLUMNS))
        .eq("trade_date", target_date.isoformat())
        .eq("is_recommended", True)
        .order("recommendation_group")
        .order("rank_in_group")
        .execute()
    )
    return response.data or []


def parse_recipients(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[;,]", value) if item.strip()]


def to_float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) or math.isinf(number) else number


def fmt_number(value, decimals: int = 2) -> str:
    number = to_float(value)
    if number is None:
        return "-"
    text = f"{number:,.{decimals}f}"
    return text.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_pct(value) -> str:
    number = to_float(value)
    if number is None:
        return "-"
    sign = "+" if number > 0 else ""
    return f"%{sign}{fmt_number(number)}"


def fmt_int(value) -> str:
    number = to_float(value)
    return "-" if number is None else str(int(round(number)))


def grouped_rows(rows: list[dict]) -> list[tuple[str, list[dict]]]:
    groups: dict[str, list[dict]] = {}
    for row in rows:
        group = row.get("recommendation_group") or "OTHER"
        groups.setdefault(group, []).append(row)

    ordered = [(group, groups[group]) for group in GROUP_ORDER if group in groups]
    ordered.extend(
        (group, group_rows)
        for group, group_rows in groups.items()
        if group not in GROUP_ORDER
    )
    return ordered


def build_subject(target_date: date, rows: list[dict]) -> str:
    return (
        f"BIST günlük öneriler Meta| {target_date:%d.%m.%Y} | "
        f"{len(rows)} hisse"
    )


def build_text(target_date: date, rows: list[dict]) -> str:
    lines = [
        "BIST Günlük Öneriler",
        f"Tarih: {target_date:%d.%m.%Y}",
        f"Toplam önerilen hisse: {len(rows)}",
        "",
    ]
    for group, group_rows in grouped_rows(rows):
        lines.append(GROUP_LABELS.get(group, group))
        lines.append("-" * len(GROUP_LABELS.get(group, group)))
        for row in group_rows:
            lines.append(
                f"{fmt_int(row.get('rank_in_group'))}. {row.get('ticker', '-')} | "
                f"Kapanış: {fmt_number(row.get('close_price'))} TL | "
                f"Skor: {fmt_number(row.get('score_total'), 1)} | "
                f"Tepki skoru: {fmt_number(row.get('score_oversold_bounce'), 1)} | "
                f"Kurumsal: {fmt_number(row.get('score_institutional'), 1)} | "
                f"RSI: {fmt_number(row.get('rsi_14'), 1)} | "
                f"20G: {fmt_pct(row.get('return_20d_pct'))} | "
                f"VWAP farkı: {fmt_pct(row.get('close_vs_vwap_pct'))} | "
                f"Referans stop: {fmt_number(row.get('reference_stop_price'))} TL"
            )
            if row.get("signal_type"):
                lines.append(f"   Sinyal: {row['signal_type']}")
            if row.get("reasons"):
                lines.append(f"   Gerekçe: {row['reasons']}")
            if row.get("risk_flags"):
                lines.append(f"   Risk: {row['risk_flags']}")
        lines.append("")

    lines.append("Bu rapor teknik tarama sonucudur, yatırım tavsiyesi değildir.")
    return "\n".join(lines)


def build_html(target_date: date, rows: list[dict]) -> str:
    sections = []
    for group, group_rows in grouped_rows(rows):
        body_rows = []
        for row in group_rows:
            ticker = html.escape(str(row.get("ticker") or "-"))
            body_rows.append(
                "<tr>"
                f"<td class='num'>{fmt_int(row.get('rank_in_group'))}</td>"
                f"<td class='ticker'>{ticker}</td>"
                f"<td class='num'>{fmt_number(row.get('close_price'))}</td>"
                f"<td class='num'>{fmt_number(row.get('score_total'), 1)}</td>"
                f"<td class='num'>{fmt_number(row.get('score_oversold_bounce'), 1)}</td>"
                f"<td class='num'>{fmt_number(row.get('score_institutional'), 1)}</td>"
                f"<td class='num'>{fmt_number(row.get('rsi_14'), 1)}</td>"
                f"<td class='num'>{fmt_pct(row.get('return_20d_pct'))}</td>"
                f"<td class='num'>{fmt_pct(row.get('close_vs_vwap_pct'))}</td>"
                f"<td class='num'>{fmt_number(row.get('reference_stop_price'))}</td>"
                "</tr>"
            )

            details = []
            if row.get("signal_type"):
                details.append(
                    f"<strong>Sinyal:</strong> {html.escape(str(row['signal_type']))}"
                )
            if row.get("reasons"):
                details.append(
                    f"<strong>Gerekçe:</strong> {html.escape(str(row['reasons']))}"
                )
            if row.get("risk_flags"):
                details.append(
                    f"<strong>Risk:</strong> {html.escape(str(row['risk_flags']))}"
                )
            if details:
                body_rows.append(
                    "<tr class='detail'><td></td>"
                    f"<td colspan='9'>{'<br>'.join(details)}</td></tr>"
                )

        label = html.escape(GROUP_LABELS.get(group, group))
        sections.append(
            f"<h2>{label} ({len(group_rows)})</h2>"
            "<table><thead><tr>"
            "<th>Sıra</th><th>Hisse</th><th>Kapanış</th><th>Skor</th>"
            "<th>Tepki</th><th>Kurumsal</th><th>RSI</th><th>20G</th>"
            "<th>VWAP Farkı</th><th>Ref. Stop</th>"
            "</tr></thead>"
            f"<tbody>{''.join(body_rows)}</tbody></table>"
        )

    return f"""<!doctype html>
<html lang="tr">
<head>
<meta charset="utf-8">
<style>
body {{ font-family: Arial, Helvetica, sans-serif; color: #111827; margin: 24px; }}
h1 {{ font-size: 22px; margin: 0 0 6px; }}
h2 {{ font-size: 17px; margin: 26px 0 10px; }}
p {{ margin: 4px 0; }}
table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
th {{ background: #111827; color: #ffffff; padding: 8px; text-align: left; }}
td {{ border-bottom: 1px solid #e5e7eb; padding: 8px; vertical-align: top; }}
.num {{ text-align: right; white-space: nowrap; }}
.ticker {{ font-weight: 700; white-space: nowrap; }}
.detail td {{ color: #4b5563; font-size: 12px; padding-top: 2px; }}
.footer {{ color: #6b7280; font-size: 12px; margin-top: 28px; }}
</style>
</head>
<body>
<h1>BIST Günlük Öneriler</h1>
<p><strong>Tarih:</strong> {target_date:%d.%m.%Y}</p>
<p><strong>Toplam önerilen hisse:</strong> {len(rows)}</p>
{''.join(sections)}
<p class="footer">Bu rapor teknik tarama sonucudur, yatırım tavsiyesi değildir.</p>
</body>
</html>"""


def send_email(subject: str, html_body: str, text_body: str) -> str | None:
    env = required_env(["RESEND_API_KEY", "EMAIL_TO", "EMAIL_FROM"])
    recipients = parse_recipients(env["EMAIL_TO"])
    if not recipients:
        raise RuntimeError("EMAIL_TO does not contain a recipient email address.")

    payload = {
        "from": "BIST Bot <onboarding@resend.dev>",
        "to": recipients,
        "subject": subject,
        "html": html_body,
        "text": text_body,
    }
    response = requests.post(
        RESEND_API_URL,
        headers={
            "Authorization": f"Bearer {env['RESEND_API_KEY']}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=30,
    )
    if response.status_code >= 400:
        raise RuntimeError(
            f"Resend email failed: HTTP {response.status_code} {response.text}"
        )
    try:
        data = response.json()
    except ValueError:
        data = {}
    return data.get("id")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Send BIST recommendations from Supabase by Resend email"
    )
    parser.add_argument(
        "--date",
        help="Recommendation date, YYYY-MM-DD. Default: today in Europe/Istanbul",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the email instead of sending it",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    target_date = (
        date.fromisoformat(args.date)
        if args.date
        else datetime.now(ISTANBUL).date()
    )

    client = supabase_client()
    rows = fetch_recommendations(client, target_date)
    if not rows:
        print(
            f"{target_date:%d.%m.%Y} için önerilen hisse bulunamadı. "
            "Email gönderilmedi."
        )
        return 1

    subject = build_subject(target_date, rows)
    html_body = build_html(target_date, rows)
    text_body = build_text(target_date, rows)

    if args.dry_run:
        print(f"Subject: {subject}\n")
        print(text_body)
        print("\nDry run: email gönderilmedi.")
        print("Tamamlandı.")
        return 0

    email_id = send_email(subject, html_body, text_body)
    print(
        f"Email gönderildi: {len(rows)} hisse | "
        f"Tarih: {target_date:%d.%m.%Y} | Resend ID: {email_id or '-'}"
    )
    print("Tamamlandı.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
