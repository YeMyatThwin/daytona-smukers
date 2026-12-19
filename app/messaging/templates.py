"""Post-LLM message templates & invariant 995 safety footer injection."""
from __future__ import annotations

from app.config import get_rules

GREETINGS = {
    "en": "Hello {name},",
    "zh": "{name}，您好：",
    "ms": "Salam sejahtera {name},",
    "ta": "வணக்கம் {name},",
}

FALLBACK_BODIES = {
    "en": (
        "Warm weather is expected at {block_name} around {time} (forecast heat stress WBGT {wbgt:.1f}°C). "
        "Please drink water, stay indoors or in shade, and consider visiting {cool_place} ({route}). "
        "Tap a button below to let us know how you are."
    ),
    "zh": (
        "预计 {time} 左右 {block_name} 天气炎热（湿球黑球温度 WBGT 约 {wbgt:.1f}°C）。"
        "请多喝水、注意阴凉休息，如需纳凉可前往 {cool_place}（{route}）。"
        "请点击下方按钮告诉我们您是否安全。"
    ),
    "ms": (
        "Cuaca panas dijangka di {block_name} sekitar {time} (ramalan WBGT {wbgt:.1f}°C). "
        "Sila minum air, berehat di tempat teduh, dan kunjungi {cool_place} ({route}) jika perlu. "
        "Sila tekan butang di bawah untuk memaklumkan keadaan anda."
    ),
    "ta": (
        "{time} மணியளவில் {block_name} பகுதியில் அதிக வெப்பம் எதிர்பார்க்கப்படுகிறது (WBGT {wbgt:.1f}°C). "
        "தண்ணீர் குடித்து நிழலில் ஓய்வெடுக்கவும்; குளிர்ச்சியான இடம்: {cool_place} ({route}). "
        "உங்கள் நிலையை தெரிவிக்க கீழே உள்ள பொத்தானை அழுத்தவும்."
    ),
}

ROUTE_LABELS = {
    "en": "Walking route",
    "zh": "步行路线",
    "ms": "Laluan berjalan kaki",
    "ta": "நடைப்பாதை",
}


def get_safety_footer(language: str = "en", rules: dict | None = None) -> str:
    footers = (rules or get_rules())["safety_footer"]
    return footers.get(language, footers["en"])


def build_fallback_body(
    language: str,
    block_name: str,
    forecast_wbgt_c: float,
    target_time_label: str,
    cool_place_name: str,
    route_summary: str,
) -> str:
    tpl = FALLBACK_BODIES.get(language, FALLBACK_BODIES["en"])
    return tpl.format(
        block_name=block_name,
        time=target_time_label,
        wbgt=forecast_wbgt_c,
        cool_place=cool_place_name,
        route=route_summary,
    )


def finalize_alert_message(
    resident_display_name: str,
    body_text: str,
    language: str = "en",
    map_url: str = "",
    rules: dict | None = None,
) -> str:
    """Inject personal greeting AFTER LLM generation, attach route link, and enforce 995 footer."""
    greeting = GREETINGS.get(language, GREETINGS["en"]).format(name=resident_display_name)
    footer = get_safety_footer(language, rules)
    parts = [greeting, body_text.strip()]
    if map_url:
        label = ROUTE_LABELS.get(language, ROUTE_LABELS["en"])
        parts.append(f"{label}: {map_url}")
    # Guarantee emergency 995 wording ALWAYS appears exactly once at the end
    if "995" not in body_text:
        parts.append(footer)
    elif language == "en" and "If this is an emergency, call 995." not in body_text:
        parts.append(footer)
    return "\n\n".join(parts)


def format_volunteer_offer_message(block_name: str, reason: str, task_id: int) -> str:
    """Pre-acceptance volunteer offer message: NO unit number and NO resident name yet!"""
    return (
        f"Heatwave Check-in Request (Task #{task_id})\n"
        f"A vulnerable resident at {block_name} needs a wellness check ({reason}).\n"
        "Tap 'Accept task' below to receive the unit number.\n\n"
        "If this is an emergency, call 995."
    )


def format_volunteer_accepted_message(
    task_id: int,
    resident_display_name: str,
    block_name: str,
    unit_number: str,
) -> str:
    """Post-acceptance message for the single vetted volunteer who accepted the task."""
    return (
        f"Task #{task_id} Assigned to You\n"
        f"Please check on {resident_display_name}, {block_name}, {unit_number}.\n"
        "Use the buttons below when you arrive and when you close the task.\n\n"
        "If this is an emergency, call 995."
    )
