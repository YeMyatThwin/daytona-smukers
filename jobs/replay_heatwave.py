"""Replay recorded NEA readings with a fake clock. Sends nothing and spends nothing.

The recorded day stands in for the forecast, so this tests rules and timers, not forecast skill.
"""
import csv
import tempfile
from datetime import datetime, timedelta

from sqlmodel import SQLModel, select

from app.config import ROOT
from app.controllers.alerts import AlertController
from app.models import Alert, Block, Caregiver, Resident, Task, Volunteer, make_engine, session
from app.models.seed import seed


class FakeTelegram:
    def __init__(self, clock, echo):
        self.clock, self.echo, self.sent, self.blocked = clock, echo, [], set()

    def send(self, chat_id, text, buttons=None):
        if not chat_id or chat_id in self.blocked:
            return False
        self.sent.append((self.clock(), chat_id, text, buttons or []))
        if self.echo:
            who = {1: "resident", 2: "caregiver", 3: "volunteer", 9: "officer"}[chat_id // 1000]
            print(f"{self.clock():%H:%M} {who:9} {chat_id}: {text.splitlines()[0]}")
        return True

    def call(self, *a, **k):
        return {}


def recorded(station="Stadium Road", day="2026-05-12"):
    out = []
    with open(ROOT / f"data/static/nea_wbgt_{day}.csv") as f:
        for r in csv.DictReader(f):
            try:
                if r["station"] == station:
                    out.append((datetime.fromisoformat(r["time"]).replace(tzinfo=None), float(r["wbgt"])))
            except ValueError:
                continue
    return out


def build(path, start, echo=False):
    eng = make_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(eng)
    seed(eng)
    with session(eng) as s:
        for base, m in ((1000, Resident), (2000, Caregiver), (3000, Volunteer)):
            for p in s.exec(select(m)).all():
                p.chat_id = base + p.id
                s.add(p)
        s.commit()
    now = {"t": start}
    tg = FakeTelegram(lambda: now["t"], echo)
    return AlertController(tg, lambda: now["t"], eng, use_ai=False), tg, now


def replay(path, echo=False):
    series = recorded()
    ctl, tg, now = build(path, series[0][0], echo)
    with ctl.db() as s:
        by_block = {b.id: [(t, w + b.heat_offset) for t, w in series] for b in s.exec(select(Block)).all()}
    seen = 0
    while now["t"] < series[-1][0]:
        if now["t"].minute % 15 == 0:
            ctl.evaluate(by_block)
        ctl.tick()
        # Simulated people: most residents tap OK, every 7th asks for help, every 4th is silent;
        # only volunteers 1 and 2 ever accept.
        batch, seen = tg.sent[seen:], len(tg.sent)
        for _, chat, _, buttons in batch:
            if not buttons:
                continue
            first = buttons[0][1]
            if chat < 2000 and chat % 4:
                ctl.tap(chat, first.replace("ok:", "help:") if chat % 7 == 0 else first)
            elif chat in (3001, 3002):
                ctl.tap(chat, first)
        now["t"] += timedelta(minutes=1)
    return ctl, tg


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        c, t = replay(f"{tmp}/replay.db", echo=True)
        with c.db() as db:
            alerts, tasks = db.exec(select(Alert)).all(), db.exec(select(Task)).all()
        print(f"\n{len(alerts)} alerts, {sum(a.replied_at is not None for a in alerts)} replied, {len(tasks)} tasks: "
              + ", ".join(f"#{x.id} {x.status}/{x.outcome or '-'}" for x in tasks))
