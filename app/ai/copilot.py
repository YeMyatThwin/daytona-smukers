"""Staff copilot (F6): schema-only SQL generation -> Daytona sandbox -> plain-language summary."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from app.ai.budget import BudgetExceededError, assert_within_budget, log_cost
from app.ai.qwen_client import get_qwen_client, handle_api_error
from app.config import get_settings
from app.db import ANONYMISED_SCHEMA_SQL, export_anonymised_snapshot
from app.models import Alert, BroadcastDraft, Task
from app.sandbox.daytona_runner import run_sql_in_daytona

FORBIDDEN_SQL_PATTERNS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|DETACH|REPLACE|PRAGMA|VACUUM|REINDEX|UNIT_NUMBER|RESIDENTS|CAREGIVERS|TELEGRAM_CHAT_ID)\b",
    re.IGNORECASE,
)


def extract_sql(raw_text: str) -> str:
    """Strip markdown fences or prose and return a single SQL query string."""
    fence = re.search(r"```(?:sql)?\s*(.*?)```", raw_text, flags=re.IGNORECASE | re.DOTALL)
    candidate = fence.group(1).strip() if fence else raw_text.strip()
    candidate = candidate.rstrip(";").strip()
    return candidate


def validate_read_only_sql(sql: str) -> str:
    """Strictly enforce a single read-only SELECT/WITH query over the anonymised schema."""
    cleaned = extract_sql(sql)
    if not cleaned:
        raise ValueError("Empty SQL query.")
    if ";" in cleaned:
        raise ValueError("Multiple SQL statements are not allowed.")
    if not re.match(r"^(SELECT|WITH)\b", cleaned, flags=re.IGNORECASE):
        raise ValueError("Only read-only SELECT or WITH queries are permitted.")
    match = FORBIDDEN_SQL_PATTERNS.search(cleaned)
    if match:
        raise ValueError(f"Disallowed SQL keyword or restricted identifier: {match.group(1)}")
    return cleaned


def _fallback_sql_for_question(question: str) -> str:
    q = question.lower()
    if "non-repl" in q or "no reply" in q or "haven't replied" in q or "unreplied" in q:
        return (
            "SELECT b.block_id, b.name, COUNT(a.id) AS non_replies "
            "FROM blocks b LEFT JOIN alerts a ON a.block_id = b.block_id "
            "AND a.status IN ('sent', 'reminded', 'escalated', 'delivery_failed') "
            "GROUP BY b.block_id, b.name ORDER BY non_replies DESC, b.block_id ASC"
        )
    if "task" in q or "volunteer" in q or "escalat" in q:
        return (
            "SELECT status, COUNT(*) AS task_count, COALESCE(outcome, 'open') AS outcome "
            "FROM tasks GROUP BY status, outcome ORDER BY task_count DESC"
        )
    if "hot" in q or "wbgt" in q or "forecast" in q or "block" in q:
        return (
            "SELECT b.block_id, b.name, b.heat_offset_c, "
            "ROUND(MAX(f.forecast_wbgt_c), 2) AS peak_wbgt_c, "
            "d.enrolled_residents, d.high_vulnerability_count "
            "FROM blocks b "
            "LEFT JOIN forecasts f ON f.block_id = b.block_id "
            "LEFT JOIN block_demographics d ON d.block_id = b.block_id "
            "GROUP BY b.block_id, b.name, b.heat_offset_c, d.enrolled_residents, d.high_vulnerability_count "
            "ORDER BY peak_wbgt_c DESC"
        )
    if "cool" in q or "place" in q or "library" in q:
        return "SELECT place_id, name, category, open_hour, close_hour, barrier_free, sheltered_access FROM cooling_places"
    return (
        "SELECT status, COUNT(*) AS alert_count FROM alerts GROUP BY status ORDER BY alert_count DESC"
    )


def _run_sql_local_readonly(db_path: Path, sql: str) -> list[dict[str, Any]]:
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(sql)
        return [dict(row) for row in cur.fetchmany(100)]
    finally:
        conn.close()


def _generate_sql_with_qwen(session: Session, question: str, client_override=None) -> tuple[str, bool]:
    settings = get_settings()
    model = settings.qwen_copilot_model
    client = client_override or get_qwen_client()
    if client is None:
        log_cost(session, service="qwen", model=model, purpose="copilot_sql", fallback_used=True)
        return _fallback_sql_for_question(question), True

    try:
        assert_within_budget(session, model=model, estimated_tokens=500)
        prompt = (
            "You translate a staff question about a Singapore heatwave response dashboard into ONE read-only SQLite SELECT query.\n"
            "You ONLY have the following anonymised block-level schema (NO personal names, NO unit numbers):\n"
            f"{ANONYMISED_SCHEMA_SQL}\n"
            "Return ONLY the SQL query (no explanation).\n"
            f"Question: {question}"
        )
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "Output a single valid read-only SQLite SELECT query only."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.0,
            max_tokens=220,
        )
        sql = validate_read_only_sql(resp.choices[0].message.content or "")
        usage = getattr(resp, "usage", None)
        log_cost(
            session,
            service="qwen",
            model=model,
            purpose="copilot_sql",
            prompt_tokens=int(getattr(usage, "prompt_tokens", 280) or 280),
            completion_tokens=int(getattr(usage, "completion_tokens", 60) or 60),
        )
        return sql, False
    except (BudgetExceededError, ValueError):
        log_cost(session, service="qwen", model=model, purpose="copilot_sql", fallback_used=True)
        return _fallback_sql_for_question(question), True
    except Exception as exc:
        handle_api_error(exc, model)
        log_cost(session, service="qwen", model=model, purpose="copilot_sql", fallback_used=True)
        return _fallback_sql_for_question(question), True


def _summarize_rows(
    session: Session,
    question: str,
    sql: str,
    rows: list[dict[str, Any]],
    client_override=None,
) -> tuple[str, bool]:
    settings = get_settings()
    model = settings.qwen_writer_model
    client = client_override or get_qwen_client()
    if client is None:
        log_cost(session, service="qwen", model=model, purpose="copilot_summary", fallback_used=True)
        if not rows:
            return "No matching records were found in the anonymised block-level dataset.", True
        preview = "; ".join(", ".join(f"{k}={v}" for k, v in r.items()) for r in rows[:5])
        return f"Found {len(rows)} row(s): {preview}.", True

    try:
        assert_within_budget(session, model=model, estimated_tokens=450)
        prompt = (
            f"Question: {question}\n"
            f"SQL executed (anonymised block-level DB): {sql}\n"
            f"Result rows (JSON, up to 20 shown): {json.dumps(rows[:20], default=str)}\n"
            "Summarize the answer clearly in 2-4 sentences for a Community Club duty officer. "
            "Cite exact counts/block names from the rows only."
        )
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "You summarize anonymised heat-response statistics accurately and concisely."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=220,
        )
        text = (resp.choices[0].message.content or "").strip()
        usage = getattr(resp, "usage", None)
        log_cost(
            session,
            service="qwen",
            model=model,
            purpose="copilot_summary",
            prompt_tokens=int(getattr(usage, "prompt_tokens", 200) or 200),
            completion_tokens=int(getattr(usage, "completion_tokens", 90) or 90),
        )
        return text or f"Returned {len(rows)} row(s).", False
    except BudgetExceededError:
        log_cost(session, service="qwen", model=model, purpose="copilot_summary", fallback_used=True)
        return f"Returned {len(rows)} row(s) (AI summary skipped: daily token cap reached).", True
    except Exception as exc:
        handle_api_error(exc, model)
        log_cost(session, service="qwen", model=model, purpose="copilot_summary", fallback_used=True)
        return f"Returned {len(rows)} row(s).", True


def ask_copilot(
    session: Session,
    question: str,
    prefer_daytona: bool = True,
    client_override=None,
) -> dict[str, Any]:
    """Full F6 copilot pipeline: schema -> SQL -> Daytona sandbox (anonymised DB) -> summary."""
    sql, sql_fallback = _generate_sql_with_qwen(session, question, client_override=client_override)
    safe_sql = validate_read_only_sql(sql)

    snapshot_path = export_anonymised_snapshot(session)
    execution_mode = "local_readonly"
    daytona_sandbox_id = None

    rows: list[dict[str, Any]]
    if prefer_daytona and get_settings().is_daytona_configured():
        try:
            res = run_sql_in_daytona(snapshot_path, safe_sql)
            rows = res["rows"]
            execution_mode = "daytona_sandbox"
            daytona_sandbox_id = res.get("sandbox_id")
            log_cost(session, service="daytona", model="sandbox-1c-1g", purpose="copilot_sql", fallback_used=False)
        except Exception:
            rows = _run_sql_local_readonly(snapshot_path, safe_sql)
            execution_mode = "local_readonly_fallback"
            log_cost(session, service="daytona", model="sandbox-1c-1g", purpose="copilot_sql", fallback_used=True)
    else:
        rows = _run_sql_local_readonly(snapshot_path, safe_sql)

    answer, summary_fallback = _summarize_rows(session, question, safe_sql, rows, client_override=client_override)

    # Note: if staff asks to draft a broadcast, create a pending draft requiring human approval
    draft_id = None
    if "broadcast" in question.lower() or "draft" in question.lower():
        draft = BroadcastDraft(
            title=f"Draft from copilot: {question[:60]}",
            target_band="moderate",
            block_scope="all",
            language="en",
            body_text=(
                "Heat advisory for Marine Parade residents: warmer temperatures are expected later today. "
                "Please drink plenty of water, rest in cool or shaded spaces, and visit your nearest Community Club or library if needed. "
                "If this is an emergency, call 995."
            ),
            status="pending_approval",
        )
        session.add(draft)
        session.commit()
        session.refresh(draft)
        draft_id = draft.id

    return {
        "question": question,
        "sql": safe_sql,
        "rows": rows,
        "row_count": len(rows),
        "answer": answer,
        "execution_mode": execution_mode,
        "daytona_sandbox_id": daytona_sandbox_id,
        "sql_fallback_used": sql_fallback,
        "summary_fallback_used": summary_fallback,
        "draft_broadcast_id": draft_id,
    }


def generate_daily_summary(session: Session, client_override=None) -> dict[str, Any]:
    """Generate post-event daily summary via qwen-flash from aggregate stats only (zero PII)."""
    alerts = session.exec(select(Alert)).all()
    tasks = session.exec(select(Task)).all()

    total_alerts = len(alerts)
    replied_ok = sum(1 for a in alerts if a.status == "replied_ok")
    needs_help = sum(1 for a in alerts if a.status == "needs_help")
    escalated = sum(1 for a in alerts if a.status in {"escalated", "closed"})
    delivery_failed = sum(1 for a in alerts if a.status == "delivery_failed")
    open_tasks = sum(1 for t in tasks if t.status != "closed")
    duty_officer_alerts = sum(1 for t in tasks if t.status == "duty_officer_alerted")
    closed_outcomes = {
        "ok": sum(1 for t in tasks if t.outcome == "ok"),
        "brought_to_cool_place": sum(1 for t in tasks if t.outcome == "brought_to_cool_place"),
        "called_995": sum(1 for t in tasks if t.outcome == "called_995"),
    }
    stats = {
        "total_alerts": total_alerts,
        "replied_ok": replied_ok,
        "needs_help": needs_help,
        "escalated_or_closed": escalated,
        "delivery_failed": delivery_failed,
        "open_tasks": open_tasks,
        "duty_officer_alerts": duty_officer_alerts,
        "closed_outcomes": closed_outcomes,
    }
    reply_rate_pct = round((replied_ok + needs_help) / total_alerts * 100, 1) if total_alerts else 0.0
    fallback_summary = (
        f"Daily Heatwave Summary (Marine Parade): {total_alerts} alerts sent, "
        f"{reply_rate_pct}% direct reply rate ({replied_ok} OK, {needs_help} requested help), "
        f"{len(tasks)} volunteer task(s) created ({open_tasks} open, {duty_officer_alerts} duty-officer escalations). "
        f"Outcomes: {closed_outcomes['ok']} OK, {closed_outcomes['brought_to_cool_place']} brought to cool place, "
        f"{closed_outcomes['called_995']} called 995."
    )

    settings = get_settings()
    model = settings.qwen_writer_model
    client = client_override or get_qwen_client()
    if client is None:
        log_cost(session, service="qwen", model=model, purpose="daily_summary", fallback_used=True)
        return {"stats": stats, "reply_rate_pct": reply_rate_pct, "summary": fallback_summary, "fallback_used": True, "model": model}

    try:
        assert_within_budget(session, model=model, estimated_tokens=350)
        prompt = (
            "Write a concise 3-sentence post-event daily summary for Marine Parade Community Club staff "
            "using ONLY these aggregate heatwave statistics (zero personal data):\n"
            f"{json.dumps({'reply_rate_pct': reply_rate_pct, **stats})}\n"
            "Highlight response rate, any open volunteer or duty-officer follow-ups, and outcomes."
        )
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "You write crisp, factual daily heatwave operations summaries for Singapore CC officers."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=180,
        )
        ai_text = (resp.choices[0].message.content or "").strip()
        usage = getattr(resp, "usage", None)
        log_cost(
            session,
            service="qwen",
            model=model,
            purpose="daily_summary",
            prompt_tokens=int(getattr(usage, "prompt_tokens", 140) or 140),
            completion_tokens=int(getattr(usage, "completion_tokens", 70) or 70),
            fallback_used=False,
        )
        return {
            "stats": stats,
            "reply_rate_pct": reply_rate_pct,
            "summary": ai_text or fallback_summary,
            "fallback_used": not bool(ai_text),
            "model": model,
        }
    except BudgetExceededError:
        log_cost(session, service="qwen", model=model, purpose="daily_summary", fallback_used=True)
        return {"stats": stats, "reply_rate_pct": reply_rate_pct, "summary": fallback_summary, "fallback_used": True, "model": model}
    except Exception as exc:
        handle_api_error(exc, model)
        log_cost(session, service="qwen", model=model, purpose="daily_summary", fallback_used=True)
        return {"stats": stats, "reply_rate_pct": reply_rate_pct, "summary": fallback_summary, "fallback_used": True, "model": model}
