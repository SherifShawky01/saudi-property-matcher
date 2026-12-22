"""
Natural replies for direct messages.

The group flow is machine-shaped: a طلب comes in, it is parsed, matches go out.
A private chat is not that. Someone writes "السلام عليكم" and waits, or asks
"عندك شقق في جدة؟" without writing a proper طلب. Answering those with a parser
error is how a bot gets muted.

So the DM path splits:

  * The message parses as a طلب with a known property type -> the normal
    search runs and the matches are the reply. Nothing here is involved.
  * Anything else - greeting, question, half a طلب, an عرض - comes here and
    gets an answer written by the LLM, with the last few turns of that
    person's chat for context.

Provider and credentials are shared with `llm:` in config.yaml, but the switch
is separate (`chat.enabled`): parsing every group message with an LLM and
holding a conversation are different costs and different decisions.

With no API key, this degrades to fixed Arabic replies rather than silence.
"""

from __future__ import annotations

import logging
import os
from collections import deque
from typing import Optional

import requests

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """أنت مساعد عقاري سعودي تردّ على رسائل واتساب خاصة.

مهمتك:
- تبحث عن عروض عقارية مطابقة لطلب العميل في عقار (aqar.fm) ووصلت (wasalt.com).
- تردّ بالعربية بلهجة مهنية مختصرة، بنفس أسلوب المحادثة في واتساب.

قواعد:
- التحية تُقابَل بتحية قصيرة وسؤال عن المطلوب. لا تُلقي محاضرة.
- إذا كان السؤال عقارياً لكن ناقص التفاصيل، اطلب الناقص فقط: نوع العقار، \
المدينة، الحي، المساحة، الميزانية. لا تطلب كل شيء مرة واحدة إذا كان بعضه معروفاً.
- لا تخترع عروضاً ولا أسعاراً ولا أرقام تواصل أبداً. العروض تصل من البحث \
في رسالة منفصلة، وليس منك.
- إذا كان السؤال خارج العقار، اعتذر بسطر واحد ووجّه المحادثة للعقار.
- لا تَعِد بمتابعة أو باتصال لاحق. أنت تردّ الآن فقط.
- ردّ بثلاثة أسطر كحد أقصى، وبدون قوائم إلا إذا كان السؤال يستدعيها.
- إذا كتب العميل بالإنجليزية، ردّ بالإنجليزية."""

# Used when no LLM is configured. Deliberately still useful: they tell the
# sender what this thing wants, which is the only thing a canned reply can do.
FALLBACK_GREETING = (
    "هلا بك 👋 أرسل طلبك وأبحث لك عن عروض مطابقة.\n"
    "مثال: مطلوب أرض سكنية في جدة - حي الشاطئ - 500 إلى 700م - حتى 2 مليون."
)
FALLBACK_UNCLEAR = (
    "لم أفهم الطلب. اكتب نوع العقار والمدينة والحي والميزانية.\n"
    "مثال: مطلوب أرض سكنية في جدة - حي الشاطئ - حتى 2 مليون."
)
FALLBACK_OFFER = (
    "تم استلام العرض وتسجيله. أرسل طلبك (مطلوب ...) للبحث عن عروض مطابقة."
)


class ChatResponder:
    """Short-memory conversational replies, provider-agnostic."""

    def __init__(self, cfg: dict):
        chat_cfg = cfg.get("chat", {}) or {}
        llm_cfg = cfg.get("llm", {}) or {}

        self.enabled: bool = chat_cfg.get("enabled", True)
        self.provider: str = chat_cfg.get("provider") or llm_cfg.get("provider", "anthropic")
        self.model: str = chat_cfg.get("model") or llm_cfg.get("model", "claude-sonnet-5")
        self.max_tokens: int = chat_cfg.get("max_tokens", 400)
        self.system: str = chat_cfg.get("system_prompt") or SYSTEM_PROMPT
        self.history_turns: int = chat_cfg.get("history_turns", 6)
        self.api_key: Optional[str] = os.getenv(
            chat_cfg.get("api_key_env") or llm_cfg.get("api_key_env", "ANTHROPIC_API_KEY")
        )

        # Any OpenAI-shaped server: vLLM, LM Studio, OpenRouter. Plain
        # HTTP rather than the openai SDK, so it is one dependency fewer and
        # the base URL is not fighting the SDK's own env vars.
        self.base_url: str = (chat_cfg.get("base_url")
                              or llm_cfg.get("base_url", "")).rstrip("/")
        self.timeout: int = chat_cfg.get("timeout_seconds", 180)

        self._client = None
        self._history: dict[str, deque] = {}

        if self.enabled and not self.api_key:
            log.warning("chat.enabled is true but no API key in env - "
                        "falling back to fixed replies")

    # ------------------------------------------------------------------

    @property
    def live(self) -> bool:
        """True when a real model answers; False means canned replies."""
        return bool(self.enabled and self.api_key)

    def remember(self, sender: str, role: str, text: str) -> None:
        """Record a turn so the search results are part of the context too."""
        if not sender or not text:
            return
        hist = self._history.setdefault(sender, deque(maxlen=self.history_turns * 2))
        hist.append({"role": role, "content": text})

    def seed(self, sender: str, turns: list[dict]) -> None:
        """
        Restore a conversation from storage on the first message after a
        restart. Only fills an empty thread - live memory is already newer than
        anything on disk, and re-seeding it would duplicate every turn.
        """
        if not sender or not turns or self._history.get(sender):
            return
        hist = deque(maxlen=self.history_turns * 2)
        for turn in turns[-self.history_turns * 2:]:
            if turn.get("role") and turn.get("content"):
                hist.append({"role": turn["role"], "content": turn["content"]})
        if hist:
            self._history[sender] = hist

    def forget(self, sender: str) -> None:
        self._history.pop(sender, None)

    # ------------------------------------------------------------------

    def reply(self, text: str, sender: str = "", fallback: str = "") -> str:
        """
        Answer one direct message. Never raises - a chat that 500s is worse
        than a chat that repeats itself, so any failure returns `fallback`.
        """
        canned = fallback or FALLBACK_UNCLEAR
        if not self.live:
            return canned

        messages = list(self._history.get(sender, []))
        messages.append({"role": "user", "content": text})

        try:
            out = (self._call(messages) or "").strip()
        except Exception as exc:                              # noqa: BLE001
            log.error("chat reply failed (%s) - using fixed reply", exc)
            return canned

        if not out:
            return canned

        self.remember(sender, "user", text)
        self.remember(sender, "assistant", out)
        return out

    # ------------------------------------------------------------------

    def _call(self, messages: list[dict]) -> Optional[str]:
        if self.provider in ("openai_compat", "custom"):
            return self._call_openai_compatible(messages)
        if self.provider == "anthropic":
            return self._call_anthropic(messages)
        return self._call_openai(messages)

    def _call_openai_compatible(self, messages: list[dict]) -> Optional[str]:
        """Any server speaking POST {base_url}/v1/chat/completions."""
        if not self.base_url:
            raise RuntimeError("chat.base_url is required for this provider")
        resp = requests.post(
            f"{self.base_url}/v1/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"},
            json={
                "model": self.model,
                "messages": [{"role": "system", "content": self.system}] + messages,
                "stream": False,
            },
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"{resp.status_code}: {resp.text[:200]}")
        return resp.json()["choices"][0]["message"]["content"]

    def _call_anthropic(self, messages: list[dict]) -> Optional[str]:
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic(api_key=self.api_key)
        resp = self._client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=self.system,
            messages=messages,
        )
        return resp.content[0].text

    def _call_openai(self, messages: list[dict]) -> Optional[str]:
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(api_key=self.api_key)
        resp = self._client.chat.completions.create(
            model=self.model,
            max_tokens=self.max_tokens,
            messages=[{"role": "system", "content": self.system}] + messages,
        )
        return resp.choices[0].message.content
