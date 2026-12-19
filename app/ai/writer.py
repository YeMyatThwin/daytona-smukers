"""Multilingual alert text writer (F2) — ZERO personal data ever enters the LLM prompt."""
from __future__ import annotations

from dataclasses import dataclass

from sqlmodel import Session

from app.ai.budget import BudgetExceededError, assert_within_budget, log_cost
from app.ai.qwen_client import QwenPermissionError, get_writer_client_and_model, handle_api_error
from app.config import get_rules
from app.messaging.templates import build_fallback_body, finalize_alert_message

LANG_NAMES = {
    "en": "English",
    "zh": "Simplified Chinese (Mandarin)",
    "ms": "Malay (Bahasa Melayu)",
    "ta": "Tamil",
}


@dataclass(frozen=True)
class BlockAlertFacts:
    """Strictly anonymised block-level payload — NO resident names, NO unit numbers, NO phone/chat IDs."""
    block_name: str
    band: str
    forecast_wbgt_c: float
    target_time_label: str
    cool_place_name: str
    route_summary: str
    language: str = "en"


def build_writer_prompt(facts: BlockAlertFacts) -> str:
    lang_name = LANG_NAMES.get(facts.language, "English")
    return (
        f"Write a warm, calm, clear 2-3 sentence heatwave check-in advisory for older residents in {lang_name}.\n"
        f"Use ONLY these block-level facts (do NOT invent names, unit numbers, or medical diagnoses):\n"
        f"- Location: {facts.block_name}\n"
        f"- Heat risk band: {facts.band} (forecast WBGT {facts.forecast_wbgt_c:.1f}°C around {facts.target_time_label})\n"
        f"- Nearest cooling place & walking route: {facts.cool_place_name} — {facts.route_summary}\n"
        f"- Remind them to drink water, rest indoors/in shade, and tap 'I'm OK' or 'I need help' below.\n"
        f"Keep it short and easy for seniors to read. Start directly with the message."
    )


def write_alert_body(
    session: Session,
    facts: BlockAlertFacts,
    client_override=None,
    model_override: str | None = None,
) -> tuple[str, bool, str]:
    """Generate anonymised alert body in EN/ZH/MS/TA. Returns (body_text, fallback_used, model_used)."""
    if client_override is not None:
        client = client_override
        model = model_override or "qwen-flash"
        service = "qwen"
    else:
        client, model, service = get_writer_client_and_model()

    if client is None:
        body = build_fallback_body(
            language=facts.language,
            block_name=facts.block_name,
            forecast_wbgt_c=facts.forecast_wbgt_c,
            target_time_label=facts.target_time_label,
            cool_place_name=facts.cool_place_name,
            route_summary=facts.route_summary,
        )
        log_cost(session, service=service, model=model, purpose="writer", fallback_used=True)
        return body, True, model

    try:
        assert_within_budget(session, model=model, estimated_tokens=350)
        prompt = build_writer_prompt(facts)
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": "You write brief, empathetic heat-safety messages for seniors in Singapore. Never give medical advice beyond drinking water, resting, and finding shade/cooling.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            max_tokens=220,
        )
        body = (resp.choices[0].message.content or "").strip()
        usage = getattr(resp, "usage", None)
        p_tok = int(getattr(usage, "prompt_tokens", 120) or 120)
        c_tok = int(getattr(usage, "completion_tokens", 80) or 80)
        log_cost(
            session,
            service=service,
            model=model,
            purpose="writer",
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            fallback_used=False,
        )
        if not body:
            raise ValueError("Empty LLM response")
        return body, False, model
    except BudgetExceededError:
        body = build_fallback_body(
            language=facts.language,
            block_name=facts.block_name,
            forecast_wbgt_c=facts.forecast_wbgt_c,
            target_time_label=facts.target_time_label,
            cool_place_name=facts.cool_place_name,
            route_summary=facts.route_summary,
        )
        log_cost(session, service=service, model=model, purpose="writer", fallback_used=True)
        return body, True, model
    except QwenPermissionError:
        raise
    except Exception as exc:
        handle_api_error(exc, model)
        body = build_fallback_body(
            language=facts.language,
            block_name=facts.block_name,
            forecast_wbgt_c=facts.forecast_wbgt_c,
            target_time_label=facts.target_time_label,
            cool_place_name=facts.cool_place_name,
            route_summary=facts.route_summary,
        )
        log_cost(session, service=service, model=model, purpose="writer", fallback_used=True)
        return body, True, model


def compose_resident_alert(
    session: Session,
    resident_display_name: str,
    facts: BlockAlertFacts,
    map_url: str,
    client_override=None,
) -> tuple[str, bool]:
    """Generate anonymised body via LLM, THEN inject resident greeting + mandatory 995 footer."""
    body, fallback_used, _model = write_alert_body(session, facts, client_override=client_override)
    final_msg = finalize_alert_message(
        resident_display_name=resident_display_name,
        body_text=body,
        language=facts.language,
        map_url=map_url,
        rules=get_rules(),
    )
    return final_msg, fallback_used
