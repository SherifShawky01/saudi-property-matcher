import tempfile
import unittest
from pathlib import Path

from src.chat import ChatResponder
from src.storage import Database


class TestConversationStorage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.tmp.name) / "t.db"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_message_creates_and_updates_contact(self):
        self.db.log_message("telegram:1", "user", "hi", channel="telegram",
                            handle="abu", display_name="Abu")
        self.db.log_message("telegram:1", "assistant", "hello",
                            channel="telegram")
        rows = self.db.contacts()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message_count"], 2)
        # the second call carried no name; the known one must survive
        self.assertEqual(rows[0]["display_name"], "Abu")
        self.assertEqual(rows[0]["handle"], "abu")

    def test_history_excludes_search_results(self):
        """Listings are stored, but re-feeding them invites stale quotes."""
        self.db.log_message("telegram:1", "user", "مطلوب ارض")
        self.db.log_message("telegram:1", "assistant", "وجدت 3 عرض", kind="search")
        self.db.log_message("telegram:1", "user", "شكرا")
        history = self.db.history("telegram:1")
        self.assertEqual([h["content"] for h in history], ["مطلوب ارض", "شكرا"])

    def test_history_is_oldest_first_and_capped(self):
        for i in range(20):
            self.db.log_message("telegram:1", "user", f"m{i}")
        history = self.db.history("telegram:1", turns=3)
        self.assertEqual(len(history), 6)
        self.assertEqual(history[0]["content"], "m14")
        self.assertEqual(history[-1]["content"], "m19")

    def test_transcript_keeps_everything(self):
        self.db.log_message("telegram:1", "user", "مطلوب ارض")
        self.db.log_message("telegram:1", "assistant", "وجدت 3 عرض", kind="search",
                            match_count=3)
        turns = self.db.transcript("telegram:1")
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["kind"], "search")
        self.assertEqual(turns[1]["match_count"], 3)

    def test_contacts_are_isolated(self):
        self.db.log_message("telegram:1", "user", "a")
        self.db.log_message("telegram:2", "user", "b")
        self.assertEqual([h["content"] for h in self.db.history("telegram:2")], ["b"])

    def test_stats_counts_conversations(self):
        self.db.log_message("telegram:1", "user", "a")
        s = self.db.stats()
        self.assertEqual(s["contacts"], 1)
        self.assertEqual(s["messages"], 1)


class TestChatSeeding(unittest.TestCase):
    def _responder(self):
        chat = ChatResponder({"chat": {"enabled": True}, "llm": {}})
        chat.api_key = "test-key"
        return chat

    def test_seed_restores_a_thread_after_restart(self):
        chat = self._responder()
        chat.seed("u1", [{"role": "user", "content": "مطلوب ارض في جدة"},
                         {"role": "assistant", "content": "في أي حي؟"}])
        seen = {}
        chat._call_anthropic = lambda m: (seen.update(n=len(m)), "رد")[1]
        chat.reply("حي الشاطئ", sender="u1")
        self.assertEqual(seen["n"], 3)

    def test_seed_does_not_overwrite_live_memory(self):
        chat = self._responder()
        chat.remember("u1", "user", "live")
        chat.seed("u1", [{"role": "user", "content": "old"}])
        self.assertEqual([t["content"] for t in chat._history["u1"]], ["live"])

    def test_seed_respects_the_turn_cap(self):
        chat = self._responder()
        chat.history_turns = 2
        chat.seed("u1", [{"role": "user", "content": str(i)} for i in range(10)])
        self.assertEqual(len(chat._history["u1"]), 4)
        self.assertEqual(chat._history["u1"][0]["content"], "6")

    def test_seed_ignores_empty_input(self):
        chat = self._responder()
        chat.seed("u1", [])
        self.assertNotIn("u1", chat._history)


if __name__ == "__main__":
    unittest.main()
