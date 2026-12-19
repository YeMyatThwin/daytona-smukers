"""CONTROLLER: who is alerted, when, and how a non-reply escalates. Fixed rules only."""
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from sqlmodel import select

from app.config import RULES, env, now_sg
from app.models import (Alert, Block, Caregiver, CoolPlace, Forecast, Resident, Task, Volunteer,
                        session)
from app.services import ai, routing
from app.services.weather import km
from app.views import messages as view

log = logging.getLogger(__name__)
RANK = {"moderate": 1, "high": 2}
OPEN_TASK = ("offered", "officer", "accepted", "arrived")


@dataclass
class Decision:
    band: str
    kind: str
    heat_at: datetime
    peak: float


def decide(high_vuln: bool, series: list[tuple[datetime, float]], now: datetime) -> Decision | None:
    """Pure function: the alert due now for one resident, or None. High band wins."""
    series = sorted(x for x in series if x[0] > now - timedelta(hours=1))
    leads = RULES["lead_hours"]["high_vulnerability" if high_vuln else "standard"]
    q = RULES["quiet_hours"]
    quiet = now.hour >= q["start"] or now.hour < q["end"]
    for band in ("high", "moderate"):
        at = next((t for t, w in series if w >= RULES["bands"][band]), None)
        if at is None or (quiet and band != "high"):
            continue
        if band in leads:
            due, kind = now >= at - timedelta(hours=leads[band]), "alert"
        else:
            due, kind = at.date() == now.date() and now.hour >= RULES["advisory_hour"], "advisory"
        if due:
            return Decision(band, kind, at, max(w for t, w in series if t.date() == at.date()))
    return None


class AlertController:
    def __init__(self, messenger, clock=now_sg, engine=None, use_ai=True):
        self.tg, self.clock, self.engine, self.use_ai = messenger, clock, engine, use_ai
        self.lock = threading.RLock()  # one writer: button taps and timers never interleave
        self._texts: dict = {}

    def db(self):
        return session(self.engine)

    # ---- sending -------------------------------------------------------------------
    def _body(self, lang, d: Decision, block, route) -> str:
        when = d.heat_at.strftime("%H:%M")
        place = route.place if route else None
        key = (d.heat_at, d.band, block.id, lang, place)
        if key not in self._texts:
            text = view.body(lang, when, place)
            if self.use_ai and place:
                try:
                    text = ai.write_alert(lang, d.band, block.address, when, place)
                except Exception as e:
                    log.warning("Using the fixed %s template: %s", lang, type(e).__name__)
            self._texts[key] = text
        return self._texts[key]

    def _caregiver(self, s, resident, event, drill) -> bool:
        c = s.get(Caregiver, resident.caregiver_id) if resident.caregiver_id else None
        return bool(c and c.active and self.tg.send(c.chat_id, view.caregiver(event, resident.name, drill)))

    def evaluate(self, override: dict | None = None, drill=False) -> int:
        """Send every alert that is due. `override` maps block id to a series (drills, replays)."""
        sent = 0
        now = self.clock()
        with self.lock, self.db() as s:
            blocks = {b.id: b for b in s.exec(select(Block)).all()}
            places = s.exec(select(CoolPlace)).all()
            series = override or {}
            if override is None:
                for f in s.exec(select(Forecast)).all():
                    series.setdefault(f.block_id, []).append((f.time, f.wbgt))
            for r in s.exec(select(Resident).where(Resident.active == True)).all():  # noqa: E712
                d = decide(r.high_vulnerability, series.get(r.block_id, []), now)
                if not d:
                    continue
                day = datetime.combine(d.heat_at.date(), time())
                earlier = s.exec(select(Alert).where(
                    Alert.resident_id == r.id, Alert.drill == drill, Alert.heat_at >= day,
                    Alert.heat_at < day + timedelta(days=1))).all()
                if not drill and any(RANK[a.band] >= RANK[d.band] for a in earlier):
                    continue
                self._send_alert(s, r, d, blocks[r.block_id], places, now, drill)
                sent += 1
        return sent

    def _send_alert(self, s, r, d, block, places, now, drill):
        a = Alert(resident_id=r.id, block_id=block.id, band=d.band, kind=d.kind, heat_at=d.heat_at,
                  peak_wbgt=d.peak, sent_at=now, drill=drill)
        s.add(a)
        s.commit()  # saved before sending, so a crash cannot cause a repeat
        route = routing.find_route(block, places, now, d.heat_at)
        body = self._body(r.language, d, block, route)
        a.delivered = self.tg.send(r.chat_id, view.alert(r.name, r.language, body, route, drill),
                                   view.reply_buttons(r.language, a.id))
        s.add(a)
        s.commit()
        if not a.delivered:
            if not self._caregiver(s, r, "undelivered", drill):
                self._open_task(s, a, r, "no_reply")  # nobody was reached: skip the wait
            return
        if d.band == "high" and r.high_vulnerability:
            self._caregiver(s, r, "copy", drill)
        if r.wants_voice and self.use_ai:
            threading.Thread(target=self._voice, args=(r.chat_id, body, r.language), daemon=True).start()

    def _voice(self, chat_id, body, lang):
        try:
            ogg = ai.speak(body + " " + view.EMERGENCY[lang], lang)
            if ogg:
                self.tg.send_voice(chat_id, ogg)
        except Exception as e:
            log.warning("Voice note skipped: %s", type(e).__name__)

    # ---- escalation ------------------------------------------------------------------
    def tick(self) -> None:
        now, m = self.clock(), RULES["escalation_minutes"]
        with self.lock, self.db() as s:
            for a in s.exec(select(Alert).where(Alert.status.in_(("sent", "reminded")))).all():
                age = now - a.sent_at
                r = s.get(Resident, a.resident_id)
                if not r.active:
                    continue
                if a.status == "sent" and age >= timedelta(minutes=m["reminder"]):
                    a.status = "reminded"
                    s.add(a)
                    s.commit()
                    self.tg.send(r.chat_id, view.simple("reminder", r.language, a.drill),
                                 view.reply_buttons(r.language, a.id))
                    self._caregiver(s, r, "no_reply", a.drill)
                if age >= timedelta(minutes=m["volunteer"]):
                    self._open_task(s, a, r, "no_reply")
            cutoff = now - timedelta(minutes=m["volunteer_accept"])
            for t in s.exec(select(Task).where(Task.status == "offered", Task.created_at <= cutoff)).all():
                self._to_officer(s, t)

    def _open_task(self, s, a, r, reason):
        a.status = "help" if reason == "need_help" else "escalated"
        s.add(a)
        s.commit()
        t = s.exec(select(Task).where(Task.resident_id == r.id, Task.drill == a.drill,
                                      Task.status.in_(OPEN_TASK))).first()
        if t:  # one open task per resident; only its urgency can change
            if reason == "need_help" and t.reason != reason:
                t.reason = reason
                s.add(t)
                s.commit()
                v = s.get(Volunteer, t.volunteer_id) if t.volunteer_id else None
                if v:
                    self.tg.send(v.chat_id, view.finish(f"Task {t.id}: the resident has now asked for help.", drill=t.drill))
            return
        home = s.get(Block, r.block_id)
        busy = set(s.exec(select(Task.volunteer_id).where(Task.status.in_(("accepted", "arrived")))).all())
        free = [v for v in s.exec(select(Volunteer)).all()
                if v.vetted and v.active and v.chat_id and v.id not in busy]

        def distance(v):
            b = s.get(Block, v.block_id)
            return km(home.lat, home.lon, b.lat, b.lon)

        near = sorted(free, key=distance)[:RULES["volunteers_per_task"]]
        t = Task(alert_id=a.id, resident_id=r.id, block_id=r.block_id, reason=reason, drill=a.drill,
                 created_at=self.clock(), offered_to=",".join(str(v.id) for v in near))
        s.add(t)
        s.commit()
        reached = [self.tg.send(v.chat_id, view.offer(t, home.address), [("Accept", f"acc:{t.id}")]) for v in near]
        if not any(reached):
            self._to_officer(s, t)

    def _to_officer(self, s, t):
        r, b = s.get(Resident, t.resident_id), s.get(Block, t.block_id)
        t.status = "officer"
        s.add(t)
        s.commit()
        chat = env("DUTY_OFFICER_CHAT_ID")
        if not self.tg.send(int(chat) if chat else None, view.officer(t, r, b.address)):
            log.error("DUTY OFFICER NOT REACHED for task %s; it is on the dashboard", t.id)
        self._caregiver(s, r, "no_volunteer", t.drill)

    # ---- replies -----------------------------------------------------------------------
    def tap(self, chat_id: int, data: str) -> str:
        """Handle a button. Returns a short toast for the person who tapped."""
        action, _, rest = data.partition(":")
        ident, _, outcome = rest.partition(":")
        if not ident.isdigit():
            return "Unknown button"
        with self.lock, self.db() as s:
            if action in ("ok", "help"):
                return self._reply(s, chat_id, action, int(ident))
            if action in ("acc", "arr", "out"):
                return self._volunteer(s, chat_id, action, int(ident), outcome)
        return "Unknown button"

    def _reply(self, s, chat_id, action, alert_id):
        a = s.get(Alert, alert_id)
        r = s.get(Resident, a.resident_id) if a else None
        if not r or r.chat_id != chat_id:
            return "This button is not for you"
        a.replied_at = a.replied_at or self.clock()
        if action == "help":
            first = a.status != "help"
            self._open_task(s, a, r, "need_help")
            if first:
                self.tg.send(chat_id, view.simple("ack_help", r.language, a.drill))
                self._caregiver(s, r, "help", a.drill)
            return "OK"
        if a.status == "help":  # a call for help stays open until a person has checked
            s.add(a)
            s.commit()
            return "Someone will still check on you"
        for other in s.exec(select(Alert).where(Alert.resident_id == r.id, Alert.drill == a.drill,
                                                Alert.status.in_(("sent", "reminded", "escalated")))).all():
            other.status = "ok"
            other.replied_at = other.replied_at or self.clock()
            s.add(other)
        for t in s.exec(select(Task).where(Task.resident_id == r.id, Task.reason == "no_reply",
                                           Task.drill == a.drill, Task.status.in_(OPEN_TASK))).all():
            t.status, t.outcome, t.closed_at = "closed", "resident_replied", self.clock()
            s.add(t)
            v = s.get(Volunteer, t.volunteer_id) if t.volunteer_id else None
            if v:
                self.tg.send(v.chat_id, view.finish(f"Task {t.id}: the resident has replied that they are OK. Thank you.", drill=t.drill))
        s.commit()
        self.tg.send(chat_id, view.simple("ack_ok", r.language, a.drill))
        return "OK"

    def _volunteer(self, s, chat_id, action, task_id, outcome):
        t = s.get(Task, task_id)
        v = s.exec(select(Volunteer).where(Volunteer.chat_id == chat_id, Volunteer.vetted == True,  # noqa: E712
                                           Volunteer.active == True)).first()  # noqa: E712
        if not t or not v or str(v.id) not in t.offered_to.split(","):
            return "This task is not for you"
        if action == "acc":
            if t.status not in ("offered", "officer"):
                return "This task is already taken or closed"
            if s.exec(select(Task).where(Task.volunteer_id == v.id, Task.status.in_(("accepted", "arrived")))).first():
                return "Please finish your current visit first"
            t.status, t.volunteer_id, t.accepted_at = "accepted", v.id, self.clock()
            s.add(t)
            s.commit()
            r, b = s.get(Resident, t.resident_id), s.get(Block, t.block_id)
            self.tg.send(chat_id, view.accepted(t, r, b.address), [("I have arrived", f"arr:{t.id}")])
            return "Accepted"
        if t.volunteer_id != v.id or t.status not in ("accepted", "arrived"):
            return "This task is already taken or closed"
        if action == "arr":
            t.status = "arrived"
            s.add(t)
            s.commit()
            self.tg.send(chat_id, view.finish("How is the resident?", drill=t.drill), [
                ("They are OK", f"out:{t.id}:ok"), ("Brought to a cool place", f"out:{t.id}:cool_place"),
                ("Called 995", f"out:{t.id}:called_995")])
            return "Thank you"
        if outcome not in ("ok", "cool_place", "called_995"):
            return "Unknown button"
        t.status, t.outcome, t.closed_at = "closed", outcome, self.clock()
        s.add(t)
        s.commit()
        self.tg.send(chat_id, view.finish("Recorded. Thank you for helping.", drill=t.drill))
        return "Recorded"

    # ---- enrolment ---------------------------------------------------------------------
    def handle_update(self, u: dict) -> None:
        if q := u.get("callback_query"):
            toast = self.tap(q["from"]["id"], q.get("data", ""))
            self.tg.call("answerCallbackQuery", callback_query_id=q["id"], text=toast)
            return
        msg = u.get("message") or {}
        chat, text = msg.get("chat", {}), msg.get("text", "").strip()
        if chat.get("type") == "private" and text.startswith("/"):
            self.tg.send(chat["id"], view.finish(self.command(chat["id"], text)))

    def command(self, chat_id: int, text: str) -> str:
        cmd, _, code = text.partition(" ")
        with self.lock, self.db() as s:
            if cmd == "/start" and code:
                for model in (Resident, Caregiver, Volunteer):
                    p = s.exec(select(model).where(model.enrol_code == code.strip())).first()
                    if p:
                        p.chat_id, p.enrol_code, p.active = chat_id, None, True  # codes work once
                        s.add(p)
                        s.commit()
                        return "You are enrolled for heat alerts. Send /stop at any time to leave."
                return "That code is not valid. Please ask the CC staff."
            if cmd in ("/start", "/stop"):
                found = False
                for model in (Resident, Caregiver, Volunteer):
                    for p in s.exec(select(model).where(model.chat_id == chat_id)).all():
                        p.active, found = cmd == "/start", True
                        s.add(p)
                s.commit()
                if not found:
                    return "Please enrol at the community club first."
                return "Heat alerts are on." if cmd == "/start" else "Heat alerts are off. Send /start to turn them on again."
        return "Commands: /start, /stop"
