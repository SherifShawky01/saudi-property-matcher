import unittest

import service
from service import IncomingMessage, _bare, _dedupe_key, _is_greeting
from src.chat import ChatResponder
from src.models import Requirement


class TestGroupDetection(unittest.TestCase):
    def test_group_jid(self):
        msg = IncomingMessage(text="x", sender="9665111@s.whatsapp.net",
                              chatId="12345-678@g.us")
        self.assertTrue(msg.from_group())

    def test_private_jid(self):
        msg = IncomingMessage(text="x", sender="9665111@s.whatsapp.net",
                              chatId="9665111@s.whatsapp.net")
        self.assertFalse(msg.from_group())

    def test_explicit_flag_beats_jid(self):
        msg = IncomingMessage(text="x", sender="a@s.whatsapp.net",
                              chatId="12-34@g.us", isGroup=False)
        self.assertFalse(msg.from_group())

    def test_named_room_is_a_group(self):
        """Bridges that send a human-readable room name, e.g. n8n."""
        msg = IncomingMessage(text="x", sender="9665111", group="عقارات جدة")
        self.assertTrue(msg.from_group())

    def test_room_equal_to_sender_is_private(self):
        msg = IncomingMessage(text="x", sender="9665111", chat="9665111")
        self.assertFalse(msg.from_group())

    def test_no_room_at_all_is_private(self):
        self.assertFalse(IncomingMessage(text="x", sender="9665111").from_group())

    def test_bare_strips_suffix_and_device(self):
        self.assertEqual(_bare("9665111:14@s.whatsapp.net"), "9665111")


class TestDedupe(unittest.TestCase):
    def test_message_id_wins(self):
        a = IncomingMessage(text="one", sender="s", chatId="s", id="M1")
        b = IncomingMessage(text="two", sender="s", chatId="s", id="M1")
        self.assertEqual(_dedupe_key(a, "one", "s", True),
                         _dedupe_key(b, "two", "s", True))

    def test_private_repeat_is_not_deduped(self):
        """Saying "هلا" twice is two greetings, both deserve an answer."""
        msg = IncomingMessage(text="هلا", sender="s", chatId="s")
        self.assertEqual(_dedupe_key(msg, "هلا", "s", True), "")

    def test_group_repeat_is_deduped_by_text(self):
        msg = IncomingMessage(text="مطلوب ارض", sender="s", chatId="1-2@g.us")
        key = _dedupe_key(msg, "مطلوب ارض", None, False)
        self.assertTrue(key)
        self.assertEqual(key, _dedupe_key(msg, "مطلوب ارض", None, False))

    def test_same_text_from_two_groups_differs(self):
        one = IncomingMessage(text="t", sender="s", chatId="1-1@g.us")
        two = IncomingMessage(text="t", sender="s", chatId="2-2@g.us")
        self.assertNotEqual(_dedupe_key(one, "t", None, False),
                            _dedupe_key(two, "t", None, False))


class TestAllowlists(unittest.TestCase):
    def setUp(self):
        self.wa = service.cfg.setdefault("whatsapp", {})
        self.original = dict(self.wa)

    def tearDown(self):
        self.wa.clear()
        self.wa.update(self.original)

    def test_empty_sender_allowlist_accepts_anyone(self):
        self.wa["allowed_senders"] = []
        self.assertTrue(service._allowed_sender("9665111@s.whatsapp.net"))

    def test_sender_allowlist_ignores_jid_suffix(self):
        self.wa["allowed_senders"] = ["9665111"]
        self.assertTrue(service._allowed_sender("9665111@s.whatsapp.net"))
        self.assertFalse(service._allowed_sender("9665222@s.whatsapp.net"))


class TestChatResponder(unittest.TestCase):
    def _responder(self):
        chat = ChatResponder({"chat": {"enabled": True}, "llm": {}})
        chat.api_key = "test-key"          # pretend a provider is configured
        return chat

    def test_falls_back_when_no_api_key(self):
        chat = ChatResponder({"chat": {"enabled": True}, "llm": {}})
        chat.api_key = None
        self.assertEqual(chat.reply("hi", sender="s", fallback="FB"), "FB")

    def test_history_is_sent_back_as_context(self):
        chat = self._responder()
        seen = {}

        def fake(messages):
            seen["contents"] = [m["content"] for m in messages]
            return "رد"

        chat._call_anthropic = fake
        chat.reply("السلام عليكم", sender="966A")
        chat.reply("ابي شقة", sender="966A")
        self.assertEqual(seen["contents"], ["السلام عليكم", "رد", "ابي شقة"])

    def test_history_is_per_sender(self):
        """966B's chat must not arrive carrying 966A's conversation."""
        chat = self._responder()
        sizes = []
        chat._call_anthropic = lambda messages: (sizes.append(len(messages)), "رد")[1]
        chat.reply("a", sender="966A")
        chat.reply("a2", sender="966A")
        chat.reply("b", sender="966B")
        self.assertEqual(sizes, [1, 3, 1])

    def test_api_failure_returns_fallback(self):
        chat = self._responder()

        def boom(_):
            raise RuntimeError("api down")

        chat._call_anthropic = boom
        self.assertEqual(chat.reply("hi", sender="s", fallback="FB"), "FB")

    def test_failed_turn_is_not_remembered(self):
        chat = self._responder()
        chat._call_anthropic = lambda _: (_ for _ in ()).throw(RuntimeError("x"))
        chat.reply("hi", sender="s", fallback="FB")
        self.assertEqual(list(chat._history.get("s", [])), [])

    def test_greeting_detection_picks_the_canned_reply(self):
        self.assertTrue(_is_greeting("السلام عليكم"))
        self.assertTrue(_is_greeting("hi"))
        self.assertFalse(_is_greeting("مطلوب ارض سكنية في جدة حي الشاطئ 600 متر"))


class TestPersonalFormatting(unittest.TestCase):
    def test_personal_no_match_does_not_echo_the_request(self):
        from src.notify import Notifier
        n = Notifier({"whatsapp": {"enabled": True, "outbound_webhook": "u",
                                   "destination": "d"}})
        req = Requirement(raw_text="مطلوب ارض في جدة")
        personal = n.format_matches(req, [], personal=True)
        feed = n.format_matches(req, [])
        self.assertNotIn("مطلوب ارض في جدة", personal)
        self.assertIn("مطلوب ارض في جدة", feed)


if __name__ == "__main__":
    unittest.main()
