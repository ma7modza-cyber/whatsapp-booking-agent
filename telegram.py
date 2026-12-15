"""Send Telegram text replies through the Bot API.

One bot per business: the token lives in .env under the name given by the
business's telegram.bot_token_env in businesses.json.
"""
import requests

import businesses

API_BASE = "https://api.telegram.org"
# Telegram rejects texts over 4096 characters; split with a small margin.
MAX_MESSAGE_LENGTH = 4000


def _api(token, method):
    return f"{API_BASE}/bot{token}/{method}"


def _split(body):
    """Split a long reply into Telegram-sized chunks, preferring line breaks."""
    chunks = []
    remaining = body
    while len(remaining) > MAX_MESSAGE_LENGTH:
        cut = remaining.rfind("\n", 0, MAX_MESSAGE_LENGTH)
        if cut < MAX_MESSAGE_LENGTH // 2:
            cut = MAX_MESSAGE_LENGTH
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    chunks.append(remaining)
    return chunks


def send_text(chat_id, body, business_id=None):
    """Send a text message to a Telegram chat from the business's bot."""
    business_id = business_id or businesses.DEFAULT_BUSINESS_ID
    token = businesses.get_telegram_token(business_id)
    if not token:
        raise RuntimeError(
            f"Telegram bot token is not set for business {business_id!r}: "
            "set the env var named by telegram.bot_token_env in .env"
        )
    last = None
    for chunk in _split(body):
        try:
            resp = requests.post(
                _api(token, "sendMessage"),
                json={"chat_id": chat_id, "text": chunk},
                timeout=30,
                allow_redirects=False,
            )
            resp.raise_for_status()
            last = resp.json()
        except (requests.RequestException, ValueError):
            # Requests exceptions may contain the API URL, which holds the token.
            raise RuntimeError("Telegram Bot API request failed") from None
        if not isinstance(last, dict) or last.get("ok") is not True:
            raise RuntimeError("Telegram Bot API did not confirm delivery")
    return last
