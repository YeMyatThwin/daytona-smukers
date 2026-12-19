"""SQLModel schema for Heatwave Alert Router."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Block(SQLModel, table=True):
    block_id: str = Field(primary_key=True)
    name: str
    planning_area: str = "Marine Parade"
    lat: float
    lon: float
    building_density: float = 0.0
    tree_cover_pct: float = 0.0
    open_space_pct: float = 0.0
    landsat_lst_delta_c: float = 0.0
    ema_cooling_load_proxy: float = 0.0
    heat_offset_c: float = 0.0


class CoolPlace(SQLModel, table=True):
    place_id: str = Field(primary_key=True)
    name: str
    category: str
    address: str
    lat: float
    lon: float
    open_hour: int = 8
    close_hour: int = 22
    barrier_free: bool = True
    sheltered_access: bool = True
    air_conditioned: bool = True
    notes: str = ""


class Caregiver(SQLModel, table=True):
    caregiver_id: str = Field(primary_key=True)
    display_name: str
    relationship: str = "Family"
    language: str = "en"
    telegram_chat_id: Optional[str] = None
    enrolment_code: str = Field(unique=True, index=True)


class Resident(SQLModel, table=True):
    resident_id: str = Field(primary_key=True)
    display_name: str
    block_id: str = Field(foreign_key="block.block_id", index=True)
    # Unit number is strictly restricted: NEVER sent to LLMs, maps, or copilot DB copy.
    unit_number: str
    age_band: str = "65-74"
    language: str = "en"
    lives_alone: bool = False
    no_air_con: bool = False
    mobility_needs: bool = False
    caregiver_id: Optional[str] = Field(default=None, foreign_key="caregiver.caregiver_id")
    telegram_chat_id: Optional[str] = None
    enrolment_code: str = Field(unique=True, index=True)
    opted_out: bool = False
    consent_recorded_at: datetime = Field(default_factory=utcnow)


class Volunteer(SQLModel, table=True):
    volunteer_id: str = Field(primary_key=True)
    display_name: str
    block_id: str = Field(foreign_key="block.block_id", index=True)
    languages: str = "en"
    vetted: bool = False
    available: bool = True
    telegram_chat_id: Optional[str] = None
    enrolment_code: str = Field(unique=True, index=True)


class WeatherReading(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    source: str = Field(index=True)  # "nea_wbgt" | "open_meteo" | "replay"
    station_id: str = ""
    station_name: str = ""
    lat: float = 0.0
    lon: float = 0.0
    wbgt_c: float
    temperature_c: Optional[float] = None
    humidity_pct: Optional[float] = None
    wind_ms: Optional[float] = None
    shortwave_wm2: Optional[float] = None
    recorded_at: datetime = Field(default_factory=utcnow, index=True)


class ForecastSnapshot(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    block_id: str = Field(foreign_key="block.block_id", index=True)
    target_time: datetime = Field(index=True)
    horizon_hours: int
    raw_wbgt_c: float
    bias_correction_c: float = 0.0
    block_offset_c: float = 0.0
    forecast_wbgt_c: float
    confidence_low_c: float
    confidence_high_c: float
    low_confidence: bool = False
    band: str = "low"  # "low" | "moderate" | "high"
    source: str = "open_meteo+nea"
    created_at: datetime = Field(default_factory=utcnow, index=True)


class Alert(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    resident_id: str = Field(foreign_key="resident.resident_id", index=True)
    block_id: str = Field(foreign_key="block.block_id", index=True)
    target_time: datetime
    forecast_wbgt_c: float
    band: str  # "moderate" | "high"
    action: str  # "morning_advisory" | "alert"
    language: str = "en"
    vulnerability_tier: str = "standard"  # "standard" | "high"
    personal_risk_score: float = 0.0
    cool_place_id: Optional[str] = Field(default=None, foreign_key="coolplace.place_id")
    route_text: str = ""
    route_url: str = ""
    message_text: str = ""
    voice_note_path: Optional[str] = None
    # Status: "sent" | "delivery_failed" | "replied_ok" | "needs_help" | "reminded" | "escalated" | "closed"
    status: str = Field(default="sent", index=True)
    check_in_required: bool = True
    caregiver_notified: bool = False
    reminder_sent: bool = False
    delivery_channel: str = "telegram"
    sent_at: datetime = Field(default_factory=utcnow, index=True)
    reminded_at: Optional[datetime] = None
    replied_at: Optional[datetime] = None
    reply_raw: Optional[str] = None


class Task(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    alert_id: int = Field(foreign_key="alert.id", index=True)
    resident_id: str = Field(foreign_key="resident.resident_id", index=True)
    block_id: str = Field(foreign_key="block.block_id", index=True)
    offered_volunteer_ids: str = ""  # comma-separated IDs (up to 3 nearest)
    accepted_volunteer_id: Optional[str] = Field(default=None, foreign_key="volunteer.volunteer_id")
    # Status: "offered" | "accepted" | "arrived" | "duty_officer_alerted" | "closed"
    status: str = Field(default="offered", index=True)
    # Outcome: "ok" | "brought_to_cool_place" | "called_995"
    outcome: Optional[str] = None
    notes: str = ""
    created_at: datetime = Field(default_factory=utcnow, index=True)
    accepted_at: Optional[datetime] = None
    arrived_at: Optional[datetime] = None
    duty_officer_alerted_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None


class BroadcastDraft(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    title: str
    target_band: str = "moderate"
    block_scope: str = "all"
    language: str = "en"
    body_text: str
    status: str = "pending_approval"  # "pending_approval" | "approved" | "rejected"
    approved_by: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)
    approved_at: Optional[datetime] = None


class CostLog(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    service: str = Field(index=True)  # "qwen" | "nosana" | "daytona"
    model: str = Field(index=True)
    purpose: str  # "writer" | "tts" | "asr" | "copilot_sql" | "copilot_summary" | "daily_summary"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    fallback_used: bool = False
    created_at: datetime = Field(default_factory=utcnow, index=True)


class AuditEvent(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    event_type: str = Field(index=True)
    actor: str = "system"
    block_id: Optional[str] = None
    summary: str
    created_at: datetime = Field(default_factory=utcnow, index=True)
