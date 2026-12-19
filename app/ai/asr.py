"""Stretch: voice reply transcription & intent sorting (OK vs needs help)."""
from __future__ import annotations

from pathlib import Path

from sqlmodel import Session

from app.ai.budget import assert_within_budget, log_cost
from app.ai.qwen_client import get_qwen_client, handle_api_error
from app.config import get_settings


def classify_reply_transcript(transcript: str) -> str:
    """Deterministic keyword classifier after ASR so safety rules never depend blindly on LLM."""
    text = transcript.strip().lower()
    help_keywords = ("help", "hot", "dizzy", "sick", "pain", "emergency", "995", "tolong", "救命", "头晕", "不舒服")
    ok_keywords = ("ok", "okay", "fine", "safe", "good", "alright", "baik", "sihat", "好", "没事", "安全")
    if any(k in text for k in help_keywords):
        return "help"
    if any(k in text for k in ok_keywords):
        return "ok"
    return "help"  # Conservative safety default: escalate ambiguous voice replies


def transcribe_and_classify_voice_reply(session: Session, audio_path: Path) -> dict:
    """Transcribe a Telegram voice note with Qwen ASR (if configured) and classify intent."""
    settings = get_settings()
    model = settings.qwen_asr_model
    client = get_qwen_client()
    if client is None:
        log_cost(session, service="qwen", model=model, purpose="asr", fallback_used=True)
        return {"transcript": "", "intent": "help", "fallback_used": True, "reason": "asr_unconfigured"}

    try:
        assert_within_budget(session, model=model, estimated_tokens=200)
        with audio_path.open("rb") as fh:
            res = client.audio.transcriptions.create(model=model, file=fh)
        transcript = getattr(res, "text", "") or ""
        log_cost(session, service="qwen", model=model, purpose="asr", prompt_tokens=150, completion_tokens=30)
        return {"transcript": transcript, "intent": classify_reply_transcript(transcript), "fallback_used": False}
    except Exception as exc:
        handle_api_error(exc, model)
        log_cost(session, service="qwen", model=model, purpose="asr", fallback_used=True)
        return {"transcript": "", "intent": "help", "fallback_used": True, "reason": type(exc).__name__}
