#!/usr/bin/env python3
"""
Ingest service: WhatsApp group or direct message in, private chat out.

    pip install fastapi uvicorn
    python service.py                  # http://127.0.0.1:8000

    POST /ingest   {"text": "مطلوب ارض ...", "sender": "+9665...",
                    "group": "عقارات جدة", "timestamp": "..."}
      -> parses the طلب, searches both portals, returns the top matches,
         and pushes them to your private chat via the outbound webhook.

    GET  /health
    GET  /recent?limit=20

WHY A WEBHOOK AND NOT A WHATSAPP CLIENT
---------------------------------------
This service never touches WhatsApp itself. It speaks plain JSON at both ends,
and you connect whichever bridge you choose. That is a deliberate boundary, for
two reasons:

1. Meta's official WhatsApp Business / Cloud API CANNOT read group messages.
   It exists for 1:1 business-to-customer threads. Every route that can read a
   group (Baileys, WPPConnect, whatsapp-web.js, Green API) works by driving the
   WhatsApp Web protocol, which breaches WhatsApp's Terms of Service and does
   get numbers banned. That is a decision with real consequences for your
   number, so it stays yours to make and yours to run - and the QR pairing is
   done on your phone, not here.

2. When a bridge does get banned or break, you change one URL.

SAFETY PROPERTIES THAT ARE NOT ACCIDENTAL
-----------------------------------------
* A طلب read from a GROUP is answered to `whatsapp.destination` only - never
  back into the source group. A bot answering every طلب in a broker group is
  spam and will get you removed.
* A طلب that arrives as a DIRECT message is answered to that sender, in their
  own thread - they wrote to the bot, so the reply belongs there. Turn this off
  with `whatsapp.reply_to_private_senders: false`.
* `allowed_groups` acts as an allowlist; unlisted groups are ignored.
  `allowed_senders` does the same for direct messages (empty = anyone).
* Each message is processed once (hash of the text), each match notified once.
* Offers (عرض) are stored but never answered - only طلبات trigger a search.
"""

from __future__ import annotations

import hashlib
import logging
import sys
from pathlib import Path
from typing import Optional

import yaml

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

# Before anything reads os.environ - the parser and the chat responder both
# resolve their API keys at construction, at import time.
try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:                                    # pragma: no cover
    pass

try:
    from fastapi import FastAPI, HTTPException
    from pydantic import BaseModel
except ImportError:                                    # pragma: no cover
    print("pip install fastapi uvicorn", file=sys.stderr)
    raise

from src import followup
from src.chat import (ChatResponder, FALLBACK_GREETING, FALLBACK_OFFER,
                      FALLBACK_UNCLEAR)
from src.followup import RequirementMemory
from src.http_client import PoliteSession
from src.matching import MatchingEngine
from src.models import Direction, PropertyType
from src.notify import Notifier
from src.parsing.llm import LLMParser
from src.scrapers.aqar import AqarScraper
from src.scrapers.bayut_api import BayutApiScraper
from src.scrapers.wasalt_api import WasaltApiScraper
from src.storage import Database
from search import run_search

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)-7s %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("service")

cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8"))
app = FastAPI(title="نظام المطابقة العقارية", version="1.0")

notifier = Notifier(cfg)
engine = MatchingEngine(cfg)
parser = LLMParser(cfg)
chat = ChatResponder(cfg)
pending = RequirementMemory(
    (cfg.get("whatsapp", {}) or {}).get("followup_ttl_minutes", 30))
_seen: set[str] = set()


class IncomingMessage(BaseModel):
    """
    Deliberately permissive.

    Every WhatsApp bridge names these fields differently - OpenClaw, Baileys,
    WPPConnect and n8n all disagree on whether the body is `text`, `body`,
    `message` or `content`, and whether the room is `group`, `chat`, `chatId`
    or `conversation`. Accepting all of them means switching bridge is a config
    change rather than a code change, which is the whole point of keeping the
    WhatsApp connection outside this service.
    """
    model_config = {"extra": "allow"}

    text: Optional[str] = None
    body: Optional[str] = None
    message: Optional[str] = None
    content: Optional[str] = None

    sender: Optional[str] = None
    from_: Optional[str] = None
    author: Optional[str] = None

    group: Optional[str] = None
    chat: Optional[str] = None
    chatId: Optional[str] = None
    conversation: Optional[str] = None

    isGroup: Optional[bool] = None
    is_group: Optional[bool] = None
    group_chat: Optional[bool] = None

    id: Optional[str] = None
    messageId: Optional[str] = None
    message_id: Optional[str] = None

    timestamp: Optional[str] = None

    def body_text(self) -> str:
        for v in (self.text, self.body, self.message, self.content):
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    def who(self) -> str:
        for v in (self.sender, self.from_, self.author):
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    def room(self) -> str:
        for v in (self.group, self.chat, self.chatId, self.conversation):
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    def msg_id(self) -> str:
        for v in (self.id, self.messageId, self.message_id):
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    def from_group(self) -> bool:
        """
        Group or 1:1? Bridges disagree, so try in order of how trustworthy the
        signal is: an explicit boolean, then the JID suffix (@g.us is a group,
        @s.whatsapp.net / @c.us / @lid is a person), and only then the fallback
        for bridges that send a human-readable room name - there, a room that
        is just the sender again is a private chat.
        """
        for flag in (self.isGroup, self.is_group, self.group_chat):
            if isinstance(flag, bool):
                return flag

        room = self.room()
        if not room:
            return False
        if room.endswith("@g.us"):
            return True
        if room.endswith(("@s.whatsapp.net", "@c.us", "@lid", "@broadcast")):
            return False
        return _bare(room) != _bare(self.who())


def _bare(jid: str) -> str:
    """`9665XXXXXXXX@s.whatsapp.net:12` -> `9665XXXXXXXX`."""
    return jid.split("@", 1)[0].split(":", 1)[0].strip()


def _allowed(group: str) -> bool:
    allow = (cfg.get("whatsapp", {}) or {}).get("allowed_groups") or []
    if not allow:                    # empty list = accept everything
        return True
    return any(a.strip() and a.strip() in group for a in allow)


def _allowed_sender(sender: str) -> bool:
    """Who may DM the bot. Empty allowlist = anyone."""
    allow = (cfg.get("whatsapp", {}) or {}).get("allowed_senders") or []
    if not allow:
        return True
    bare = _bare(sender)
    return any(str(a).strip() and _bare(str(a)) == bare for a in allow)


def _dedupe_key(msg: IncomingMessage, text: str,
                reply_to: Optional[str], direct: bool) -> str:
    """
    What counts as "the same message, again".

    A bridge that retries a webhook sends the identical message id, so that is
    the honest key when one is supplied. Without an id, a group falls back to
    hashing the text - a broker re-posting the same طلب does not need a second
    search. A private chat does NOT fall back: people repeat themselves in
    conversation ("هلا" twice is two greetings), and going silent on the second
    one reads as a broken bot.
    """
    mid = msg.msg_id()
    if mid:
        return hashlib.sha1(mid.encode("utf-8")).hexdigest()[:16]
    if direct:
        return ""
    return hashlib.sha1(f"{msg.room()}\n{reply_to or ''}\n{text}"
                        .encode("utf-8")).hexdigest()[:16]


GREETINGS = ("سلام", "مرحب", "هلا", "أهلا", "اهلا", "صباح", "مساء", "هاي",
             "حياك", "يعطيك", "شكرا", "شكراً", "hi", "hello", "hey", "salam",
             "thanks", "thank you")


def _is_greeting(text: str) -> bool:
    """Only picks the right canned reply when no LLM is configured."""
    low = text.strip().lower()
    return len(low) <= 40 and any(g in low for g in GREETINGS)


def _chat_reply(text: str, to: Optional[str], fallback: str, db=None,
                contact: str = "") -> str:
    """Write one conversational answer into a private thread."""
    if db is not None and contact:
        chat.seed(to or "", db.history(contact, chat.history_turns))
    reply = chat.reply(text, sender=to or "", fallback=fallback)
    notifier.send(reply, to=to)
    if db is not None and contact:
        db.log_message(contact, "assistant", reply, channel="whatsapp",
                       chat_id=to or "", kind="chat")
    return reply


@app.get("/health")
def health() -> dict:
    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    stats = db.stats()
    db.close()
    return {"ok": True, "notifier": notifier.enabled, "db": stats,
            "processed_this_run": len(_seen)}


@app.post("/ingest")
def ingest(msg: IncomingMessage) -> dict:
    text = msg.body_text()
    if not text:
        raise HTTPException(status_code=422,
                            detail="no message body found (tried text/body/message/content)")

    wa = cfg.get("whatsapp", {}) or {}
    direct = not msg.from_group()

    if direct:
        if not wa.get("reply_to_private_senders", True):
            return {"status": "ignored", "reason": "private replies disabled"}
        if not _allowed_sender(msg.who()):
            return {"status": "ignored", "reason": "sender not in allowed_senders"}
    elif not _allowed(msg.room()):
        return {"status": "ignored", "reason": "group not in allowed_groups"}

    # A private answer goes back to whoever wrote; a group طلب still goes to
    # the configured destination, never into the group.
    reply_to = _bare(msg.who()) if direct else None
    if direct and not reply_to:
        raise HTTPException(status_code=422,
                            detail="direct message with no sender to reply to")

    key = _dedupe_key(msg, text, reply_to, direct)
    if key:
        if key in _seen:
            return {"status": "duplicate", "uid": key}
        _seen.add(key)

    req = parser.parse(text, msg.who(), msg.timestamp or "")

    db = Database(str(ROOT / cfg["storage"]["db_path"]))

    # Every inbound message is kept, group or private - `requirements` only
    # holds the ones that parsed as a طلب, which is not the same as a record of
    # who said what.
    contact = f"whatsapp:{_bare(msg.who())}" if msg.who() else ""
    if contact:
        db.log_message(contact, "user", text, channel="whatsapp",
                       chat_id=msg.room() or reply_to or "",
                       kind="chat" if direct else "group")

    if req.direction is Direction.SUPPLY:
        db.save_requirement(req)
        if direct:
            _chat_reply(text, reply_to, FALLBACK_OFFER, db, contact)
        db.close()
        return {"status": "stored", "kind": "عرض", "uid": req.uid,
                "note": "offers are recorded, not answered"}

    # A private chat builds one طلب across several messages; a group message
    # stands alone, since consecutive lines there come from different people.
    if direct and contact:
        req = pending.update(contact, req)
    db.save_requirement(req)

    if not followup.ready(req):
        # Not enough to search on. In a group that is the end of it; in a
        # private chat there is a person waiting, so ask for what is missing.
        if direct:
            gaps = followup.missing(req)
            fallback = (FALLBACK_GREETING if _is_greeting(text)
                        else f"محتاج {' و'.join(gaps)} عشان أبحث لك."
                        if gaps else FALLBACK_UNCLEAR)
            reply = _chat_reply(text, reply_to, fallback, db, contact)
            db.close()
            return {"status": "chatted", "uid": req.uid,
                    "confidence": req.confidence, "reply": reply}
        db.close()
        return {"status": "unparsed", "uid": req.uid,
                "confidence": req.confidence}

    session = PoliteSession(cfg)
    aqar = AqarScraper(session, cfg["sources"]["aqar"])
    wasalt = WasaltApiScraper(session, cfg["sources"]["wasalt"])
    bayut_cfg = cfg["sources"].get("bayut") or {}
    bayut = BayutApiScraper(session, bayut_cfg) if bayut_cfg.get("enabled") else None

    matches, fetched = run_search(req, aqar, wasalt, db, engine,
                                  pages=cfg["sources"]["aqar"].get("pages", 3),
                                  bayut=bayut, cfg=cfg)
    def _log_turn(delivered: str) -> None:
        """Keep the results in the thread's history so follow-ups make sense."""
        chat.remember(reply_to, "user", text)
        chat.remember(reply_to, "assistant", delivered)
        if contact:
            db.log_message(contact, "assistant", delivered, channel="whatsapp",
                           chat_id=reply_to or "", kind="search",
                           requirement_uid=req.uid)

    sent = notifier.notify_matches(req, matches, db,
                                   to=reply_to, always_reply=direct,
                                   on_sent=_log_turn if direct else None)
    db.close()

    return {
        "status": "matched",
        "direct": direct,
        "replied_to": reply_to or notifier.destination,
        "uid": req.uid,
        "confidence": req.confidence,
        "city": req.city,
        "districts": req.districts,
        "fetched": fetched,
        "matches": [m.to_dict() for m in matches],
        "notified": sent,
        "http": session.report(),
    }


@app.get("/recent")
def recent(limit: int = 20) -> dict:
    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    rows = db.conn.execute(
        "SELECT r.uid, r.raw_text, r.city, r.confidence, "
        "       (SELECT COUNT(*) FROM matches m WHERE m.requirement_uid = r.uid) "
        "FROM requirements r ORDER BY rowid DESC LIMIT ?", (limit,)).fetchall()
    db.close()
    return {"requirements": [
        {"uid": r[0], "text": " ".join((r[1] or "").split())[:120],
         "city": r[2], "confidence": r[3], "matches": r[4]} for r in rows]}


if __name__ == "__main__":
    import uvicorn
    wa = cfg.get("whatsapp", {}) or {}
    uvicorn.run(app, host=wa.get("host", "127.0.0.1"), port=wa.get("port", 8000))
