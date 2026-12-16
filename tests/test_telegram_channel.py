import importlib
import os
import tempfile
import unittest
from unittest.mock import patch


class _SyncThread:
    """Drop-in for threading.Thread that runs the target inline."""
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target:
            self._target(*self._args, **self._kwargs)


class _NoopThread:
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        pass


class TelegramChannelTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {
            "DB_PATH": os.path.join(self.temp.name, "bookings.db"),
            "TELEGRAM_BOT_TOKEN_BARBER_SHOP": "123456:TESTTOKEN",
            "TELEGRAM_WEBHOOK_SECRET_BARBER_SHOP": "test-secret",
        })
        env.start()
        self.addCleanup(env.stop)
        import bookings
        import businesses
        import agent
        import telegram
        import server
        self.bookings = importlib.reload(bookings)
        self.businesses = importlib.reload(businesses)
        self.agent = importlib.reload(agent)
        self.telegram = importlib.reload(telegram)
        self.server = importlib.reload(server)
        self.client = self.server.app.test_client()

    def _post(self, update, path="barber-shop", secret="test-secret"):
        return self.client.post(f"/webhook/telegram/{path}", json=update,
                                headers={"X-Telegram-Bot-Api-Secret-Token": secret})

    @staticmethod
    def _update(text="hi", user_id=555, chat_id=555):
        return {"update_id": 1, "message": {
            "message_id": 1,
            "from": {"id": user_id, "first_name": "Test"},
            "chat": {"id": chat_id, "type": "private"},
            "text": text,
        }}

    def test_normalize_number_keeps_telegram_ids(self):
        self.assertEqual(self.businesses.normalize_number("telegram:42"), "telegram:42")
        self.assertEqual(self.businesses.normalize_number("+972500000000"),
                         "whatsapp:+972500000000")

    def test_owner_identifiers_include_telegram_owner(self):
        telegram_cfg = self.businesses.BUSINESSES["barber-shop"].setdefault("telegram", {})
        telegram_cfg["owner_user_ids"] = [777]
        identifiers = self.businesses.owner_identifiers("barber-shop")
        self.assertIn("telegram:777", identifiers)
        self.assertIn("whatsapp:+972543161309", identifiers)

    def test_webhook_rejects_unknown_business(self):
        self.assertEqual(self._post(self._update(), path="unknown").status_code, 403)

    def test_webhook_requires_matching_secret_and_configured_bot(self):
        with patch.object(self.server.threading, "Thread", _NoopThread):
            self.assertEqual(self._post(self._update(), secret="").status_code, 403)
            self.assertEqual(self._post(self._update(), secret="wrong").status_code, 403)
            self.assertEqual(self._post(self._update()).status_code, 200)
            with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN_BARBER_SHOP": ""}):
                self.assertEqual(self._post(self._update()).status_code, 403)
            with patch.dict(os.environ, {"TELEGRAM_WEBHOOK_SECRET_BARBER_SHOP": ""}):
                self.assertEqual(self._post(self._update()).status_code, 403)

    def test_webhook_ignores_non_text_malformed_and_group_updates(self):
        group = self._update(chat_id=-100)
        group["message"]["chat"]["type"] = "group"
        cases = ({"update_id": 1}, [1], {"message": {"text": 0}}, group,
                 self._update(chat_id=777))
        with patch.object(self.server.threading, "Thread") as worker:
            for update in cases:
                self.assertEqual(self._post(update).status_code, 200)
        worker.assert_not_called()

    def test_start_uses_localized_welcome(self):
        update = self._update(text="/start")
        update["message"]["from"]["language_code"] = "he"
        with patch.object(self.server.threading, "Thread", _SyncThread), \
             patch.object(self.telegram, "send_text") as send:
            self.assertEqual(self._post(update).status_code, 200)
        self.assertTrue(send.call_args.args[1].startswith("שלום"))

    def test_api_error_does_not_expose_token(self):
        with patch.object(self.telegram.requests, "post", side_effect=
                          self.telegram.requests.ConnectionError("123456:TESTTOKEN")):
            with self.assertRaisesRegex(RuntimeError, "^Telegram Bot API request failed$") as err:
                self.telegram.send_text(555, "text", "barber-shop")
        self.assertTrue(err.exception.__suppress_context__)

    def test_owner_tool_permissions_are_enforced(self):
        self.businesses.BUSINESSES["barber-shop"]["telegram"]["owner_user_ids"] = [777]
        self.assertFalse(self.agent._run_tool("barber-shop", "telegram:555", "owner_all_bookings", {})["ok"])
        with patch.object(self.bookings, "list_bookings", return_value=[]) as rows:
            self.agent._run_tool("barber-shop", "telegram:777", "owner_all_bookings", {})
        rows.assert_called_once_with("barber-shop")

    def test_webhook_secret_is_tenant_specific(self):
        config = {"telegram": {"bot_token_env": "SECOND_BOT", "webhook_secret_env": "SECOND_SECRET"}}
        with patch.dict(self.businesses.BUSINESSES, {"second-shop": config}), \
             patch.dict(os.environ, {"SECOND_BOT": "987:FAKE", "SECOND_SECRET": "second-secret"}), \
             patch.object(self.server.threading, "Thread", _SyncThread), \
             patch.object(self.agent, "reply", return_value="hello back") as reply, \
             patch.object(self.telegram, "send_text") as send:
            self.assertEqual(self._post(self._update(), path="second-shop").status_code, 403)
            self.assertEqual(self._post(self._update(), path="second-shop", secret="second-secret").status_code, 200)
        reply.assert_called_once_with("telegram:555", "hi", "second-shop")
        send.assert_called_once_with(555, "hello back", "second-shop")

    def test_twilio_route_still_routes_signed_messages(self):
        data = {"From": "whatsapp:+15555550110", "Body": "hello"}
        with patch.object(self.server.security, "valid_twilio_request", return_value=False):
            self.assertEqual(self.client.post("/webhook", data=data).status_code, 403)
        with patch.object(self.server.security, "valid_twilio_request", return_value=True), \
             patch.object(self.businesses, "resolve_twilio_number", return_value="barber-shop"), \
             patch.object(self.server.threading, "Thread", _SyncThread), \
             patch.object(self.agent, "reply", return_value="hi") as reply, \
             patch.object(self.server.whatsapp, "send_text") as send:
            self.assertEqual(self.client.post("/webhook", data=data).status_code, 200)
        reply.assert_called_once_with(data["From"], "hello", "barber-shop")
        send.assert_called_once_with(data["From"], "hi", "barber-shop")

    def test_webhook_routes_and_replies(self):
        sent = []

        def fake_send(chat_id, body, business_id=None):
            sent.append((chat_id, body, business_id))

        with patch.object(self.server.threading, "Thread", _SyncThread), \
             patch.object(self.agent, "reply", return_value="hello back") as reply_mock, \
             patch.object(self.telegram, "send_text", side_effect=fake_send):
            resp = self._post(self._update(text="hi there"))
        self.assertEqual(resp.status_code, 200)
        reply_mock.assert_called_once_with("telegram:555", "hi there", "barber-shop")
        self.assertEqual(sent, [(555, "hello back", "barber-shop")])


if __name__ == "__main__":
    unittest.main()
