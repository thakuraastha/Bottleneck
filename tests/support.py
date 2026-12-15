from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import app.security.auth as auth_module
from app.database import build_engine, create_schema, session_factory
from app.security import AuthService, Role

# Production uses 390k PBKDF2 iterations; tests use a lower work factor for speed.
# Stored hashes record their own iteration count, so verification is unaffected.
auth_module.PBKDF2_ITERATIONS = 2_000

ROOT = Path(__file__).resolve().parents[1]
TEST_PASSWORD = "correct-horse-battery-staple"


@dataclass
class Accounts:
    database_url: str
    users: dict[str, str]  # username -> user_id

    def login(self, client, username: str) -> dict[str, str]:
        response = client.post("/auth/login", json={"username": username, "password": TEST_PASSWORD})
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}


def create_accounts(database_url: str) -> Accounts:
    engine = build_engine(database_url)
    create_schema(engine)
    with session_factory(engine)() as session:
        service = AuthService(session)
        users = {}
        for username, role in (
            ("viewer", Role.VIEWER),
            ("analyst", Role.ANALYST),
            ("approver", Role.APPROVER),
            ("approver2", Role.APPROVER),
        ):
            users[username] = service.create_user(username=username, role=role, password=TEST_PASSWORD).user_id
        users["intake"] = service.create_user(username="intake", role=Role.INGEST, password=None).user_id
    engine.dispose()
    return Accounts(database_url, users)


EVENT = {
    "event_type": "SUPPLIER_DELAY",
    "source_system": "integration_test",
    "entity_id": "PO-X7-1001",
    "timestamp": "2026-01-15T09:00:00Z",
    "payload": {"supplier_id": "SUP-A", "component_id": "MOTOR-X7", "order_id": "PO-X7-1001"},
    "idempotency_key": "support-delay-1",
}


def seeded_database(tmp_path: Path, name: str) -> tuple[str, Accounts]:
    from scripts.seed_database import seed

    url = f"sqlite:///{tmp_path / name}"
    seed(database_url=url, data_dir=ROOT / "data")
    return url, create_accounts(url)


def create_incident(client, headers, **overrides) -> str:
    response = client.post("/events", json={**EVENT, **overrides}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["incident_id"]


def run_deterministic(client, headers, incident_id: str) -> dict:
    response = client.post(f"/incidents/{incident_id}/run", json={"mode": "deterministic"}, headers=headers)
    assert response.status_code == 202, response.text
    return response.json()


def pending_strategies(client, headers, incident_id: str) -> list[dict]:
    rows = client.get(f"/incidents/{incident_id}/strategies", headers=headers).json()
    return [row for row in rows if row["approval_status"] == "PENDING_APPROVAL"]


def recommended(client, headers, incident_id: str) -> dict:
    rows = client.get(f"/incidents/{incident_id}/strategies", headers=headers).json()
    matches = [row for row in rows if (row.get("explanation") or {}).get("is_recommended")
               and row["approval_status"] in {"PENDING_APPROVAL", "APPROVED"}]
    assert matches, "no recommended open strategy"
    return max(matches, key=lambda row: row["created_at"])


def approval_body(strategy: dict, **extra) -> dict:
    must = strategy["explanation"]["approval_requirements"]["must_acknowledge"]
    return {
        "strategy_id": strategy["strategy_id"],
        "revision": strategy["revision"],
        "content_hash": strategy["content_hash"],
        "acknowledged_uncertainties": must,
        **extra,
    }
