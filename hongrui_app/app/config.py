import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import certifi
import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
load_dotenv(ROOT.parent / ".env")  # shared .env at the repo root
# python.org builds on macOS ship without CA certificates, which breaks the Daytona SDK.
os.environ.setdefault("SSL_CERT_FILE", certifi.where())
RULES = yaml.safe_load((ROOT / "config/rules.yaml").read_text())
SGT = ZoneInfo("Asia/Singapore")


def env(name: str, default: str = "") -> str:
    return os.getenv(name) or default


def flag(name: str, default: bool = False) -> bool:
    return env(name, str(default)).lower() in ("1", "true", "yes")


def now_sg() -> datetime:
    """All times in the app are naive Singapore time."""
    return datetime.now(SGT).replace(tzinfo=None)
