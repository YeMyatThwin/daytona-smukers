import os

# Set before the app loads .env, so no test can reach a paid or live service.
for k in ("DASHSCOPE_API_KEY", "DAYTONA_API_KEY", "TELEGRAM_BOT_TOKEN", "ONEMAP_EMAIL", "ONEMAP_PASSWORD", "NOSANA_ENDPOINT"):
    os.environ[k] = ""
os.environ["DUTY_OFFICER_CHAT_ID"] = "9001"
os.environ["DATABASE_URL"] = "sqlite://"

import httpx  # noqa: E402
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("A test tried to use the network")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
