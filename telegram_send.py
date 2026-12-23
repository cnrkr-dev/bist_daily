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

token = get_required_env("TELEGRAM_BOT_TOKEN")
chat_id = get_required_env("TELEGRAM_CHAT_ID")

url = f"https://api.telegram.org/bot{token}/sendMessage"
data = urllib.parse.urlencode({
    "chat_id": chat_id,
    "text": "Hello from GitHub Actions!"
}).encode()

req = urllib.request.Request(url, data=data)
with urllib.request.urlopen(req) as resp:
    print(resp.read().decode())
