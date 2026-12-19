"""CONTROLLER: dashboard page and JSON API, all behind the staff password."""
import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field
from sqlmodel import func, select

from app.config import ROOT, RULES, env, flag, now_sg
from app.controllers import copilot
from app.models import (Alert, Block, CoolPlace, CostLog, Forecast, Resident, Task, Volunteer,
                        session)
from app.services import ai


def staff(cred: HTTPBasicCredentials = Depends(HTTPBasic())):
    want = env("DASHBOARD_PASSWORD")
    if not want:
        raise HTTPException(503, "Set DASHBOARD_PASSWORD in .env")
    if not secrets.compare_digest(cred.password.encode(), want.encode()):
        raise HTTPException(401, "Wrong password", {"WWW-Authenticate": "Basic"})


router = APIRouter(dependencies=[Depends(staff)])


class Text(BaseModel):
    text: str = Field(min_length=3, max_length=500)


class Drill(BaseModel):
    block_id: str
    wbgt: float = Field(ge=25, le=40)


def guarded(fn, *args):
    try:
        return fn(*args)
    except (ValueError, ai.BudgetExceeded) as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}. {ai.last_error}".strip())


@router.get("/")
def dashboard():
    return FileResponse(ROOT / "app/views/dashboard.html")


@router.get("/risk")
def risk():
    with session() as s:
        out = []
        for b in s.exec(select(Block)).all():
            f = s.exec(select(Forecast).where(Forecast.block_id == b.id).order_by(Forecast.time)).all()
            peak = max(f, key=lambda x: x.wbgt, default=None)
            band = "none" if not peak else next(
                (k for k in ("high", "moderate") if peak.wbgt >= RULES["bands"][k]), "low")
            out.append({"block": b.id, "address": b.address, "lat": b.lat, "lon": b.lon, "band": band,
                        "peak_wbgt": peak and peak.wbgt, "peak_at": peak and peak.time,
                        "low_confidence": bool(peak and peak.low_confidence),
                        "forecast": [{"time": x.time, "wbgt": x.wbgt} for x in f]})
        return out


@router.get("/api/overview")
def overview(request: Request):
    """Block-level counts only: no names or unit numbers."""
    day = now_sg().replace(hour=0, minute=0, second=0, microsecond=0)
    with session() as s:
        def by_block(model, *where):
            return dict(s.exec(select(model.block_id, func.count()).where(*where).group_by(model.block_id)).all())
        res, vol = by_block(Resident, Resident.active == True), by_block(Volunteer, Volunteer.active == True)  # noqa: E712
        waiting = by_block(Alert, Alert.sent_at >= day, Alert.replied_at.is_(None))
        tasks = s.exec(select(Task).where(Task.status != "closed").order_by(Task.created_at)).all()
        cost = s.exec(select(CostLog.model, func.sum(CostLog.units), func.sum(CostLog.est_usd)).group_by(CostLog.model)).all()
        alerts = s.exec(select(Alert).where(Alert.sent_at >= day)).all()
        return {
            "blocks": [{**b, "residents": res.get(b["block"], 0), "volunteers": vol.get(b["block"], 0),
                        "waiting": waiting.get(b["block"], 0)} for b in risk()],
            "places": s.exec(select(CoolPlace)).all(),
            "tasks": [{"id": t.id, "block": t.block_id, "reason": t.reason, "status": t.status,
                       "created_at": t.created_at, "drill": t.drill} for t in tasks],
            "alerts": len(alerts), "replied": sum(a.replied_at is not None for a in alerts),
            "costs": [{"model": m, "units": u, "usd": round(c, 5)} for m, u, c in cost],
            "telegram": bool(env("TELEGRAM_BOT_TOKEN")), "officer": bool(env("DUTY_OFFICER_CHAT_ID")),
            "data_error": request.app.state.data_error, "ai_error": ai.last_error, "demo": flag("DEMO_MODE")}


@router.get("/api/tasks/{task_id}")
def task_detail(task_id: int):
    """The CC officer needs the name and unit to visit. Opened one task at a time."""
    with session() as s:
        t = s.get(Task, task_id)
        if not t or t.status == "closed":
            raise HTTPException(404, "No open task with that number")
        r, b = s.get(Resident, t.resident_id), s.get(Block, t.block_id)
        return {"name": r.name, "address": b.address, "unit": r.unit}


@router.post("/api/copilot")
def ask(body: Text):
    return guarded(copilot.ask, body.text)


@router.post("/api/broadcasts")
def draft(body: Text):
    return guarded(copilot.draft_broadcast, body.text)


@router.post("/api/broadcasts/{broadcast_id}/approve")
def approve(broadcast_id: int, request: Request):
    return {"sent": guarded(copilot.approve_broadcast, broadcast_id, request.app.state.alerts)}


@router.get("/api/summary")
def summary():
    return guarded(copilot.daily_summary)


@router.post("/api/drill")
def drill(body: Drill, request: Request):
    if not flag("DEMO_MODE"):
        raise HTTPException(403, "Drills need DEMO_MODE=true")
    at = now_sg() + timedelta(hours=1)
    return {"sent": request.app.state.alerts.evaluate({body.block_id: [(at, body.wbgt)]}, drill=True)}
