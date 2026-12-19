"""Budget guards and CostLog persistence (non-negotiable MVP requirement)."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlmodel import Session, select

from app.config import get_rules
from app.models import CostLog


class BudgetExceededError(RuntimeError):
    """Raised when a model reaches its configured daily token cap."""


def estimate_cost_usd(model: str, total_tokens: int, rules: dict | None = None) -> float:
    price_map = (rules or get_rules())["budget"]["usd_per_1m_tokens"]
    rate = float(price_map.get(model, price_map.get("default", 0.50)))
    return round((max(0, total_tokens) / 1_000_000.0) * rate, 6)


def get_daily_token_cap(model: str, rules: dict | None = None) -> int:
    caps = (rules or get_rules())["budget"]["qwen_daily_token_caps"]
    return int(caps.get(model, caps.get("default", 50_000)))


def get_daily_tokens_used(session: Session, model: str, now: datetime | None = None) -> int:
    current = now or datetime.now(timezone.utc)
    start_of_day = current.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = session.exec(
        select(CostLog).where(CostLog.model == model, CostLog.created_at >= start_of_day)
    ).all()
    return sum(r.total_tokens for r in rows)


def assert_within_budget(
    session: Session,
    model: str,
    estimated_tokens: int = 500,
    now: datetime | None = None,
    rules: dict | None = None,
) -> None:
    cap = get_daily_token_cap(model, rules)
    used = get_daily_tokens_used(session, model, now)
    if used + estimated_tokens > cap:
        raise BudgetExceededError(
            f"Daily token cap reached for model '{model}': used={used}, est={estimated_tokens}, cap={cap}."
        )


def log_cost(
    session: Session,
    service: str,
    model: str,
    purpose: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    fallback_used: bool = False,
    rules: dict | None = None,
    now: datetime | None = None,
) -> CostLog:
    total = prompt_tokens + completion_tokens
    est_cost = 0.0 if fallback_used else estimate_cost_usd(model, total, rules)
    entry = CostLog(
        service=service,
        model=model,
        purpose=purpose,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total,
        estimated_cost_usd=est_cost,
        fallback_used=fallback_used,
        created_at=now or datetime.now(timezone.utc),
    )
    session.add(entry)
    session.commit()
    session.refresh(entry)
    return entry


def summarize_costs(session: Session) -> dict:
    rows = session.exec(select(CostLog)).all()
    by_model: dict[str, dict] = {}
    total_usd = 0.0
    total_tokens = 0
    for r in rows:
        total_usd += r.estimated_cost_usd
        total_tokens += r.total_tokens
        bucket = by_model.setdefault(
            r.model,
            {"calls": 0, "tokens": 0, "cost_usd": 0.0, "fallbacks": 0, "daily_cap": get_daily_token_cap(r.model)},
        )
        bucket["calls"] += 1
        bucket["tokens"] += r.total_tokens
        bucket["cost_usd"] = round(bucket["cost_usd"] + r.estimated_cost_usd, 6)
        bucket["fallbacks"] += int(r.fallback_used)
    return {
        "total_calls": len(rows),
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_usd, 6),
        "by_model": by_model,
    }
