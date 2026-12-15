from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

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


@pytest.fixture
def accounts_factory():
    return create_accounts
