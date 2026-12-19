"""Qwen calls. Every call passes the daily cap and is written to CostLog.

Only block-level facts may be passed in. Names and units are added later, in views.
"""
import logging
import shutil
import subprocess
from datetime import datetime, time
from functools import lru_cache

import httpx
from openai import OpenAI
from sqlmodel import func, select

from app.config import RULES, env, flag, now_sg
from app.models import CostLog, session

log = logging.getLogger(__name__)
LANGS = {"en": "English", "zh": "Simplified Chinese", "ms": "Malay", "ta": "Tamil"}
last_error: str = ""


class BudgetExceeded(RuntimeError):
    pass


def check_cap(model: str, planned: int) -> None:
    cap = RULES["daily_token_caps"].get(model, RULES["daily_token_caps"]["default"])
    start = datetime.combine(now_sg().date(), time())
    with session() as s:
        used = s.exec(select(func.coalesce(func.sum(CostLog.units), 0))
                      .where(CostLog.model == model, CostLog.at >= start)).one()
    if used + planned > cap:
        raise BudgetExceeded(f"Daily cap reached for {model}")


def log_cost(service: str, model: str, units: int, usd: float) -> None:
    with session() as s:
        s.add(CostLog(at=now_sg(), service=service, model=model, units=units, est_usd=usd))
        s.commit()


@lru_cache
def _client(nosana: bool) -> OpenAI:
    if nosana:
        return OpenAI(api_key=env("NOSANA_API_KEY", "none"), timeout=15, max_retries=0,
                      base_url=env("NOSANA_ENDPOINT").rstrip("/") + "/v1")
    return OpenAI(api_key=env("DASHSCOPE_API_KEY"), base_url=env("QWEN_BASE_URL"),
                  timeout=20, max_retries=0)


def chat(model: str, system: str, user: str, max_tokens=500, nosana=False) -> str:
    global last_error
    check_cap(model, len((system + user).encode()) + max_tokens)
    try:
        extra = {} if nosana else {"extra_body": {"enable_thinking": False}}
        r = _client(nosana).chat.completions.create(
            model=model, max_tokens=max_tokens, temperature=0.2, **extra,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
    except Exception as e:
        last_error = f"{model}: {type(e).__name__} {getattr(e, 'status_code', '')}".strip()
        log.error("MODEL CALL FAILED %s (401/403/404 = this key does not cover the model)", last_error)
        raise
    last_error = ""
    i, o = (r.usage.prompt_tokens, r.usage.completion_tokens) if r.usage else (len(system + user), max_tokens)
    p = RULES["usd_per_million_tokens"]
    pi, po = (0, 0) if nosana else p.get(model, p["default"])
    log_cost("nosana" if nosana else "qwen", model, i + o, (i * pi + o * po) / 1e6)
    return (r.choices[0].message.content or "").strip()


def write_alert(lang: str, band: str, block: str, heat_time: str, place: str) -> str:
    """Alert body, or ValueError if the model left out a fact. Callers fall back to a template."""
    nosana = flag("USE_NOSANA_WRITER")
    model = env("NOSANA_MODEL") if nosana else env("QWEN_WRITER_MODEL", "qwen-flash")
    text = chat(model, (
        f"Write a heat warning for an older person in simple {LANGS[lang]}. Two short sentences, "
        "plain text. State the start time exactly as given, and the place name exactly as given. "
        "Advise only: drink water, rest, go to the cool place before that time. No greeting, "
        "names, phone numbers, links, medical advice, or facts not given."),
        f"risk={band}; block={block}; heat_starts={heat_time}; cool_place={place}", 250, nosana)
    if heat_time not in text or place not in text or len(text) > 600 or "http" in text:
        raise ValueError("Model text failed the fact check")
    return text


def speak(text: str, lang: str) -> bytes | None:
    """Voice note as OGG/Opus. Tamil is text-only. Needs ffmpeg and a key that covers TTS."""
    if not flag("ENABLE_TTS") or lang == "ta":
        return None
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ENABLE_TTS needs ffmpeg installed")
    model = env("QWEN_TTS_MODEL", "qwen-audio-3.1-tts-flash")
    check_cap(model, len(text))
    r = httpx.post(env("QWEN_TTS_URL"), timeout=60,
                   headers={"Authorization": f"Bearer {env('DASHSCOPE_API_KEY')}"},
                   json={"model": model, "input": {"text": text, "voice": env("QWEN_TTS_VOICE", "Cherry")}})
    r.raise_for_status()
    log_cost("qwen", model, len(text), len(text) * 3 / 1e6)
    audio = httpx.get(r.json()["output"]["audio"]["url"], timeout=60)
    audio.raise_for_status()
    return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-c:a", "libopus",
                           "-f", "ogg", "pipe:1"], input=audio.content, capture_output=True,
                          check=True, timeout=60).stdout
