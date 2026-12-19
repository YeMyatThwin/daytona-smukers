"""Swappable OpenAI-compatible client for QwenCloud and optional Nosana GPU writer."""
from __future__ import annotations

from openai import OpenAI

from app.config import get_settings


class QwenPermissionError(RuntimeError):
    """Raised loudly when a Token Plan / scoped key lacks permission for a requested model."""


def get_writer_client_and_model() -> tuple[OpenAI | None, str, str]:
    """Return (client, model_name, service_name).

    Supports USE_NOSANA_WRITER=true to route alert writing to a manually started Nosana GPU endpoint.
    """
    settings = get_settings()
    if settings.use_nosana_writer and settings.is_nosana_configured():
        base_url = settings.nosana_endpoint.rstrip("/")
        if not base_url.endswith("/v1"):
            base_url = f"{base_url}/v1"
        client = OpenAI(
            api_key=settings.nosana_api_key or "nosana-local",
            base_url=base_url,
        )
        return client, settings.nosana_model, "nosana"

    if not settings.is_qwen_configured():
        return None, settings.qwen_writer_model, "qwen"

    client = OpenAI(
        api_key=settings.dashscope_api_key,
        base_url=settings.qwen_base_url,
    )
    return client, settings.qwen_writer_model, "qwen"


def get_qwen_client() -> OpenAI | None:
    settings = get_settings()
    if not settings.is_qwen_configured():
        return None
    return OpenAI(
        api_key=settings.dashscope_api_key,
        base_url=settings.qwen_base_url,
    )


def handle_api_error(exc: Exception, model: str) -> None:
    """Fail loudly on 401/403 permission errors (e.g. Token Plan key used for app/speech model)."""
    msg = str(exc).lower()
    settings = get_settings()
    if any(code in msg for code in ("401", "403", "permission", "unauthorized", "access denied", "not supported")):
        hint = (
            " (Current key appears to be a Token Plan key sk-sp-... which may not cover app backends or speech models; "
            "use a pay-as-you-go key sk- / sk-ws- on the Singapore endpoint.)"
            if settings.is_token_plan_key()
            else ""
        )
        raise QwenPermissionError(f"Model '{model}' rejected credentials or permissions: {exc}{hint}") from exc
