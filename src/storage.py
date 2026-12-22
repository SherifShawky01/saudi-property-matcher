"""
SQLite persistence.

PostgreSQL is the intended production store. SQLite keeps the PoC runnable
with zero setup while using plain portable SQL, so the migration is a
connection-string change plus swapping INSERT OR REPLACE for
INSERT ... ON CONFLICT DO UPDATE.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Iterable, Optional

from .models import Listing, Match, PropertyType, Requirement, Transaction

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    uid            TEXT PRIMARY KEY,
    source         TEXT NOT NULL,
    external_id    TEXT NOT NULL,
    url            TEXT,
    title          TEXT,
    description    TEXT,
    property_type  TEXT,
    transaction_kind TEXT,
    price          REAL,
    currency       TEXT,
    area_sqm       REAL,
    price_per_sqm  REAL,
    city           TEXT,
    district       TEXT,
    territory      TEXT,
    street         TEXT,
    latitude       REAL,
    longitude      REAL,
    street_width   REAL,
    facing         TEXT,
    bedrooms       INTEGER,
    is_commercial  INTEGER,
    advertiser_name    TEXT,
    advertiser_role    TEXT,
    advertiser_company TEXT,
    rega_license       TEXT,
    phone              TEXT,
    phone_manual       TEXT,
    scraped_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_listings_lookup
    ON listings(city, district, property_type, transaction_kind);
CREATE INDEX IF NOT EXISTS idx_listings_area  ON listings(area_sqm);
CREATE INDEX IF NOT EXISTS idx_listings_price ON listings(price);

CREATE TABLE IF NOT EXISTS requirements (
    uid            TEXT PRIMARY KEY,
    raw_text       TEXT,
    direction      TEXT,
    property_type  TEXT,
    transaction_kind TEXT,
    city           TEXT,
    districts      TEXT,
    area_min       REAL,
    area_max       REAL,
    price_min      REAL,
    price_max      REAL,
    bedrooms       INTEGER,
    is_commercial  INTEGER,
    cash_only      INTEGER,
    direct_only    INTEGER,
    notes          TEXT,
    sender         TEXT,
    received_at    TEXT,
    confidence     REAL,
    parsed_by      TEXT
);

CREATE TABLE IF NOT EXISTS matches (
    requirement_uid TEXT,
    listing_uid     TEXT,
    score           REAL,
    breakdown       TEXT,
    reasons         TEXT,
    notified        INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (requirement_uid, listing_uid)
);

-- Everything anyone has ever said to the bot, and everything it said back.
-- `requirements` only keeps the messages that parsed as a طلب; this keeps the
-- whole thread, which is what you need to see why someone went quiet, and what
-- restores context after a restart.
CREATE TABLE IF NOT EXISTS contacts (
    contact_id    TEXT PRIMARY KEY,   -- "telegram:12345", "whatsapp:9665..."
    channel       TEXT,
    handle        TEXT,               -- @username, phone number
    display_name  TEXT,
    first_seen    TEXT DEFAULT CURRENT_TIMESTAMP,
    last_seen     TEXT DEFAULT CURRENT_TIMESTAMP,
    message_count INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS conversation (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id      TEXT NOT NULL,
    channel         TEXT,
    chat_id         TEXT,
    role            TEXT NOT NULL,    -- user | assistant
    text            TEXT,
    kind            TEXT,             -- chat | search | command | error
    requirement_uid TEXT,
    match_count     INTEGER,
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_conversation_contact
    ON conversation(contact_id, id);
CREATE INDEX IF NOT EXISTS idx_conversation_time ON conversation(created_at);
"""


class Database:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------------

    def save_listings(self, listings: Iterable[Listing]) -> int:
        listings = list(listings)

        # INSERT OR REPLACE rewrites the whole row, and the scraper never
        # supplies phone_manual - so without this, every re-crawl silently
        # erases numbers a broker confirmed by hand. Carry them forward.
        if listings:
            uids = [l.uid for l in listings]
            kept = {}
            for chunk in range(0, len(uids), 500):
                part = uids[chunk:chunk + 500]
                q = ",".join("?" * len(part))
                for uid, num in self.conn.execute(
                        f"SELECT uid, phone_manual FROM listings "
                        f"WHERE uid IN ({q}) AND phone_manual IS NOT NULL "
                        f"AND phone_manual != ''", part):
                    kept[uid] = num
            for l in listings:
                if not l.phone_manual and l.uid in kept:
                    l.phone_manual = kept[l.uid]

        rows = [(
            l.uid, l.source, l.external_id, l.url, l.title, l.description,
            l.property_type.value, l.transaction.value, l.price, l.currency,
            l.area_sqm, l.price_per_sqm, l.city, l.district, l.territory,
            l.street, l.latitude, l.longitude, l.street_width, l.facing,
            l.bedrooms, int(l.is_commercial), l.advertiser_name, l.advertiser_role,
            l.advertiser_company, l.rega_license, l.phone, l.phone_manual,
            l.scraped_at,
        ) for l in listings]

        if not rows:
            return 0

        # INSERT OR REPLACE would blank phone_manual on every re-crawl, since
        # the scraper never supplies it. Preserve it explicitly.
        self.conn.executemany(
            "INSERT OR REPLACE INTO listings VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        self.conn.commit()
        return len(rows)

    def is_notified(self, req_uid: str, listing_uid: str) -> bool:
        row = self.conn.execute(
            "SELECT notified FROM matches WHERE requirement_uid = ? "
            "AND listing_uid = ?", (req_uid, listing_uid)).fetchone()
        return bool(row and row[0])

    def mark_notified(self, req_uid: str, listing_uid: str) -> None:
        self.conn.execute(
            "UPDATE matches SET notified = 1 WHERE requirement_uid = ? "
            "AND listing_uid = ?", (req_uid, listing_uid))
        self.conn.commit()

    def set_phone(self, uid: str, number: str) -> bool:
        """Record a number a broker confirmed by opening the listing."""
        cur = self.conn.execute(
            "UPDATE listings SET phone_manual = ? WHERE uid = ?", (number, uid))
        self.conn.commit()
        return cur.rowcount > 0

    def save_requirement(self, req: Requirement) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO requirements VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (req.uid, req.raw_text, req.direction.value, req.property_type.value,
             req.transaction.value, req.city, json.dumps(req.districts, ensure_ascii=False),
             req.area_min, req.area_max, req.price_min, req.price_max, req.bedrooms,
             int(req.is_commercial), int(req.cash_only), int(req.direct_only),
             json.dumps(req.notes, ensure_ascii=False), req.sender, req.received_at,
             req.confidence, req.parsed_by),
        )
        self.conn.commit()

    def save_matches(self, matches: Iterable[Match]) -> int:
        rows = [(m.requirement_uid, m.listing.uid, m.score,
                 json.dumps(m.breakdown), json.dumps(m.reasons, ensure_ascii=False))
                for m in matches]
        if not rows:
            return 0
        self.conn.executemany(
            "INSERT OR REPLACE INTO matches "
            "(requirement_uid, listing_uid, score, breakdown, reasons) "
            "VALUES (?,?,?,?,?)", rows)
        self.conn.commit()
        return len(rows)

    # ------------------------------------------------------------------

    def load_listings(
        self,
        city: str = "",
        property_type: Optional[PropertyType] = None,
        transaction: Optional[Transaction] = None,
    ) -> list[Listing]:
        sql = "SELECT * FROM listings WHERE 1=1"
        params: list = []
        if city:
            sql += " AND city LIKE ?"
            params.append(f"%{city}%")
        if property_type and property_type is not PropertyType.UNKNOWN:
            sql += " AND property_type = ?"
            params.append(property_type.value)
        if transaction and transaction is not Transaction.UNKNOWN:
            sql += " AND transaction_kind = ?"
            params.append(transaction.value)

        return [self._row_to_listing(r)
                for r in self.conn.execute(sql, params).fetchall()]

    @staticmethod
    def _row_to_listing(r: sqlite3.Row) -> Listing:
        return Listing(
            source=r["source"], external_id=r["external_id"], url=r["url"] or "",
            title=r["title"] or "", description=r["description"] or "",
            property_type=PropertyType(r["property_type"]),
            transaction=Transaction(r["transaction_kind"]),
            price=r["price"], currency=r["currency"] or "SAR", area_sqm=r["area_sqm"],
            city=r["city"] or "", district=r["district"] or "",
            territory=r["territory"] or "", street=r["street"] or "",
            latitude=r["latitude"], longitude=r["longitude"],
            street_width=r["street_width"], facing=r["facing"] or "",
            bedrooms=r["bedrooms"], is_commercial=bool(r["is_commercial"]),
            advertiser_name=r["advertiser_name"] or "",
            advertiser_role=r["advertiser_role"] or "",
            advertiser_company=r["advertiser_company"] or "",
            rega_license=r["rega_license"] or "",
            phone=r["phone"] or "",
            phone_manual=r["phone_manual"] or "",
            scraped_at=r["scraped_at"] or "",
        )

    # ------------------------------------------------------------------
    # Conversations

    def log_message(self, contact_id: str, role: str, text: str,
                    channel: str = "", chat_id: str = "", kind: str = "chat",
                    requirement_uid: str = "", match_count: Optional[int] = None,
                    handle: str = "", display_name: str = "") -> None:
        """
        Append one turn. Called for every message in and every reply out.

        Never raises: losing a log line is a bad trade for dropping the reply
        the user is waiting on, so failures are logged and swallowed.
        """
        try:
            self.conn.execute(
                "INSERT INTO conversation (contact_id, channel, chat_id, role, "
                "text, kind, requirement_uid, match_count) VALUES (?,?,?,?,?,?,?,?)",
                (contact_id, channel, str(chat_id), role, text, kind,
                 requirement_uid or None, match_count))

            # Upsert the contact. COALESCE keeps a name we already know when a
            # later message arrives without one - Telegram omits the username
            # for people who never set one.
            self.conn.execute(
                "INSERT INTO contacts (contact_id, channel, handle, display_name, "
                "message_count) VALUES (?,?,?,?,1) "
                "ON CONFLICT(contact_id) DO UPDATE SET "
                "  last_seen = CURRENT_TIMESTAMP, "
                "  message_count = message_count + 1, "
                "  handle = COALESCE(NULLIF(excluded.handle, ''), handle), "
                "  display_name = COALESCE(NULLIF(excluded.display_name, ''), display_name)",
                (contact_id, channel, handle, display_name))
            self.conn.commit()
        except sqlite3.Error as exc:
            log.error("failed to log message for %s: %s", contact_id, exc)

    def history(self, contact_id: str, turns: int = 6) -> list[dict]:
        """
        The last `turns` exchanges as {"role", "content"}, oldest first -
        the shape a chat API wants.

        Search results are stored but left out: they are thousands of characters
        of listings that the model does not need re-sent on every message, and
        re-feeding stale prices invites it to quote them as current.
        """
        rows = self.conn.execute(
            "SELECT role, text FROM conversation WHERE contact_id = ? "
            "AND kind IN ('chat', 'command') AND text != '' "
            "ORDER BY id DESC LIMIT ?", (contact_id, turns * 2)).fetchall()
        return [{"role": r["role"], "content": r["text"]} for r in reversed(rows)]

    def contacts(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT contact_id, channel, handle, display_name, first_seen, "
            "last_seen, message_count FROM contacts "
            "ORDER BY last_seen DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def transcript(self, contact_id: str, limit: int = 200) -> list[dict]:
        """The whole thread with one person, oldest first, results included."""
        rows = self.conn.execute(
            "SELECT id, role, text, kind, match_count, created_at "
            "FROM conversation WHERE contact_id = ? ORDER BY id DESC LIMIT ?",
            (contact_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ------------------------------------------------------------------

    def stats(self) -> dict:
        c = self.conn.execute
        return {
            "listings": c("SELECT COUNT(*) FROM listings").fetchone()[0],
            "requirements": c("SELECT COUNT(*) FROM requirements").fetchone()[0],
            "matches": c("SELECT COUNT(*) FROM matches").fetchone()[0],
            "contacts": c("SELECT COUNT(*) FROM contacts").fetchone()[0],
            "messages": c("SELECT COUNT(*) FROM conversation").fetchone()[0],
            "by_source": dict(c(
                "SELECT source, COUNT(*) FROM listings GROUP BY source").fetchall()),
        }

    def close(self) -> None:
        self.conn.close()
