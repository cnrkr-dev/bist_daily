import os
import sys
import urllib.request
import urllib.parse

def get_required_env(key: str) -> str:
    value = os.getenv(key)
    if not value:
        print(f"[HATA] Ortam değişkeni tanımlı değil: {key}")
        sys.exit(1)
    return value

token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
chat_id = os.environ["TELEGRAM_CHAT_ID"].strip()
supabase_url = os.environ["SUPABASE_DB_URL"].strip()

url = f"https://api.telegram.org/bot{token}/sendMessage"
data = urllib.parse.urlencode({
    "chat_id": chat_id,
    "text": "Hello from GitHub Actions! Ben Caner Bot." + supabase_url
}).encode()

req = urllib.request.Request(url, data=data)
with urllib.request.urlopen(req) as resp:
    print(resp.read().decode())
