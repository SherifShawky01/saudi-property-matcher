"""
Outbound alerts: deliver matches to a private chat.

Provider-agnostic on purpose. This module does not know or care whether the
other end is Green API, WPPConnect, Baileys, n8n or Telegram - it POSTs

    {"to": "<destination>", "message": "<arabic text>"}

to a webhook you configure. Swapping provider is a URL change, which matters
because the unofficial WhatsApp bridges do occasionally get numbers banned and
you want that to be a config edit, not a rewrite.

Two deliberate safety properties:

  * Never replies into a group. A طلب read from a group is answered to the
    configured destination; a طلب that arrived as a direct message is answered
    to that sender's own private thread. An automated bot answering every طلب
    in a broker group is spam, gets you removed, and is not what "send to
    private" means.

  * Every match is sent at most once, tracked by matches.notified. A restart
    or a re-run does not re-blast the same listings at you.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

import requests

from .formatting import format_matches

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, cfg: dict):
        wa = cfg.get("whatsapp", {}) or {}
        self.enabled: bool = wa.get("enabled", False)
        self.webhook: str = wa.get("outbound_webhook", "")
        self.destination: str = str(wa.get("destination", ""))
        self.min_score: float = wa.get("min_score_to_notify", 0.7)
        self.max_per_message: int = wa.get("max_matches_per_message", 3)
        self.timeout: int = wa.get("timeout_seconds", 20)
        self.min_interval: float = wa.get("min_seconds_between_sends", 2.0)
        self._last_send = 0.0

        if self.enabled and not (self.webhook and self.destination):
            log.warning("whatsapp.enabled is true but outbound_webhook/destination "
                        "are not both set - notifications disabled")
            self.enabled = False

    def send(self, text: str, to: Optional[str] = None) -> bool:
        """POST one message. Returns True on success."""
        if not self.enabled:
            log.info("[notify] disabled; would have sent %d chars", len(text))
            return False

        gap = time.monotonic() - self._last_send
        if gap < self.min_interval:
            time.sleep(self.min_interval - gap)

        payload = {"to": to or self.destination, "message": text}
        try:
            r = requests.post(self.webhook, json=payload, timeout=self.timeout)
            self._last_send = time.monotonic()
            if r.status_code >= 400:
                log.error("[notify] webhook returned %s: %s",
                          r.status_code, r.text[:200])
                return False
            return True
        except requests.RequestException as exc:
            log.error("[notify] send failed: %s", exc)
            return False

    # ------------------------------------------------------------------

    def format_matches(self, req, matches, personal: bool = False) -> str:
        """Render matches for WhatsApp. See `src.formatting.format_matches`."""
        return format_matches(req, matches, self.max_per_message, personal)

    def notify_matches(self, req, matches, db=None,
                       to: Optional[str] = None,
                       always_reply: bool = False,
                       on_sent: Optional[Callable[[str], None]] = None) -> int:
        """
        Send the matches for one requirement, once.

        Filters to matches above min_score, skips any already marked notified,
        and marks what it sends.

        `to` overrides the configured destination - used when the طلب arrived
        as a direct message and the answer belongs back in that same thread.
        `always_reply` sends the "no matches" text instead of staying silent,
        which is right for a 1:1 chat where someone is waiting on an answer and
        wrong for the group feed, where silence is the polite default.
        `on_sent` receives the exact text delivered, so a caller holding a
        conversation can keep it in that thread's history.
        """
        fresh = [m for m in matches if m.score >= self.min_score]
        if db is not None:
            fresh = [m for m in fresh if not db.is_notified(req.uid, m.listing.uid)]
        personal = bool(to)
        if not fresh:
            if always_reply:
                text = self.format_matches(req, [], personal=personal)
                if self.send(text, to=to) and on_sent:
                    on_sent(text)
            return 0

        text = self.format_matches(req, fresh, personal=personal)
        ok = self.send(text, to=to)
        if ok and on_sent:
            on_sent(text)
        if ok and db is not None:
            for m in fresh[: self.max_per_message]:
                db.mark_notified(req.uid, m.listing.uid)
        return len(fresh[: self.max_per_message]) if ok else 0
