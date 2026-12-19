"""CONTROLLER: staff copilot. Model-written SQL runs on an anonymised copy in a Daytona sandbox."""
import json
import logging
import re
import sqlite3
import tempfile
import time
from datetime import datetime, time as dtime
from pathlib import Path

from sqlmodel import select

from app.config import env, flag, now_sg
from app.models import (Alert, Block, Broadcast, Caregiver, Forecast, Resident, Task, Volunteer,
                        session)
from app.services import ai
from app.views import messages as view

log = logging.getLogger(__name__)
SCHEMA = """blocks(id TEXT, address TEXT, heat_offset REAL, residents INT, high_vulnerability_residents INT, volunteers INT)
forecasts(block_id TEXT, time TEXT, wbgt REAL, low_confidence INT)
alerts(id INT, block_id TEXT, band TEXT /*moderate|high*/, kind TEXT /*advisory|alert*/, heat_at TEXT, sent_at TEXT, delivered INT, status TEXT /*sent|reminded|escalated|ok|help*/, replied_at TEXT /*NULL = no reply*/, drill INT)
tasks(id INT, alert_id INT, block_id TEXT, reason TEXT /*no_reply|need_help*/, status TEXT /*offered|officer|accepted|arrived|closed*/, created_at TEXT, accepted_at TEXT, closed_at TEXT, outcome TEXT, drill INT)"""
RUNNER = """import json, sqlite3
c = sqlite3.connect('file:copy.db?mode=ro', uri=True)
cur = c.execute(open('query.sql').read())
print('RESULT' + json.dumps({'columns': [d[0] for d in cur.description], 'rows': cur.fetchmany(200)}))
"""


def anonymised_copy(path: str, eng=None) -> None:
    c = sqlite3.connect(path)
    for line in SCHEMA.splitlines():
        c.execute("CREATE TABLE " + line)
    with session(eng) as s:
        people, vols = s.exec(select(Resident)).all(), s.exec(select(Volunteer)).all()
        for b in s.exec(select(Block)).all():
            mine = [r for r in people if r.block_id == b.id and r.active]
            c.execute("INSERT INTO blocks VALUES (?,?,?,?,?,?)", (
                b.id, b.address, b.heat_offset, len(mine), sum(r.high_vulnerability for r in mine),
                sum(v.block_id == b.id and v.active for v in vols)))
        iso = lambda d: d.isoformat(" ", "seconds") if d else None  # noqa: E731
        c.executemany("INSERT INTO forecasts VALUES (?,?,?,?)", [
            (f.block_id, iso(f.time), f.wbgt, f.low_confidence) for f in s.exec(select(Forecast)).all()])
        c.executemany("INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?)", [
            (a.id, a.block_id, a.band, a.kind, iso(a.heat_at), iso(a.sent_at), a.delivered, a.status,
             iso(a.replied_at), a.drill) for a in s.exec(select(Alert)).all()])
        c.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?)", [
            (t.id, t.alert_id, t.block_id, t.reason, t.status, iso(t.created_at), iso(t.accepted_at),
             iso(t.closed_at), t.outcome, t.drill) for t in s.exec(select(Task)).all()])
    c.commit()
    c.close()


def clean_sql(text: str) -> str:
    sql = re.sub(r"^```\w*\s*|\s*```$", "", text.strip()).strip().rstrip(";").strip()
    if not re.match(r"(select|with)\b", sql, re.I) or ";" in sql or re.search(
            r"\b(insert|update|delete|drop|alter|create|attach|pragma|vacuum|load_extension)\b", sql, re.I):
        raise ValueError("The model did not return one read-only query")
    return sql


def has_personal_data(text: str, eng=None) -> bool:
    if re.search(r"#\s*\d+|\b\d{8}\b", text):
        return True
    words = set(re.findall(r"\w+", text.lower()))
    with session(eng) as s:
        names = [n for m in (Resident, Caregiver, Volunteer) for n in s.exec(select(m.name)).all()]
    titles = {"mdm", "mr", "ms", "mrs", "auntie", "uncle", "bin", "binte"}
    return any(w in words for n in names for w in re.findall(r"\w+", n.lower()) if w not in titles)


def run_in_daytona(db: bytes, sql: str) -> dict:
    from daytona import Daytona, DaytonaConfig
    from daytona.v0 import CreateSandboxFromSnapshotParams
    client = Daytona(DaytonaConfig(api_key=env("DAYTONA_API_KEY"))).v0
    start = time.time()
    box = client.create(CreateSandboxFromSnapshotParams(
        language="python", auto_stop_interval=5, ephemeral=True, network_block_all=True), timeout=60)
    try:
        for name, data in (("copy.db", db), ("query.sql", sql.encode()), ("run.py", RUNNER.encode())):
            box.fs.upload_file(data, name)
        r = box.process.exec("python run.py", timeout=20)
        line = next((x for x in r.result.splitlines() if x.startswith("RESULT")), None)
        if r.exit_code or not line:
            raise RuntimeError("The query failed in the sandbox: " + r.result[-300:])
        return json.loads(line[6:])
    finally:
        box.delete()
        secs = int(time.time() - start) + 1
        ai.log_cost("daytona", "sandbox-1vcpu-1gib", secs, secs * 0.07 / 3600)


def run_local(path: str, sql: str) -> dict:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    deadline = time.time() + 5
    c.set_progress_handler(lambda: time.time() > deadline, 10000)
    try:
        cur = c.execute(sql)
        return {"columns": [d[0] for d in cur.description], "rows": cur.fetchmany(200)}
    finally:
        c.close()


def ask(question: str) -> dict:
    if has_personal_data(question):
        raise ValueError("Please ask by block. Names, phone numbers and unit numbers cannot be sent to the AI.")
    model = env("QWEN_COPILOT_MODEL", "qwen-plus")
    sql = clean_sql(ai.chat(model, (
        "Write one read-only SQLite SELECT that answers the question. Return only SQL. Times are local "
        f"text 'YYYY-MM-DD HH:MM:SS'. Now is {now_sg():%Y-%m-%d %H:%M}; use that date, not date('now'). "
        "A non-reply is an alert with replied_at IS NULL. Exclude drills (drill=1) unless asked.\n" + SCHEMA), question))
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "copy.db")
        anonymised_copy(path)
        sandbox = flag("USE_DAYTONA", True)
        result = run_in_daytona(Path(path).read_bytes(), sql) if sandbox else run_local(path, sql)
    answer = ai.chat(model, "Answer the question in one to three plain sentences using only these query results.",
                     json.dumps({"question": question, "sql": sql, "result": {**result, "rows": result["rows"][:50]}}))
    return {"answer": answer, "sql": sql, "ran_in": "daytona" if sandbox else "local copy", **result}


def draft_broadcast(topic: str) -> dict:
    if has_personal_data(topic):
        raise ValueError("Leave out names, phone numbers and unit numbers.")
    texts = {lang: ai.chat(env("QWEN_WRITER_MODEL", "qwen-flash"), (
        f"Write a short community heat notice in simple {name} for older residents. At most three sentences, "
        "plain text. Advise only: drink water, rest, find shade or a cool place. No invented facts."), topic, 300)
        for lang, name in ai.LANGS.items()}
    with session() as s:
        b = Broadcast(texts_json=json.dumps(texts, ensure_ascii=False), created_at=now_sg())
        s.add(b)
        s.commit()
        return {"id": b.id, "texts": {k: view.finish(v, k) for k, v in texts.items()}}


def approve_broadcast(broadcast_id: int, controller) -> int:
    """Runs only from a staff click on the dashboard."""
    with controller.lock, session() as s:
        b = s.get(Broadcast, broadcast_id)
        if not b or b.status != "draft":
            raise ValueError("This draft does not exist or was already sent")
        b.status = "sent"
        s.add(b)
        s.commit()
        texts = json.loads(b.texts_json)
        b.sent_count = sum(controller.tg.send(r.chat_id, view.finish(texts[r.language], r.language))
                           for r in s.exec(select(Resident).where(Resident.active == True)).all())  # noqa: E712
        s.add(b)
        s.commit()
        return b.sent_count


def daily_summary() -> dict:
    day = datetime.combine(now_sg().date(), dtime())
    with session() as s:
        alerts = s.exec(select(Alert).where(Alert.sent_at >= day, Alert.drill == False)).all()  # noqa: E712
        tasks = s.exec(select(Task).where(Task.created_at >= day, Task.drill == False)).all()  # noqa: E712
    outcomes = [t.outcome or "open" for t in tasks]
    facts = {"alerts_sent": len(alerts), "delivered": sum(a.delivered for a in alerts),
             "replied": sum(a.replied_at is not None for a in alerts), "escalations": len(tasks),
             "outcomes": {o: outcomes.count(o) for o in set(outcomes)}}
    try:
        text = ai.chat(env("QWEN_WRITER_MODEL", "qwen-flash"),
                       "Write a three-sentence report for community club staff using only these figures.", json.dumps(facts))
    except Exception:
        text = ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in facts.items())
    return {"facts": facts, "summary": text}
