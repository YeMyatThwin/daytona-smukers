import sqlite3
from datetime import datetime, timedelta

import pytest
from sqlmodel import select

from app.controllers.alerts import decide
from app.controllers.copilot import SCHEMA, anonymised_copy, clean_sql, has_personal_data
from app.models import Alert, Block, CoolPlace, Resident, Task
from app.services import ai
from app.services.routing import find_route
from app.services.weather import block_forecast, estimate_wbgt, parse_nea
from app.views import messages as view
from jobs.replay_heatwave import build, replay

DAY = datetime(2026, 5, 12)
at = lambda h, m=0: DAY + timedelta(hours=h, minutes=m)  # noqa: E731


@pytest.mark.parametrize("vuln,wbgt,now,want", [
    (False, 30.9, at(12), None), (True, 30.9, at(12), None),
    (False, 31.0, at(7, 59), None), (False, 31.0, at(8), "advisory"), (False, 32.9, at(8), "advisory"),
    (True, 31.0, at(10, 59), None), (True, 31.0, at(11), "alert"), (True, 32.9, at(11), "alert"),
    (False, 33.0, at(11), "alert"), (True, 33.0, at(8, 59), None), (True, 33.0, at(9), "alert"),
])
def test_bands_and_lead_times(vuln, wbgt, now, want):
    d = decide(vuln, [(at(13), wbgt)], now)
    assert (d and d.kind) == want


def test_quiet_hours():
    for now in (at(22), at(6, 59)):
        assert decide(True, [(now + timedelta(hours=1), 32)], now) is None
        assert decide(True, [(now + timedelta(hours=1), 33)], now).band == "high"
    assert decide(True, [(at(8), 32)], at(7)).band == "moderate"
    assert decide(True, [(at(22, 30), 32)], at(21, 59)).band == "moderate"


@pytest.fixture
def world(tmp_path):
    return build(tmp_path / "t.db", at(9))


def fire(ctl, wbgt=33.5, block="MT50"):
    ctl.evaluate({block: [(at(13), wbgt)]})
    with ctl.db() as s:
        return s.exec(select(Alert)).all()


def rows(ctl, model=Task):
    with ctl.db() as s:
        return s.exec(select(model)).all()


def test_no_duplicates_but_upgrade(world):
    ctl, _, now = world
    now["t"] = at(11)
    n = len(fire(ctl, 32))
    assert len(fire(ctl, 32)) == n
    assert len(fire(ctl, 33.5)) > n


def test_full_escalation(world):
    ctl, tg, now = world
    a = fire(ctl)[0]
    rid = 1000 + a.resident_id
    now["t"] = at(9, 29); ctl.tick()
    assert rows(ctl, Alert)[0].status == "sent"
    now["t"] = at(9, 30); ctl.tick(); ctl.tick()
    assert sum(c == rid and "995" in t for _, c, t, _ in tg.sent) == 2  # alert + one reminder
    now["t"] = at(9, 44); ctl.tick()
    assert not rows(ctl)
    now["t"] = at(9, 45); ctl.tick()
    t = rows(ctl)[0]
    assert len(t.offered_to.split(",")) == 3 and t.status == "offered"
    now["t"] = at(9, 59); ctl.tick()
    assert rows(ctl)[0].status == "offered"
    now["t"] = at(10); ctl.tick()
    assert rows(ctl)[0].status == "officer" and any(c == 9001 for _, c, _, _ in tg.sent)


def test_help_task_flow_and_privacy(world):
    ctl, tg, _ = world
    a = fire(ctl)[0]
    rid = 1000 + a.resident_id
    assert "not for you" in ctl.tap(1999, f"help:{a.id}")
    ctl.tap(rid, f"help:{a.id}")
    t = rows(ctl)[0]
    with ctl.db() as s:
        r = s.get(Resident, a.resident_id)
    offers = [x for x in tg.sent if any(d == f"acc:{t.id}" for _, d in x[3])]
    assert len(offers) == 3 and all(r.name not in x[2] and r.unit not in x[2] for x in offers)
    ctl.tap(rid, f"ok:{a.id}")
    assert rows(ctl)[0].status == "offered"  # a help call is not cancelled by a later tap
    first, second = [3000 + int(v) for v in t.offered_to.split(",")][:2]
    assert ctl.tap(first, f"acc:{t.id}") == "Accepted"
    assert r.unit in tg.sent[-1][2]
    assert "already" in ctl.tap(second, f"acc:{t.id}")
    ctl.tap(first, f"arr:{t.id}")
    ctl.tap(first, f"out:{t.id}:called_995")
    assert rows(ctl)[0].outcome == "called_995"


def test_volunteer_takes_one_visit_at_a_time(world):
    ctl, _, _ = world
    a, b = fire(ctl)[:2]
    for x in (a, b):
        ctl.tap(1000 + x.resident_id, f"help:{x.id}")
    t1, t2 = rows(ctl)
    v = 3000 + int(next(i for i in t1.offered_to.split(",") if i in t2.offered_to.split(",")))
    assert ctl.tap(v, f"acc:{t1.id}") == "Accepted"
    assert "current visit" in ctl.tap(v, f"acc:{t2.id}")


def test_ok_stops_escalation(world):
    ctl, _, now = world
    for a in fire(ctl):
        ctl.tap(1000 + a.resident_id, f"ok:{a.id}")
    now["t"] = at(12); ctl.tick()
    assert not rows(ctl)


def test_blocked_bot_goes_to_caregiver_else_volunteer(world):
    ctl, tg, _ = world
    tg.blocked = {1000 + i for i in range(1, 21)}
    alerts = fire(ctl)
    told = sum("could not deliver" in t for _, _, t, _ in tg.sent)
    assert told and told + len(rows(ctl)) == len(alerts)


def test_stop_and_enrol(world):
    ctl, _, _ = world
    with ctl.db() as s:
        code = s.get(Resident, 1).enrol_code
    assert "enrolled" in ctl.command(555, f"/start {code}")
    assert "not valid" in ctl.command(556, f"/start {code}")
    ctl.command(555, "/stop")
    assert all(a.resident_id != 1 for a in fire(ctl))


def test_replay_every_message_has_995_and_every_alert_resolves(tmp_path):
    ctl, tg = replay(tmp_path / "r.db")
    alerts = rows(ctl, Alert)
    assert any(a.band == "high" for a in alerts) and tg.sent
    assert all("995" in t for _, _, t, _ in tg.sent)
    assert all(a.status in ("ok", "help", "escalated") for a in alerts)
    assert all(t.status in ("closed", "officer") for t in rows(ctl))


def test_model_failure_uses_template(world, monkeypatch):
    ctl, tg, _ = world
    ctl.use_ai = True
    seen = []
    def fail(*a):
        seen.append(a)
        raise RuntimeError
    monkeypatch.setattr(ai, "write_alert", fail)
    monkeypatch.setattr(ai, "speak", lambda *a: None)
    alerts = fire(ctl)
    assert seen and all(a.delivered for a in alerts)
    names = [r.name for r in rows(ctl, Resident)]
    assert not any(n in str(seen) for n in names) and "#" not in str(seen)


def test_templates_cover_all_languages():
    for lang in ai.LANGS:
        assert view.T[lang].keys() == view.T["en"].keys() and "995" in view.simple("reminder", lang)
        assert "13:00" in view.body(lang, "13:00", "Library") and "Library" in view.body(lang, "13:00", "Library")


def test_forecast_bias_and_low_confidence():
    b = Block(id="x", address="x", lat=1.3, lon=103.9, heat_offset=0.5)
    r = [(at(12), 30.0), (at(20), 30.0)]
    series, low = block_forecast(b, r, [{"lat": 1.3, "lon": 103.9, "wbgt": 31.0, "at": at(12)}], at(12))
    assert series == [(at(12), 31.5), (at(20), 30.5)] and not low
    assert block_forecast(b, r, [], at(12)) == ([(at(12), 30.5), (at(20), 30.5)], True)
    assert 31 < estimate_wbgt(33, 60, 2, 800) < 35


def test_nea_parser_skips_na():
    st = {"station": {"name": "A"}, "location": {"latitude": "1.3", "longitude": "103.9"}}
    p = {"data": {"records": [{"datetime": "2026-05-12T12:00:00+08:00", "item": {"readings": [{**st, "wbgt": "NA"}, {**st, "wbgt": "31.2"}]}}]}}
    assert [x["wbgt"] for x in parse_nea(p)] == [31.2] and parse_nea(p)[0]["at"] == at(12)


def test_route_only_to_open_places():
    b = Block(id="x", address="x", lat=1.3, lon=103.9)
    near = CoolPlace(name="near", lat=1.301, lon=103.9, opens="10:00", closes="12:00")
    far = CoolPlace(name="far", lat=1.305, lon=103.9, opens="09:00", closes="22:00")
    assert find_route(b, [near, far], at(11), at(13)).place == "far"
    assert find_route(b, [far], at(7), at(13)).opens_at == "09:00"
    assert find_route(b, [near], at(23), at(23)) is None


def test_copilot_guards(world, tmp_path):
    ctl, _, _ = world
    fire(ctl)
    assert clean_sql("```sql\nSELECT 1;\n```") == "SELECT 1"
    for bad in ("DROP TABLE alerts", "SELECT 1; DELETE FROM alerts", "PRAGMA table_info(x)"):
        with pytest.raises(ValueError):
            clean_sql(bad)
    assert has_personal_data("Has Mei Lan replied?", ctl.engine) and has_personal_data("who is in #05-123", ctl.engine)
    assert not has_personal_data("Which blocks have the most non-replies today?", ctl.engine)
    path = str(tmp_path / "c.db")
    anonymised_copy(path, ctl.engine)
    dump = "\n".join(sqlite3.connect(path).iterdump())
    assert "INSERT INTO \"alerts\"" in dump and "name" not in SCHEMA
    for r in rows(ctl, Resident):
        assert r.name not in dump and r.unit not in dump


def test_daily_cap(monkeypatch, tmp_path):
    from sqlmodel import SQLModel
    from app.models import make_engine, session
    eng = make_engine(f"sqlite:///{tmp_path}/b.db")
    SQLModel.metadata.create_all(eng)
    monkeypatch.setattr(ai, "session", lambda: session(eng))
    ai.log_cost("qwen", "m", 199_900, 0)
    ai.check_cap("m", 100)
    with pytest.raises(ai.BudgetExceeded):
        ai.check_cap("m", 101)
