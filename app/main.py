"""Single process: web dashboard, API, Telegram bot and scheduler. Run: python -m app.main"""
import logging
import threading
from contextlib import asynccontextmanager

import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI
from sqlmodel import SQLModel

from app.config import env, now_sg
from app.controllers import web
from app.controllers.alerts import AlertController
from app.models import engine
from app.models.seed import seed
from app.services.telegram import Telegram
from app.services.weather import refresh_forecasts

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("heatwave")


def data_job(app: FastAPI) -> None:
    try:
        refresh_forecasts()
        app.state.data_error = ""
    except Exception as e:
        app.state.data_error = f"Forecast refresh failed: {type(e).__name__}"
        log.exception("Forecast refresh failed; the last forecast stays in use")
    if app.state.alerts.tg.token:
        log.info("Alerts sent: %s", app.state.alerts.evaluate())


@asynccontextmanager
async def lifespan(app: FastAPI):
    SQLModel.metadata.create_all(engine)
    seed(engine)
    tg, stop = Telegram(), threading.Event()
    app.state.alerts, app.state.data_error = AlertController(tg), ""
    if tg.token:
        threading.Thread(target=tg.poll, args=(app.state.alerts.handle_update, stop), daemon=True).start()
    else:
        log.error("TELEGRAM_BOT_TOKEN is not set: no alerts will be sent")
    sched = BackgroundScheduler(job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 300},
                                timezone="Asia/Singapore")
    sched.add_job(data_job, "interval", minutes=15, args=[app], next_run_time=now_sg())
    sched.add_job(app.state.alerts.tick, "interval", seconds=30)
    sched.start()
    yield
    stop.set()
    sched.shutdown(wait=False)


app = FastAPI(title="Heatwave Alert Router", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(web.router)

if __name__ == "__main__":
    uvicorn.run(app, host=env("HOST", "127.0.0.1"), port=int(env("PORT", "8000")))
