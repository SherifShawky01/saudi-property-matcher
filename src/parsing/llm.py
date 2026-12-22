"""
LLM fallback parser.

The rule parser handles the common shapes. This handles the rest: unusual
phrasing, buried constraints, messages that mix an offer and a request.
It is deliberately a *fallback*, gated on rule confidence, because an API
call per message costs money and latency that most messages do not need.

Enable in config.yaml:

    llm:
      enabled: true
      provider: anthropic
      model: claude-sonnet-5
      api_key_env: ANTHROPIC_API_KEY
      fallback_below_confidence: 0.6

Then: pip install anthropic   (or openai)
"""

from __future__ import annotations

import json
import logging
import os
from typing import Optional

from ..models import Direction, PropertyType, Requirement, Transaction
from .rules import parse_message as rule_parse

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """You extract structured data from Arabic real-estate messages \
posted in Saudi broker WhatsApp groups.

Return ONLY a JSON object, no prose, no markdown fence, with these keys:

{
  "direction": "demand" | "supply" | "unknown",
  "property_type": "land"|"apartment"|"villa"|"building"|"floor"|"shop"|"office"|"hotel"|"rest"|"farm"|"unknown",
  "transaction": "sale" | "rent" | "unknown",
  "city": "<Arabic city name, or empty string>",
  "districts": ["<Arabic district names>"],
  "area_min": <number or null>,
  "area_max": <number or null>,
  "price_min": <number in SAR or null>,
  "price_max": <number in SAR or null>,
  "bedrooms": <integer or null>,
  "is_commercial": true|false,
  "cash_only": true|false,
  "direct_only": true|false,
  "notes": ["<short Arabic flags a broker would care about>"]
}

Rules:
- "direction": "demand" means someone is LOOKING FOR a property (مطلوب، احتاج، \
معي المشتري). "supply" means someone is OFFERING one (للبيع، معروض لدينا).
- Convert spelled amounts to numbers: "مليار"=1000000000, "مليون"=1000000, "الف"=1000.
- "الحد مليار" is a maximum, so price_max=1000000000, price_min=null.
- "من 6 الى 7 مليون" -> price_min=6000000, price_max=7000000.
- "حدود 410 الف" is approximate: price_min=369000, price_max=451000.
- "لا تقل مساحتها عن 750م" -> area_min=750, area_max=null.
- "مساحه 400 متر" exact -> area_min=400, area_max=400.
- If several districts are listed as alternatives, put them all in "districts".
- Never invent a city or district that is not in the message.
- If a value is genuinely absent use null (or [] / "" / false), never a guess."""


class LLMParser:
    """Thin provider-agnostic wrapper. Falls back to rules on any failure."""

    def __init__(self, cfg: dict):
        llm_cfg = cfg.get("llm", {})
        self.enabled: bool = llm_cfg.get("enabled", False)
        self.provider: str = llm_cfg.get("provider", "anthropic")
        self.model: str = llm_cfg.get("model", "claude-sonnet-5")
        self.threshold: float = llm_cfg.get("fallback_below_confidence", 0.6)
        self.api_key: Optional[str] = os.getenv(
            llm_cfg.get("api_key_env", "ANTHROPIC_API_KEY")
        )
        self._client = None

        if self.enabled and not self.api_key:
            log.warning("LLM enabled but %s is not set - staying on rules only",
                        llm_cfg.get("api_key_env"))
            self.enabled = False

    # ------------------------------------------------------------------

    def parse(self, text: str, sender: str = "", received_at: str = "") -> Requirement:
        """Rules first; escalate to the LLM only when rules are unsure."""
        req = rule_parse(text, sender, received_at)

        if not self.enabled or req.confidence >= self.threshold:
            return req

        log.info("rule confidence %.2f < %.2f - escalating to %s",
                 req.confidence, self.threshold, self.model)
        try:
            data = self._call(text)
            if data:
                enriched = self._merge(req, data)
                enriched.parsed_by = f"llm:{self.model}"
                enriched.confidence = max(req.confidence, 0.85)
                return enriched
        except Exception as exc:                          # noqa: BLE001
            log.error("LLM parse failed (%s) - keeping rule result", exc)

        return req

    # ------------------------------------------------------------------

    def _call(self, text: str) -> Optional[dict]:
        raw = (self._call_anthropic(text) if self.provider == "anthropic"
               else self._call_openai(text))
        if not raw:
            return None
        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1].lstrip("json").strip()
        return json.loads(raw)

    def _call_anthropic(self, text: str) -> Optional[str]:
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic(api_key=self.api_key)
        resp = self._client.messages.create(
            model=self.model,
            max_tokens=1024,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": text}],
        )
        return resp.content[0].text

    def _call_openai(self, text: str) -> Optional[str]:
        if self._client is None:
            from openai import OpenAI
            self._client = OpenAI(api_key=self.api_key)
        resp = self._client.chat.completions.create(
            model=self.model,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
        )
        return resp.choices[0].message.content

    # ------------------------------------------------------------------

    @staticmethod
    def _merge(base: Requirement, data: dict) -> Requirement:
        """LLM output wins, but only where it actually produced a value."""

        def enum_of(enum_cls, value, default):
            try:
                return enum_cls(value)
            except (ValueError, TypeError):
                return default

        base.direction = enum_of(Direction, data.get("direction"), base.direction)
        base.property_type = enum_of(PropertyType, data.get("property_type"),
                                     base.property_type)
        base.transaction = enum_of(Transaction, data.get("transaction"),
                                   base.transaction)

        base.city = data.get("city") or base.city
        base.districts = data.get("districts") or base.districts
        base.bedrooms = data.get("bedrooms") if data.get("bedrooms") is not None else base.bedrooms

        for field in ("area_min", "area_max", "price_min", "price_max"):
            value = data.get(field)
            if value is not None:
                setattr(base, field, float(value))

        base.is_commercial = bool(data.get("is_commercial", base.is_commercial))
        base.cash_only = bool(data.get("cash_only", base.cash_only))
        base.direct_only = bool(data.get("direct_only", base.direct_only))

        for note in data.get("notes") or []:
            if note not in base.notes:
                base.notes.append(note)

        return base
