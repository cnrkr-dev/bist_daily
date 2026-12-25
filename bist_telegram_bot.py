import os
from telegram import Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes
from supabase import create_client

# Ortam değişkenleri
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Kullanıcının gönderdiği hisse kodunu sorgula."""
    ticker = update.message.text.strip().upper()

    # En son tarihi bul
    latest = (
        supabase.table("bist_daily_scores")
        .select("trade_date")
        .order("trade_date", desc=True)
        .limit(1)
        .execute()
    )
    if not latest.data:
        await update.message.reply_text("Skor tablosunda veri yok.")
        return

    latest_date = latest.data[0]["trade_date"]

    # Hisse kodunu ara
    result = (
        supabase.table("bist_daily_scores")
        .select("*")
        .eq("ticker", ticker)
        .eq("trade_date", latest_date)
        .execute()
    )

    if not result.data:
        await update.message.reply_text(f"'{ticker}' için {latest_date} tarihli kayıt bulunamadı.")
        return

    r = result.data[0]
    signal = r.get("signal_label", "-")
    emoji = {
        "GÜÇLÜ ALIM SİNYALİ": "🟢",
        "ALIM SİNYALİ": "🟡",
        "NÖTR": "⚪",
        "ZAYIF": "🔴",
    }.get(signal, "⚪")

    msg = (
        f"{emoji} <b>{ticker}</b> ({latest_date})\n"
        f"💰 Kapanış: <code>{r.get('closing_price')}</code>\n"
        f"📈 Puan: <b>{r.get('buy_score_20d_avg')}</b> — {signal}\n"
        f"📊 RSI: <code>{r.get('rsi_14')}</code> | ADX: <code>{r.get('adx_14')}</code>\n"
        f"🎯 Direnç: <code>{r.get('direnc_1')}</code> / <code>{r.get('direnc_2')}</code>\n"
        f"🛡️ Destek: <code>{r.get('destek_1')}</code> / <code>{r.get('destek_2')}</code>"
    )
    await update.message.reply_text(msg, parse_mode="HTML")


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling()


if __name__ == "__main__":
    main()
