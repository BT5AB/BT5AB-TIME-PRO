"""BT5AB TIME PRO: authenticated Telegram channel-post webhook."""
import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from threading import Lock, Thread
from urllib.parse import urlsplit

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("time-pro")
TIME = re.compile(r"(?i)(\bTime\s*:\s*)((?:[01]\d|2[0-3]):[0-5]\d)(?!\d)")
ZONE = re.compile(r"\s*\(([+-])(\d{1,2})(?::([0-5]\d))?\)")
FRAME = re.compile(r"(?i)\bTimeframe\s*:\s*M\s*(\d+)\b")
DIRECTION = re.compile(r"(?i)\bDirection\s*:\s*")
RESULT = re.compile(r"(?im)^\s*[^\w\n]*\b(?:(?:Result|Resultado)\s*:|(?:WIN|WON|LOSS|LOST|PROFIT|GREEN|RED|GALE)\b)")
TEST = re.compile(r"(?i)رسالة اختبار|\btest message\b")
MAX_UNZONED_SIGNAL_AGE = 60
WEBHOOK_PATH = "/telegram/webhook"
TOKEN = ""
SOURCE = ""
TARGET = ""
SECRET = ""
REGISTERED = False
LOCK = Lock()
SEEN = OrderedDict()


class TelegramError(Exception):
    def __init__(self, method, code, description):
        self.code = code
        super().__init__(f"{method}: HTTP {code} {description}")


def api(method, data=None):
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=json.dumps(data or {}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            result = json.load(response)
    except urllib.error.HTTPError as err:
        try:
            result = json.loads(err.read())
        except (ValueError, OSError):
            result = {}
        raise TelegramError(method, err.code, str(result.get("description", ""))) from None
    if not result.get("ok"):
        raise TelegramError(method, result.get("error_code", 0), str(result.get("description", "")))
    return result["result"]


def redacted(error):
    return str(error).replace(TOKEN, "[redacted]") if TOKEN else str(error)


def change_time(text):
    match = TIME.search(text)
    if not match:
        return text
    old = datetime.strptime(match.group(2), "%H:%M")
    new = (old + timedelta(minutes=1)).strftime("%H:%M")
    return text[:match.start(2)] + new + text[match.end(2):]


def expired_signal(text, posted, now):
    """Use the source's explicit UTC offset; otherwise bound the message age."""
    match = TIME.search(text)
    if not match or not DIRECTION.search(text) or RESULT.search(text):
        return False
    zone = ZONE.match(text[match.end(2):])
    if zone and posted:
        mins = int(zone.group(2)) * 60 + int(zone.group(3) or 0)
        if zone.group(1) == "-":
            mins = -mins
        if abs(mins) <= 14 * 60:
            tz = timezone(timedelta(minutes=mins))
            sent = datetime.fromtimestamp(posted, tz)
            hour, minute = map(int, match.group(2).split(":"))
            same_day = sent.replace(hour=hour, minute=minute, second=0, microsecond=0)
            # Anchor to the day nearest the original post, including midnight rollover.
            entry = min(
                (same_day + timedelta(days=d) for d in (-1, 0, 1)),
                key=lambda value: abs((value - sent).total_seconds()),
            ) + timedelta(minutes=1)
            return now >= entry.timestamp()
    return not posted or now - posted >= MAX_UNZONED_SIGNAL_AGE


def relay(update):
    msg = update.get("channel_post")
    if not isinstance(msg, dict) or str(msg.get("chat", {}).get("id")) != SOURCE:
        return
    key = (SOURCE, msg["message_id"])
    with LOCK:
        if key in SEEN:
            LOG.info("DUPLICATE ignored message_id=%s", key[1])
            return
        original = msg.get("text") or msg.get("caption") or ""
        frame = FRAME.search(original)
        if time.time() - msg.get("date", 0) >= 60:
            LOG.info("SKIP old post message_id=%s", key[1])
        elif frame and frame.group(1) != "1":
            LOG.info("SKIP timeframe M%s message_id=%s", frame.group(1), key[1])
        elif expired_signal(original, msg.get("date"), time.time()):
            LOG.info("SKIP expired signal message_id=%s", key[1])
        elif RESULT.search(original) or (TIME.search(original) and not DIRECTION.search(original) and not TEST.search(original)):
            # A source result must not be represented as a result of the shifted trade.
            LOG.info("SKIP source result or non-signal timed post message_id=%s", key[1])
        else:
            changed = change_time(original)
            LOG.info("RECEIVED message_id=%s age=%.1fs", key[1], time.time() - msg.get("date", time.time()))
            data = {"chat_id": TARGET}
            if "text" in msg:
                data["text"] = changed
                # The replacement has identical length, so Telegram UTF-16 entity offsets remain valid.
                if msg.get("entities"):
                    data["entities"] = msg["entities"]
                if msg.get("link_preview_options"):
                    data["link_preview_options"] = msg["link_preview_options"]
                result = api("sendMessage", data)
            else:
                data.update(from_chat_id=SOURCE, message_id=msg["message_id"])
                if "caption" in msg:
                    data["caption"] = changed
                    if msg.get("caption_entities"):
                        data["caption_entities"] = msg["caption_entities"]
                result = api("copyMessage", data)
            before = TIME.search(original)
            after = TIME.search(changed)
            LOG.info("SENT source=%s target=%s time=%s -> %s", key[1], result.get("message_id"),
                     before.group(2) if before else "-", after.group(2) if after else "-")
        SEEN[key] = time.monotonic()
        # This bounded cache prevents duplicate webhook retries on the same running instance.
        while len(SEEN) > 4096:
            SEEN.popitem(last=False)


class Webhook(BaseHTTPRequestHandler):
    def reply(self, status, text):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self.reply(200, "BT5AB TIME PRO ONLINE - WEBHOOK " + ("READY" if REGISTERED else "CONNECTING"))

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        if urlsplit(self.path).path != WEBHOOK_PATH:
            self.reply(404, "Not found")
            return
        supplied = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not SECRET or not hmac.compare_digest(supplied, SECRET):
            self.reply(403, "Forbidden")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 2_000_000:
                self.reply(400, "Invalid length")
                return
            update = json.loads(self.rfile.read(size))
            if not isinstance(update, dict):
                raise ValueError("Update must be an object")
        except (ValueError, OSError):
            self.reply(400, "Invalid update")
            return
        try:
            relay(update)
        except Exception as err:
            LOG.error("DELIVERY FAILED: %s: %s", type(err).__name__, redacted(err))
            # Let Telegram retry instead of acknowledging a lost update.
            self.reply(503, "Retry later")
            return
        self.reply(200, "OK")


def register_webhook(url):
    global REGISTERED
    delay = 2
    while True:
        try:
            me = api("getMe")
            if me.get("username", "").lower() != "bt5ab_time_pro_bot":
                raise RuntimeError("BOT_TOKEN belongs to an unexpected bot; check Render settings")
            # Check the channels before switching away from polling.
            source_chat = api("getChat", {"chat_id": SOURCE})
            target_chat = api("getChat", {"chat_id": TARGET})
            if str(source_chat["id"]) == str(target_chat["id"]):
                raise RuntimeError("Source and target must differ")
            target_member = api("getChatMember", {"chat_id": TARGET, "user_id": me["id"]})
            if target_chat["type"] == "channel" and not (
                target_member.get("status") == "creator" or
                (target_member.get("status") == "administrator" and target_member.get("can_post_messages"))
            ):
                raise RuntimeError("Bot cannot post to target channel")
            source_member = api("getChatMember", {"chat_id": SOURCE, "user_id": me["id"]})
            if source_member.get("status") in ("left", "kicked"):
                raise RuntimeError("Bot is not a member of source channel")
            api("setWebhook", {
                "url": url, "secret_token": SECRET,
                "allowed_updates": ["channel_post"],
                "max_connections": 1, "drop_pending_updates": False,
            })
            info = api("getWebhookInfo")
            if info.get("url") != url:
                raise RuntimeError("Webhook URL was not set")
            REGISTERED = True
            LOG.info("WEBHOOK READY bot=@%s source=%s target=%s pending=%s",
                     me.get("username"), source_chat["id"], target_chat["id"],
                     info.get("pending_update_count", 0))
            return
        except Exception as err:
            LOG.error("WEBHOOK SETUP FAILED: %s: %s; retry in %ss", type(err).__name__, redacted(err), delay)
            time.sleep(delay)
            delay = min(delay * 2, 60)


def main():
    global TOKEN, SOURCE, TARGET, SECRET
    TOKEN = os.environ["BOT_TOKEN"].strip()
    SOURCE = os.environ["SOURCE_CHAT_ID"].strip()
    TARGET = os.environ["TARGET_CHAT_ID"].strip()
    if not TOKEN or not SOURCE or not TARGET or SOURCE == TARGET:
        raise RuntimeError("Invalid BOT_TOKEN or channel configuration")
    SECRET = hmac.new(TOKEN.encode(), b"BT5AB-time-pro-webhook-v2", hashlib.sha256).hexdigest()
    # Existing Render service's verified public URL (no new service or env vars).
    url = "https://bt5ab-time-pro.onrender.com" + WEBHOOK_PATH
    server = ThreadingHTTPServer(("0.0.0.0", int(os.getenv("PORT", "10000"))), Webhook)
    Thread(target=register_webhook, args=(url,), daemon=True).start()
    LOG.info("TIME PRO HTTP server started")
    server.serve_forever()


if __name__ == "__main__":
    main()
