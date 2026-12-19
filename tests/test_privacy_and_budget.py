"""Verify non-negotiable privacy, read-only SQL, 995 footer, and daily budget guardrails."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlmodel import Session

from app.ai.budget import BudgetExceededError, assert_within_budget, log_cost, summarize_costs
from app.ai.copilot import ask_copilot, validate_read_only_sql
from app.ai.writer import BlockAlertFacts, build_writer_prompt, compose_resident_alert
from app.db import export_anonymised_snapshot, get_engine, init_db
from app.messaging.templates import format_volunteer_offer_message
from app.seed import seed_database


def _make_session():
    eng = get_engine("sqlite:///:memory:")
    init_db(eng)
    s = Session(eng)
    seed_database(s)
    return s


def test_writer_prompt_contains_no_pii_and_output_always_has_995():
    facts = BlockAlertFacts(
        block_name="Blk 81 Marine Parade Central",
        band="high",
        forecast_wbgt_c=34.1,
        target_time_label="14:00 SGT",
        cool_place_name="Marine Parade Community Club",
        route_summary="260 m, ~4 min walk via sheltered linkway",
        language="en",
    )
    prompt = build_writer_prompt(facts)
    assert "Mdm Mei" not in prompt
    assert "#05-12" not in prompt

    captured = {}

    class FakeCompletions:
        def create(self, **kwargs):
            captured["messages"] = kwargs["messages"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Hot afternoon ahead. Please drink water and rest at Marine Parade CC."))],
                usage=SimpleNamespace(prompt_tokens=95, completion_tokens=25),
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    s = _make_session()
    msg, fallback_used = compose_resident_alert(
        s,
        resident_display_name="Mdm Mei",
        facts=facts,
        map_url="https://www.onemap.gov.sg/directions/?route=walk",
        client_override=fake_client,
    )
    assert fallback_used is False
    # LLM never received resident name or unit number
    sent_text = str(captured["messages"])
    assert "Mdm Mei" not in sent_text
    assert "#05-12" not in sent_text
    # Final message DOES include greeting after generation AND mandatory 995 footer
    assert msg.startswith("Hello Mdm Mei,")
    assert "If this is an emergency, call 995." in msg
    assert summarize_costs(s)["total_calls"] == 1


def test_volunteer_offer_hides_unit_number_before_acceptance():
    msg = format_volunteer_offer_message("Blk 81 Marine Parade Central", "no_reply_45m", task_id=7)
    assert "#05-12" not in msg
    assert "Mdm Mei" not in msg
    assert "If this is an emergency, call 995." in msg


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DROP TABLE alerts",
        "DELETE FROM alerts",
        "UPDATE alerts SET status = 'ok'",
        "SELECT unit_number FROM residents",
        "SELECT * FROM alerts; DROP TABLE blocks",
        "PRAGMA table_info(alerts)",
    ],
)
def test_copilot_sql_validator_blocks_unsafe_or_pii_queries(bad_sql):
    with pytest.raises(ValueError):
        validate_read_only_sql(bad_sql)


def test_anonymised_snapshot_excludes_unit_numbers_and_names(tmp_path):
    s = _make_session()
    snap = export_anonymised_snapshot(s, output_path=tmp_path / "anon.db")
    raw_bytes = snap.read_bytes()
    assert b"#05-12" not in raw_bytes
    assert b"Mdm Mei" not in raw_bytes
    assert b"ENROL-MEI" not in raw_bytes


def test_budget_cap_blocks_excess_token_spend():
    s = _make_session()
    # qwen-plus default cap in rules.yaml is 60,000 tokens
    log_cost(s, service="qwen", model="qwen-plus", purpose="copilot_sql", prompt_tokens=59800, completion_tokens=100)
    with pytest.raises(BudgetExceededError):
        assert_within_budget(s, model="qwen-plus", estimated_tokens=500)


def test_copilot_local_readonly_fallback_returns_sql_and_rows():
    s = _make_session()
    ans = ask_copilot(s, "Which blocks have the most non-replies today?", prefer_daytona=False)
    assert "SELECT" in ans["sql"].upper()
    assert ans["execution_mode"] == "local_readonly"
    assert ans["row_count"] >= 1
