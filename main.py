import os
import re
import json
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from threading import Thread

TOKEN = os.environ["BOT_TOKEN"]
SOURCE = os.environ["SOURCE_CHAT_ID"]
TARGET = os.environ["TARGET_CHAT_ID"]
API = f"https://api.telegram.org/bot{TOKEN}/"

def api(method, data):
    req = urllib.request.Request(
        API + method,
        data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)

def change_time(text):
    def replace(m):
        t = datetime.strptime(m.group(2), "%H:%M")
        t += timedelta(minutes=1)
        return m.group(1) + t.strftime("%H:%M")

    return re.sub(
        r"(\bTime\s*:\s*)([0-2]\d:[0-5]\d)",
        replace, text, count=1,
        flags=re.IGNORECASE
    )

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"BT5AB TIME PRO ONLINE")

def run_server():
    HTTPServer(
        ("0.0.0.0", int(os.getenv("PORT", 10000))),
        Health
    ).serve_forever()

Thread(target=run_server, daemon=True).start()

offset = 0

while True:
    try:
        updates = api("getUpdates", {
            "offset": offset,
            "timeout": 25,
            "allowed_updates": ["channel_post"]
        })

        for update in updates.get("result", []):
            offset = update["update_id"] + 1
            msg = update.get("channel_post", {})

            if str(msg.get("chat", {}).get("id")) != SOURCE:
                continue

            text = msg.get("text")

            if text:
                api("sendMessage", {
                    "chat_id": TARGET,
                    "text": change_time(text)
                })
            else:
                data = {
                    "chat_id": TARGET,
                    "from_chat_id": SOURCE,
                    "message_id": msg["message_id"]
                }
                if "caption" in msg:
                    data["caption"] = change_time(msg["caption"])
                api("copyMessage", data)

    except Exception:
        print("Connection or processing error", flush=True)
        time.sleep(3)
