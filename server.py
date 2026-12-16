"""Flask webhooks for WhatsApp and Telegram."""
import logging
import hmac
import os
import threading
from xml.sax.saxutils import escape as xml_escape

from dotenv import load_dotenv
from flask import Flask, Response, request

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)
load_dotenv()

import agent
import businesses
import security
import telegram
import whatsapp

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_WEBHOOK_BYTES", "65536"))
_limiter = security.RateLimiter(
    limit=int(os.environ.get("RATE_LIMIT_PER_MINUTE", "30")), window_seconds=60
)
_EMPTY_TWIML = "<Response></Response>"
_ERROR_REPLY = "Sorry, something went wrong. Please try again."


def _twiml(message=None):
    body = _EMPTY_TWIML if message is None else (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Message>{xml_escape(message)}</Message></Response>"
    )
    return Response(body, status=200, mimetype="text/xml")


@app.get("/")
def health():
    return "booking agent is up\n"


@app.get("/webhook")
def verify():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    expected = os.environ.get("META_VERIFY_TOKEN")
    if expected and mode == "subscribe" and token and security.hmac.compare_digest(token, expected):
        return challenge or "", 200
    return "forbidden", 403


def _handle_twilio():
    if not security.valid_twilio_request(request):
        logger.warning("rejected invalid Twilio signature")
        return Response("forbidden", status=403)
    sender = request.form.get("From", "")
    business_id = businesses.resolve_twilio_number(request.form.get("To", ""))
    if not business_id:
        logger.warning("unknown Twilio destination")
        return _twiml()
    if not _limiter.allow(("twilio", sender)):
        logger.warning("Twilio rate limit sender=%s business=%s", sender, business_id)
        return _twiml(_ERROR_REPLY)
    text = request.form.get("Body", "").strip()
    if not text:
        return _twiml()
    logger.info("Twilio inbound sender=%s business=%s text_length=%d", sender, business_id, len(text))
    # Ack immediately with empty TwiML. Twilio discards the webhook response
    # after ~15s, and a multi-round booking turn can take longer - the reply
    # would be generated but never delivered. Send it over the REST API on a
    # background thread instead, the same pattern as the owner notifications.
    threading.Thread(target=_reply_via_api, args=(sender, text, business_id), daemon=True).start()
    return _twiml()


def _reply_via_api(sender, text, business_id):
    """Generate the receptionist reply and deliver it via the REST API."""
    try:
        answer = agent.reply(sender, text, business_id)
    except Exception:
        logger.exception("error handling Twilio message sender=%s business=%s", sender, business_id)
        answer = _ERROR_REPLY
    if not isinstance(answer, str) or not answer.strip():
        logger.error("empty Twilio reply sender=%s business=%s", sender, business_id)
        answer = _ERROR_REPLY
    try:
        whatsapp.send_text(sender, answer, business_id)
    except Exception:
        logger.exception("failed to deliver Twilio reply sender=%s business=%s", sender, business_id)
        return
    logger.info("Twilio outbound sender=%s business=%s answer_length=%d", sender, business_id, len(answer))



@app.post("/webhook/telegram/<business_id>")
def telegram_incoming(business_id):
    if business_id not in businesses.BUSINESSES:
        return "forbidden", 403
    secret = businesses.get_telegram_webhook_secret(business_id)
    header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if (not secret or not businesses.get_telegram_token(business_id)
            or not hmac.compare_digest(secret.encode(), header.encode())):
        return "forbidden", 403

    update = request.get_json(silent=True)
    message = update.get("message") if isinstance(update, dict) else None
    if not isinstance(message, dict):
        return "ok", 200
    text, chat, user = (message.get(k) for k in ("text", "chat", "from"))
    if not isinstance(text, str) or not isinstance(chat, dict) or not isinstance(user, dict):
        return "ok", 200
    chat_id, user_id = chat.get("id"), user.get("id")
    # Owner commands and customer booking details must remain in direct chats.
    if (chat.get("type") != "private" or type(user_id) is not int or user_id <= 0
            or type(chat_id) is not int or chat_id != user_id or user.get("is_bot")):
        return "ok", 200
    text = text.strip()
    if not text:
        return "ok", 200
    if text == "/start" or text.startswith("/start "):
        locale = user.get("language_code")
        locale = locale.split("-")[0] if isinstance(locale, str) else "en"
        text = {"he": "שלום", "ar": "مرحبا"}.get(locale, "hello")
    sender = f"telegram:{user_id}"
    if not _limiter.allow(("telegram", business_id, sender)):
        return "ok", 200
    threading.Thread(target=_reply_via_telegram, args=(sender, chat_id, text, business_id), daemon=True).start()
    return "ok", 200


def _reply_via_telegram(sender, chat_id, text, business_id):
    """Generate the receptionist reply and deliver it through the Bot API."""
    try:
        answer = agent.reply(sender, text, business_id)
    except Exception:
        logger.exception("error handling Telegram message sender=%s business=%s", sender, business_id)
        answer = _ERROR_REPLY
    if not isinstance(answer, str) or not answer.strip():
        logger.error("empty Telegram reply sender=%s business=%s", sender, business_id)
        answer = _ERROR_REPLY
    try:
        telegram.send_text(chat_id, answer, business_id)
    except RuntimeError as exc:
        logger.warning("Telegram delivery failed for business=%s: %s", business_id, exc)
        return
    logger.info("Telegram outbound sender=%s business=%s answer_length=%d", sender, business_id, len(answer))


def _handle_meta():
    if not security.valid_meta_request(request):
        logger.warning("rejected invalid Meta signature")
        return Response("forbidden", status=403)
    data = request.get_json(silent=True) or {}
    try:
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                business_id = businesses.resolve_meta_phone_number_id(
                    value.get("metadata", {}).get("phone_number_id")
                )
                if not business_id:
                    logger.warning("unknown Meta phone_number_id")
                    continue
                for message in value.get("messages", []):
                    if message.get("type") != "text":
                        continue
                    sender = message.get("from", "")
                    if not sender or not _limiter.allow(("meta", sender)):
                        logger.warning("Meta rate limit or missing sender business=%s", business_id)
                        continue
                    answer = agent.reply(sender, message.get("text", {}).get("body", ""), business_id)
                    whatsapp.send_text(sender, answer, business_id)
    except Exception:
        logger.exception("error handling Meta webhook")
    return "ok", 200


@app.post("/webhook")
def incoming():
    if request.form.get("From", "").startswith("whatsapp:"):
        return _handle_twilio()
    return _handle_meta()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), threaded=True)
