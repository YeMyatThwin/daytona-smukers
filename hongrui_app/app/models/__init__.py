"""MODEL layer: tables and the database session."""
from pydantic import NaiveDatetime as datetime  # local Singapore time, stored without a zone
from typing import Optional

from sqlalchemy import event
from sqlmodel import Field, Session, SQLModel, create_engine

from app.config import ROOT, RULES, env


class Block(SQLModel, table=True):
    id: str = Field(primary_key=True)
    address: str
    lat: float
    lon: float
    heat_offset: float = 0


class Caregiver(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    chat_id: Optional[int] = Field(default=None, index=True)
    enrol_code: Optional[str] = Field(default=None, index=True)
    active: bool = True


class Resident(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    unit: str
    block_id: str = Field(foreign_key="block.id", index=True)
    language: str = "en"
    age_band: str = "65-74"
    lives_alone: bool = False
    no_aircon: bool = False
    mobility_needs: bool = False
    wants_voice: bool = False
    caregiver_id: Optional[int] = Field(default=None, foreign_key="caregiver.id")
    chat_id: Optional[int] = Field(default=None, index=True)
    enrol_code: Optional[str] = Field(default=None, index=True)
    active: bool = True

    @property
    def high_vulnerability(self) -> bool:
        score = {"75-84": 1, "85+": 2}.get(self.age_band, 0)
        score += self.lives_alone + self.no_aircon + self.mobility_needs
        return score >= RULES["high_vulnerability_min_score"]


class Volunteer(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    block_id: str = Field(foreign_key="block.id")
    vetted: bool = False
    chat_id: Optional[int] = Field(default=None, index=True)
    enrol_code: Optional[str] = Field(default=None, index=True)
    active: bool = True


class CoolPlace(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    lat: float
    lon: float
    opens: str  # HH:MM
    closes: str


class Forecast(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    block_id: str = Field(foreign_key="block.id", index=True)
    time: datetime
    wbgt: float
    low_confidence: bool = False
    updated_at: datetime


class Alert(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    resident_id: int = Field(foreign_key="resident.id", index=True)
    block_id: str
    band: str  # moderate | high
    kind: str  # advisory | alert
    heat_at: datetime
    peak_wbgt: float
    sent_at: datetime
    delivered: bool = False
    status: str = Field(default="sent", index=True)  # sent | reminded | escalated | ok | help
    replied_at: Optional[datetime] = None
    drill: bool = False


class Task(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    alert_id: int = Field(foreign_key="alert.id", index=True)
    resident_id: int = Field(foreign_key="resident.id", index=True)
    block_id: str
    reason: str  # no_reply | need_help
    status: str = Field(default="offered", index=True)  # offered | officer | accepted | arrived | closed
    offered_to: str = ""  # comma-separated volunteer ids
    volunteer_id: Optional[int] = None
    created_at: datetime
    accepted_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    outcome: Optional[str] = None  # ok | cool_place | called_995 | resident_replied
    drill: bool = False


class Broadcast(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    texts_json: str
    status: str = "draft"  # draft | sent
    created_at: datetime
    sent_count: int = 0


class CostLog(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    at: datetime
    service: str
    model: str
    units: int
    est_usd: float


def make_engine(url: str):
    eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 15})

    @event.listens_for(eng, "connect")
    def _pragma(conn, _):
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")

    return eng


engine = make_engine(env("DATABASE_URL", f"sqlite:///{ROOT / 'heatwave.db'}"))


def session(eng=None) -> Session:
    return Session(eng or engine, expire_on_commit=False)
