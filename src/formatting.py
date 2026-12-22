"""
How a set of matches reads on a phone.

Lives apart from `notify.py` because the WhatsApp webhook is no longer the only
thing that renders matches - `telegram_bot.py` sends the same text down a
different pipe, and one of the two silently drifting is how a user ends up
seeing prices formatted two ways.
"""

from __future__ import annotations


def format_matches(req, matches, max_items: int = 3,
                   personal: bool = False) -> str:
    """
    The message a broker actually wants on their phone.

    `personal` is for a reply into the sender's own chat. There, quoting their
    طلب back at them under "طلب جديد" reads like a bot; they know what they
    wrote two seconds ago. The feed version keeps the echo because you read it
    out of context, hours later, among other alerts.
    """
    if personal:
        if not matches:
            return ("ما لقيت عروض مطابقة لطلبك حالياً.\n"
                    "جرّب توسيع الحي أو الميزانية وأعيد البحث.")
        lines = [f"وجدت {len(matches)} عرض مطابق لطلبك:"]
    else:
        head = " ".join(req.raw_text.split())[:110]
        lines = ["🔔 طلب جديد:", f"«{head}»", ""]
        if not matches:
            lines.append("لا توجد عروض مطابقة حالياً.")
            return "\n".join(lines)
        lines.append(f"وجدت {len(matches)} عرض:")

    for i, m in enumerate(matches[:max_items], 1):
        l = m.listing
        price = f"{l.price:,.0f} ريال" if l.price else "السعر غير مذكور"
        area = f"{l.area_sqm:,.0f}م²" if l.area_sqm else "?"
        ppsm = f" ({l.price_per_sqm:,.0f}/م²)" if l.price_per_sqm else ""
        lines.append("")
        lines.append(f"{i}. [{m.score:.0%}] {l.district or l.city} - {area} - "
                     f"{price}{ppsm}")
        if l.advertiser_name:
            who = l.advertiser_name
            if l.rega_license:
                who += f" | فال {l.rega_license}"
            lines.append(f"   المعلن: {who}")
        if l.best_phone:
            lines.append(f"   جوال: {l.best_phone}")
        lines.append(f"   {l.url}")
        if l.maps_url:
            lines.append(f"   خريطة: {l.maps_url}")

    return "\n".join(lines)
