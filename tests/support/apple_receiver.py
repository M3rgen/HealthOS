"""Synthetic phone receiver requests with an untouched ASGI application."""

import json

import httpx

from app import main
from app.core.config import Settings
from app.core.receiver_endpoints import APPLE_RECEIVER_PATH

PHONE = "https://phone-fixture.example"
TOKEN = "fixture-apple-receiver-token-never-live-498"
UI_TOKEN = "fixture-apple-ui-token-never-live-706"
GOOGLE_AUTH = "Bearer fixture-google-token-never-live-813"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PRIVATE_VALUE = "Synthetic-Canary-2119"


def payload(source=PRIVATE_VALUE):
    return (
        json.dumps(
            {
                "data": {
                    "metrics": [
                        {
                            "name": "step_count",
                            "units": "count",
                            "data": [
                                {
                                    "qty": 32107,
                                    "date": "2096-05-31 23:59:58 +0000",
                                    "source": source,
                                }
                            ],
                        }
                    ],
                }
            },
            indent=2,
        ).encode()
        + b"\n"
    )


def build(monkeypatch, sessions, tmp_path, **overrides):
    token_file = tmp_path / "receiver"
    token_file.write_text(TOKEN + "\n")
    token_file.chmod(0o600)
    settings = Settings(
        _env_file=None,
        **(
            {
                "app_env": "test",
                "app_ui_token": UI_TOKEN,
                "healthos_sources": "apple",
                "apple_receiver_enabled": True,
                "apple_receiver_token_file": token_file,
                "apple_receiver_endpoint_uri": PHONE + APPLE_RECEIVER_PATH,
                "google_health_webhook_authorization": GOOGLE_AUTH,
            }
            | overrides
        ),
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "SessionLocal", sessions)
    return main.create_app(), token_file


def client(app, base=PHONE):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=base)
