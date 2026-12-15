"""Authentication and role-based authorization enforced by the backend."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api import create_app
from app.database import build_engine, session_factory
from app.database.tables import AuditLogRow, AuthTokenRow, UserRow
from tests.support import EVENT, TEST_PASSWORD, create_incident, seeded_database

PUBLIC = {"/health", "/ready", "/auth/login", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}


def _protected_routes(app):
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", None) or set()
        if not methods or path in PUBLIC or path.startswith("/a2a") or path == "/":
            continue
        for method in methods - {"HEAD", "OPTIONS"}:
            yield method, path.replace("{incident_id}", "X").replace("{workflow_run_id}", "X").replace("{strategy_id}", "X")


def test_every_non_public_route_requires_authentication(tmp_path) -> None:
    url, _ = seeded_database(tmp_path, "unauth.db")
    app = create_app(url)
    with TestClient(app) as client:
        routes = list(_protected_routes(app))
        assert len(routes) >= 30
        for method, path in routes:
            response = client.request(method, path, json={})
            assert response.status_code == 401, (method, path, response.status_code)
            assert response.headers.get("WWW-Authenticate") == "Bearer"
        bogus = client.get("/incidents", headers={"Authorization": "Bearer not-a-real-token"})
        assert bogus.status_code == 401


def test_role_escalation_is_refused_by_the_backend(tmp_path) -> None:
    url, accounts = seeded_database(tmp_path, "escalation.db")
    with TestClient(create_app(url)) as client:
        viewer = accounts.login(client, "viewer")
        analyst = accounts.login(client, "analyst")
        approver = accounts.login(client, "approver")
        incident_id = create_incident(client, analyst)
        decision = {"strategy_id": "x", "revision": 1, "content_hash": "sha256:" + "0" * 64}

        # viewer: read-only
        assert client.get("/incidents", headers=viewer).status_code == 200
        assert client.post("/events", json={**EVENT, "idempotency_key": "v"}, headers=viewer).status_code == 403
        assert client.post(f"/incidents/{incident_id}/run", json={"mode": "deterministic"}, headers=viewer).status_code == 403
        assert client.post(f"/incidents/{incident_id}/approve", json=decision, headers=viewer).status_code == 403
        assert client.post(f"/incidents/{incident_id}/sensitivity", json={"overrides": {}}, headers=viewer).status_code == 403
        # analyst: cannot decide
        assert client.post(f"/incidents/{incident_id}/approve", json=decision, headers=analyst).status_code == 403
        assert client.post(f"/incidents/{incident_id}/reject", json={**decision, "reason": "x"}, headers=analyst).status_code == 403
        # approver: cannot author strategies, change assumptions, or start runs
        assert client.post(f"/incidents/{incident_id}/run", json={"mode": "deterministic"}, headers=approver).status_code == 403
        assert client.put(f"/incidents/{incident_id}/assumptions",
                          json={"assumptions": {"budget": 1}, "reason": "escalate"}, headers=approver).status_code == 403
        assert client.post(f"/incidents/{incident_id}/strategies", json={
            "strategy_type": "FULL_SWITCH", "allocations": [{"supplier_id": "SUP-C", "quantity": 1000}],
            "rationale": "approver authoring",
        }, headers=approver).status_code == 403

    engine = build_engine(url)
    with session_factory(engine)() as session:
        denied = session.scalars(select(AuditLogRow).where(AuditLogRow.outcome == "DENIED")).all()
        assert len(denied) >= 9
    engine.dispose()


def test_ingest_service_token_can_only_ingest(tmp_path) -> None:
    url, accounts = seeded_database(tmp_path, "ingest.db")
    engine = build_engine(url)
    from app.security import AuthService

    with session_factory(engine)() as session:
        token = AuthService(session).issue_service_token("intake", days=1)
    engine.dispose()
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(create_app(url)) as client:
        assert client.post("/events", json=EVENT, headers=headers).status_code == 201
        assert client.get("/incidents", headers=headers).status_code == 403
        # service accounts have no password and cannot log in interactively
        assert client.post("/auth/login", json={"username": "intake", "password": TEST_PASSWORD}).status_code == 401


def test_expired_revoked_and_disabled_sessions_are_rejected(tmp_path) -> None:
    url, accounts = seeded_database(tmp_path, "sessions.db")
    engine = build_engine(url)
    sessions = session_factory(engine)
    with TestClient(create_app(url)) as client:
        expired = accounts.login(client, "viewer")
        with sessions() as session:
            row = session.scalars(select(AuthTokenRow)).first()
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            session.commit()
        response = client.get("/incidents", headers=expired)
        assert response.status_code == 401 and "expired" in response.json()["detail"]

        revoked = accounts.login(client, "viewer")
        assert client.get("/auth/me", headers=revoked).json()["role"] == "viewer"
        assert client.post("/auth/logout", headers=revoked).status_code == 204
        assert client.get("/incidents", headers=revoked).status_code == 401

        disabled = accounts.login(client, "analyst")
        with sessions() as session:
            user = session.scalar(select(UserRow).where(UserRow.username == "analyst"))
            user.active = False
            session.commit()
        assert client.get("/incidents", headers=disabled).status_code == 401
        assert client.post("/auth/login", json={"username": "analyst", "password": TEST_PASSWORD}).status_code == 401
    engine.dispose()


def test_tokens_are_stored_only_as_digests_and_login_locks_out(tmp_path) -> None:
    url, accounts = seeded_database(tmp_path, "lockout.db")
    engine = build_engine(url)
    with TestClient(create_app(url)) as client:
        headers = accounts.login(client, "viewer")
        raw = headers["Authorization"].split()[1]
        with session_factory(engine)() as session:
            stored = [row.token_digest for row in session.scalars(select(AuthTokenRow))]
            assert raw not in stored and all(len(d) == 64 for d in stored)
            user = session.scalar(select(UserRow).where(UserRow.username == "viewer"))
            assert TEST_PASSWORD not in (user.password_hash or "")

        for _ in range(5):
            assert client.post("/auth/login", json={"username": "approver", "password": "wrong-password"}).status_code == 401
        locked = client.post("/auth/login", json={"username": "approver", "password": TEST_PASSWORD})
        assert locked.status_code == 401 and "locked" in locked.json()["detail"]
        unknown = client.post("/auth/login", json={"username": "nobody", "password": "x"})
        assert unknown.status_code == 401 and unknown.json()["detail"] == "invalid username or password"
    engine.dispose()


def test_reviewer_identity_cannot_be_supplied_in_request_body(tmp_path) -> None:
    url, accounts = seeded_database(tmp_path, "impersonation.db")
    with TestClient(create_app(url)) as client:
        approver = accounts.login(client, "approver")
        analyst = accounts.login(client, "analyst")
        incident_id = create_incident(client, analyst)
        response = client.post(f"/incidents/{incident_id}/approve", json={
            "strategy_id": "x", "revision": 1, "content_hash": "sha256:" + "0" * 64, "decided_by": "Chief Procurement Officer",
        }, headers=approver)
        assert response.status_code == 422
        assert "decided_by" in response.text


@pytest.mark.anyio
async def test_a2a_endpoint_requires_service_token() -> None:
    from app.a2a.server import build_a2a_app

    app = build_a2a_app(base_url="http://test")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/.well-known/agent-card.json")).status_code == 401
        from app.a2a.auth import service_token

        ok = await client.get("/.well-known/agent-card.json", headers={"Authorization": f"Bearer {service_token()}"})
        assert ok.status_code == 200


def test_secret_based_bootstrap_creates_accounts_and_ingest_token(tmp_path, monkeypatch) -> None:
    from app.database import create_schema
    from app.security.bootstrap import bootstrap_from_environment

    url = f"sqlite:///{tmp_path / 'bootstrap.db'}"
    engine = build_engine(url)
    create_schema(engine)
    token = "t" * 40
    monkeypatch.setenv("BOTTLENECK_BOOTSTRAP_USERS", "ops-lead:approver,planner:analyst,ghost:viewer,bad:admin")
    monkeypatch.setenv("BOTTLENECK_BOOTSTRAP_PASSWORD_OPS_LEAD", "approver-secret-123")
    monkeypatch.setenv("BOTTLENECK_BOOTSTRAP_PASSWORD_PLANNER", "planner-secret-123")
    monkeypatch.setenv("BOTTLENECK_INGEST_TOKEN", token)
    with session_factory(engine)() as session:
        created = bootstrap_from_environment(session)
        again = bootstrap_from_environment(session)  # idempotent across restarts
        roles = {row.username: row.role for row in session.scalars(select(UserRow))}
    assert created == ["ops-lead", "planner", "email-intake"] and again == ["email-intake"]
    assert roles == {"ops-lead": "approver", "planner": "analyst", "email-intake": "ingest"}  # ghost: no password; bad: no role
    with TestClient(create_app(url)) as client:
        assert client.post("/events", json=EVENT, headers={"Authorization": f"Bearer {token}"}).status_code == 422  # unseeded DB, but authenticated
        assert client.post("/auth/login", json={"username": "ops-lead", "password": "approver-secret-123"}).status_code == 200
    engine.dispose()
