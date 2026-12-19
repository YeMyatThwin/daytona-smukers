"""Optional voice note TTS via Qwen audio model (EN, ZH, MS only; Tamil is text-only)."""
from __future__ import annotations

from pathlib import Path

from sqlmodel import Session

from app.ai.budget import BudgetExceededError, assert_within_budget, log_cost
from app.ai.qwen_client import QwenPermissionError, get_qwen_client, handle_api_error
from app.config import BASE_DIR, get_rules, get_settings

AUDIO_DIR = BASE_DIR / "data" / "audio"


def generate_voice_note(
    session: Session,
    text: str,
    language: str,
    alert_id: int | str = "preview",
) -> Path | None:
    """Synthesize a voice note for EN/ZH/MS only. Returns audio file Path or None."""
    tts_langs = set(get_rules()["languages"]["tts"])
    if language not in tts_langs:
        # Per spec: Tamil is text-only for TTS in the MVP
        return None

    settings = get_settings()
    model = settings.qwen_tts_model
    client = get_qwen_client()
    if client is None:
        log_cost(session, service="qwen", model=model, purpose="tts", fallback_used=True)
        return None

    try:
        assert_within_budget(session, model=model, estimated_tokens=200)
        AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        out_path = AUDIO_DIR / f"alert_{alert_id}_{language}.mp3"

        resp = client.audio.speech.create(
            model=model,
            voice="Cherry",
            input=text[:500],
        )
        resp.stream_to_file(str(out_path))
        est_tokens = max(50, len(text) // 2)
        log_cost(
            session,
            service="qwen",
            model=model,
            purpose="tts",
            prompt_tokens=est_tokens,
            completion_tokens=0,
            fallback_used=False,
        )
        return out_path
    except (BudgetExceededError, QwenPermissionError):
        raise
    except Exception as exc:
        # Fail loudly if Token Plan key lacks speech model permission
        handle_api_error(exc, model)
        log_cost(session, service="qwen", model=model, purpose="tts", fallback_used=True)
        return None
