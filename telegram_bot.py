#!/usr/bin/env python3
"""
Telegram bot: anyone messages it, it answers.

    pip install -r requirements.txt
    set TELEGRAM_BOT_TOKEN=...          # from @BotFather
    set ANTHROPIC_API_KEY=...           # your chat model key
    python telegram_bot.py

WHY THIS EXISTS ALONGSIDE service.py
------------------------------------
`service.py` is a webhook that needs a WhatsApp bridge in front of it, and that
bridge breaches WhatsApp's ToS and gets numbers banned. Telegram has an official
bot API: no QR pairing, no ban risk, no third-party gateway, and a bot can be
messaged by anyone without being added to anything first. Same matcher
underneath - the parser, the scrapers and the scoring are shared verbatim.

HOW A MESSAGE IS HANDLED
------------------------
1. Parse it. If it is a طلب with a recognisable property type, search aqar.fm
   and wasalt.com and reply with the matches. That is the whole point.
2. Anything else - a greeting, a vague question, an عرض - goes to the chat model
   configured under `chat:` in config.yaml, with the last few turns of that
   person's conversation as context. It answers like a person would.

Long polling, not webhooks: it works from a laptop behind NAT with nothing
exposed to the internet. Stop it with Ctrl+C.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import requests
import yaml

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

# Before anything reads os.environ - ChatResponder resolves its API key at
# construction, and these modules build one at import time.
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:                                    # pragma: no cover
    pass

from src import followup
from src.chat import (ChatResponder, FALLBACK_GREETING, FALLBACK_OFFER,
                      FALLBACK_UNCLEAR)
from src.followup import RequirementMemory
from src.formatting import format_matches
from src.http_client import PoliteSession
from src.matching import MatchingEngine
from src.models import Direction, PropertyType
from src.parsing.llm import LLMParser
from src.scrapers.aqar import AqarScraper
from src.scrapers.bayut_api import BayutApiScraper
from src.scrapers.wasalt_api import WasaltApiScraper
from src.storage import Database
from search import run_search

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)-7s %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("telegram")

if hasattr(sys.stdout, "reconfigure"):        # Arabic on a cp1252 console
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8"))
tg_cfg = cfg.get("telegram", {}) or {}

API = "https://api.telegram.org/bot{token}/{method}"
TELEGRAM_LIMIT = 4096            # hard cap on one message, in characters

engine = MatchingEngine(cfg)
parser = LLMParser(cfg)
chat = ChatResponder(cfg)
pending = RequirementMemory(tg_cfg.get("followup_ttl_minutes", 30))

# One lock per chat: a person firing three messages in a row gets them answered
# in order, while a different person is served in parallel.
_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


def _chat_lock(chat_id: int) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(chat_id, threading.Lock())


# ----------------------------------------------------------------------
# Telegram plumbing


class Telegram:
    def __init__(self, token: str, timeout: int = 30):
        self.token = token
        self.timeout = timeout
        self.session = requests.Session()

    def _call(self, method: str, **params) -> Optional[dict]:
        try:
            r = self.session.post(API.format(token=self.token, method=method),
                                  json=params, timeout=self.timeout + 15)
        except requests.RequestException as exc:
            log.error("%s failed: %s", method, exc)
            return None
        if r.status_code != 200:
            log.error("%s -> %s: %s", method, r.status_code, r.text[:200])
            return None
        return r.json().get("result")

    def me(self) -> Optional[dict]:
        return self._call("getMe")

    def updates(self, offset: int) -> list[dict]:
        out = self._call("getUpdates", offset=offset, timeout=self.timeout,
                         allowed_updates=["message"])
        return out or []

    def typing(self, chat_id: int) -> None:
        self._call("sendChatAction", chat_id=chat_id, action="typing")

    def send(self, chat_id: int, text: str,
             reply_to: Optional[int] = None) -> bool:
        """Telegram rejects anything over 4096 chars, so split on line breaks."""
        ok = True
        for chunk in _split(text, TELEGRAM_LIMIT):
            params = {"chat_id": chat_id, "text": chunk,
                      "disable_web_page_preview": True}
            if reply_to:
                params["reply_to_message_id"] = reply_to
                reply_to = None            # only the first chunk is a reply
            ok = self._call("sendMessage", **params) is not None and ok
        return ok


def _split(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:           # a single monstrous line
            parts.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) + 1 > limit:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts


# ----------------------------------------------------------------------
# Answering


HELP = (
    "أرسل طلبك وأبحث لك في عقار ووصلت.\n"
    "مثال: مطلوب أرض سكنية في جدة - حي الشاطئ - 500 إلى 700م - حتى 2 مليون.\n\n"
    "تقدر تسأل عادي وأجاوبك."
)


def _is_greeting(text: str) -> bool:
    greetings = ("سلام", "مرحب", "هلا", "أهلا", "اهلا", "صباح", "مساء", "هاي",
                 "حياك", "شكرا", "شكراً", "hi", "hello", "hey", "salam",
                 "thanks", "thank you")
    low = text.strip().lower()
    return len(low) <= 40 and any(g in low for g in greetings)


def answer(tg: Telegram, chat_id: int, user_id: int, text: str,
           message_id: Optional[int] = None, who: Optional[dict] = None) -> None:
    """One message in, one reply out. Never raises - the poll loop must live."""
    sender = str(user_id)
    contact = f"telegram:{user_id}"
    who = who or {}
    handle = who.get("username") or ""
    display = " ".join(p for p in (who.get("first_name"), who.get("last_name")) if p)

    db = Database(str(ROOT / cfg["storage"]["db_path"]))

    def record(role: str, body: str, kind: str = "chat",
               requirement_uid: str = "", match_count: Optional[int] = None) -> None:
        db.log_message(contact, role, body, channel="telegram",
                       chat_id=str(chat_id), kind=kind,
                       requirement_uid=requirement_uid, match_count=match_count,
                       handle=handle, display_name=display)

    def respond(body: str, kind: str = "chat", requirement_uid: str = "",
                match_count: Optional[int] = None) -> None:
        tg.send(chat_id, body, reply_to=message_id)
        record("assistant", body, kind, requirement_uid, match_count)

    try:
        if text.startswith("/"):
            command = text.split()[0].lstrip("/").split("@")[0].lower()
            if command in ("start", "help"):
                record("user", text, "command")
                respond(HELP, "command")
                return
            if command == "reset":
                chat.forget(sender)
                pending.forget(contact)
                record("user", text, "command")
                respond("بدينا من جديد ✅", "command")
                return

        record("user", text)

        # After a restart the in-memory thread is empty; refill it from disk so
        # the person does not have to re-explain what they are looking for.
        chat.seed(sender, db.history(contact, chat.history_turns))

        tg.typing(chat_id)
        parsed = parser.parse(text, sender, "")

        if parsed.direction is Direction.SUPPLY:
            respond(chat.reply(text, sender, FALLBACK_OFFER))
            return

        # Carry forward what they already told us. "الرياض" then "شقة" is one
        # طلب in two messages, not an apartment search with no city.
        req = pending.update(contact, parsed)
        db.save_requirement(req)

        if not followup.ready(req):
            gaps = followup.missing(req)
            fallback = (FALLBACK_GREETING if _is_greeting(text)
                        else f"محتاج {' و'.join(gaps)} عشان أبحث لك."
                        if gaps else FALLBACK_UNCLEAR)
            respond(chat.reply(text, sender, fallback))
            return

        # A real طلب. This is the slow path - scraping two portals takes
        # seconds, so keep the typing indicator alive while it runs.
        stop = threading.Event()
        threading.Thread(target=_keep_typing, args=(tg, chat_id, stop),
                         daemon=True).start()
        try:
            session = PoliteSession(cfg)
            aqar = AqarScraper(session, cfg["sources"]["aqar"])
            wasalt = WasaltApiScraper(session, cfg["sources"]["wasalt"])
            matches, fetched = run_search(
                req, aqar, wasalt, db, engine,
                pages=cfg["sources"]["aqar"].get("pages", 3),
                bayut=_bayut(session), cfg=cfg)
        finally:
            stop.set()

        min_score = tg_cfg.get("min_score", 0.6)
        top = [m for m in matches if m.score >= min_score]
        reply = format_matches(req, top, tg_cfg.get("max_matches", 5),
                               personal=True)
        log.info("chat=%s fetched=%d matched=%d sent=%d",
                 chat_id, fetched, len(matches), len(top))

        respond(reply, "search", req.uid, len(top))
        chat.remember(sender, "user", text)
        chat.remember(sender, "assistant", reply)
    except Exception as exc:                                   # noqa: BLE001
        log.exception("failed to answer chat=%s: %s", chat_id, exc)
        respond("صار خطأ عندي أثناء البحث. جرب مرة ثانية بعد شوي.", "error")
    finally:
        db.close()


def _bayut(session) -> Optional[BayutApiScraper]:
    """Third portal, only when switched on in config."""
    bayut_cfg = cfg["sources"].get("bayut") or {}
    if not bayut_cfg.get("enabled"):
        return None
    return BayutApiScraper(session, bayut_cfg)


def _keep_typing(tg: Telegram, chat_id: int, stop: threading.Event) -> None:
    """Telegram clears the indicator after ~5s; a search takes longer."""
    while not stop.wait(4):
        tg.typing(chat_id)


# ----------------------------------------------------------------------


def main() -> None:
    token = os.environ.get(tg_cfg.get("token_env", "TELEGRAM_BOT_TOKEN"), "")
    if not token:
        sys.exit("TELEGRAM_BOT_TOKEN is not set. Get one from @BotFather, then:"
                 "\n  setx TELEGRAM_BOT_TOKEN \"123456:ABC...\"")

    tg = Telegram(token, timeout=tg_cfg.get("poll_timeout", 30))
    me = tg.me()
    if not me:
        sys.exit("Telegram rejected the token. Check it with @BotFather.")
    log.info("connected as @%s (%s)", me.get("username"), me.get("id"))
    log.info("chat backend: %s", chat.model if chat.live else "OFF (fixed replies)")

    groups_ok = tg_cfg.get("reply_in_groups", False)
    allow = {str(a) for a in (tg_cfg.get("allowed_users") or []) if str(a).strip()}
    if allow:
        log.info("restricted to %d user id(s)", len(allow))

    pool = ThreadPoolExecutor(max_workers=tg_cfg.get("workers", 4))
    offset = 0

    while True:
        try:
            batch = tg.updates(offset)
        except KeyboardInterrupt:
            raise
        except Exception as exc:                               # noqa: BLE001
            log.error("poll failed: %s - retrying in 5s", exc)
            time.sleep(5)
            continue

        for update in batch:
            offset = update["update_id"] + 1
            msg = update.get("message") or {}
            text = (msg.get("text") or "").strip()
            chat_info = msg.get("chat") or {}
            chat_id = chat_info.get("id")
            user = msg.get("from") or {}

            if not text or chat_id is None or user.get("is_bot"):
                continue
            if chat_info.get("type") != "private" and not groups_ok:
                continue
            if allow and str(user.get("id")) not in allow:
                log.info("ignored user %s (not in allowed_users)", user.get("id"))
                continue

            def task(chat_id=chat_id, user_id=user.get("id"), text=text,
                     message_id=msg.get("message_id"), who=user):
                with _chat_lock(chat_id):
                    answer(tg, chat_id, user_id, text, message_id, who)

            pool.submit(task)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nstopped.")
