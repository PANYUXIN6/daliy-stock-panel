from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.settings import router
from app.services import preferences


def test_retired_mining_schedule_is_absent_and_cannot_be_enabled(private_owner):
    legacy = {
        "mining_schedule_enabled": False,
        "mining_schedule_weekday": 4,
        "mining_budget_profile": "strict",
        "mining_schedule_owner_id": private_owner.id,
    }
    preferences.save(legacy)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.put("/api/settings/preferences/mining-schedule", json={
            "mining_schedule_enabled": True, "mining_schedule_weekday": 1,
            "mining_budget_profile": "balanced",
        })
        assert response.status_code == 404
        assert {k: preferences.load().get(k) for k in legacy} == legacy
        # Existing enabled preferences must also stay out of the public response.
        preferences.save({"mining_schedule_enabled": True})
        result = client.get("/api/settings/preferences")
        assert result.status_code == 200
        assert legacy.keys().isdisjoint(result.json())
        assert "/api/settings/preferences/mining-schedule" not in app.openapi()["paths"]
