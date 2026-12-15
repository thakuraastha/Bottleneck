"""Version-bound approval acceptance cases (spec section 3)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api import create_app
from app.database import build_engine, session_factory
from app.database.tables import ExecutionPlanRow, HumanDecisionRow, RecoveryStrategyRow, SupplierRow
from tests.support import (
    approval_body,
    create_incident,
    pending_strategies,
    recommended,
    run_deterministic,
    seeded_database,
)


@pytest.fixture
def ready_incident(tmp_path, monkeypatch):
    monkeypatch.setenv("K_SERVICE", "test-inline")  # execute runs inline so tests are deterministic
    url, accounts = seeded_database(tmp_path, "approval.db")
    client = TestClient(create_app(url))
    client.__enter__()
    headers = {name: accounts.login(client, name) for name in ("viewer", "analyst", "approver", "approver2")}
    incident_id = create_incident(client, headers["analyst"])
    run = run_deterministic(client, headers["analyst"], incident_id)
    assert run["status"] == "WAITING_FOR_REVIEW", run
    engine = build_engine(url)
    yield client, headers, incident_id, session_factory(engine)
    client.__exit__(None, None, None)
    engine.dispose()


def _plans(sessions, incident_id):
    with sessions() as session:
        return session.scalars(select(ExecutionPlanRow).where(ExecutionPlanRow.incident_id == incident_id)).all()


def test_viewer_and_analyst_cannot_approve(ready_incident) -> None:
    client, h, incident_id, sessions = ready_incident
    body = approval_body(recommended(client, h["viewer"], incident_id))
    assert client.post(f"/incidents/{incident_id}/approve", json=body, headers=h["viewer"]).status_code == 403
    assert client.post(f"/incidents/{incident_id}/approve", json=body, headers=h["analyst"]).status_code == 403
    assert _plans(sessions, incident_id) == []


def test_approval_records_authenticated_identity_and_binds_plan_to_hash(ready_incident) -> None:
    client, h, incident_id, sessions = ready_incident
    strategy = recommended(client, h["viewer"], incident_id)
    response = client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver"])
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["approval_status"] == "APPROVED" and result["revision"] == strategy["revision"]
    with sessions() as session:
        decision = session.scalar(select(HumanDecisionRow))
        assert decision.decided_by_role == "approver" and decision.decided_by == "approver"
        assert decision.content_hash == strategy["content_hash"]
        plan = session.scalar(select(ExecutionPlanRow))
        assert plan.status == "AUTHORIZED" and plan.content_hash == strategy["content_hash"]
        assert plan.plan_data["real_orders_executed"] is False
    workflow = client.get(f"/incidents/{incident_id}/workflow", headers=h["viewer"]).json()
    assert workflow["workflow_runs"][-1]["status"] == "COMPLETED"


def test_unverified_assumptions_must_be_acknowledged(ready_incident) -> None:
    client, h, incident_id, _ = ready_incident
    strategy = recommended(client, h["viewer"], incident_id)
    assert strategy["explanation"]["approval_requirements"]["must_acknowledge"] == ["logistics_capacity"]
    response = client.post(f"/incidents/{incident_id}/approve",
                           json=approval_body(strategy, acknowledged_uncertainties=[]), headers=h["approver"])
    assert response.status_code == 422 and "logistics_capacity" in response.text


def test_revision_one_cannot_authorize_revision_two(ready_incident) -> None:
    client, h, incident_id, _ = ready_incident
    first = recommended(client, h["viewer"], incident_id)
    changed = client.put(f"/incidents/{incident_id}/assumptions", json={
        "assumptions": {"transport_capacity_units": 5000}, "reason": "carrier confirmed lane capacity",
    }, headers=h["analyst"])
    assert changed.status_code == 200, changed.text
    assert first["strategy_id"] in changed.json()["invalidated_strategy_ids"]

    second = next(row for row in client.get(f"/incidents/{incident_id}/strategies", headers=h["viewer"]).json()
                  if row["strategy_key"] == first["strategy_key"] and row["revision"] == first["revision"] + 1)
    assert second["approval_status"] == "PENDING_APPROVAL" and second["content_hash"] != first["content_hash"]

    # old approval request (revision 1) is refused
    stale = client.post(f"/incidents/{incident_id}/approve", json=approval_body(first), headers=h["approver"])
    assert stale.status_code == 409
    # revision 2 id with revision 1 number or hash is refused
    mixed_revision = approval_body(second, revision=first["revision"])
    assert client.post(f"/incidents/{incident_id}/approve", json=mixed_revision, headers=h["approver"]).status_code == 409
    mixed_hash = approval_body(second, content_hash=first["content_hash"])
    assert client.post(f"/incidents/{incident_id}/approve", json=mixed_hash, headers=h["approver"]).status_code == 409
    # exact revision 2 binding succeeds
    ok = client.post(f"/incidents/{incident_id}/approve", json=approval_body(second), headers=h["approver"])
    assert ok.status_code == 200, ok.text
    assert ok.json()["revision"] == second["revision"]


def test_repeated_approval_never_duplicates_execution_plan(ready_incident) -> None:
    client, h, incident_id, sessions = ready_incident
    strategy = recommended(client, h["viewer"], incident_id)
    body = approval_body(strategy, idempotency_key="approve-once-123")
    first = client.post(f"/incidents/{incident_id}/approve", json=body, headers=h["approver"])
    again = client.post(f"/incidents/{incident_id}/approve", json=body, headers=h["approver"])
    no_key = client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver"])
    assert first.status_code == again.status_code == no_key.status_code == 200
    assert again.json()["duplicate"] is True and no_key.json()["duplicate"] is True
    assert first.json()["execution_plan_id"] == again.json()["execution_plan_id"]

    # a second approver cannot approve the same revision again or a different strategy
    assert client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver2"]).status_code == 409
    other = next(row for row in pending_strategies(client, h["viewer"], incident_id) if row["strategy_id"] != strategy["strategy_id"])
    assert client.post(f"/incidents/{incident_id}/approve", json=approval_body(other), headers=h["approver2"]).status_code == 409
    # an idempotency key cannot be replayed for a different decision
    reused = approval_body(other, idempotency_key="approve-once-123")
    assert client.post(f"/incidents/{incident_id}/approve", json=reused, headers=h["approver"]).status_code == 409

    assert len(_plans(sessions, incident_id)) == 1
    with sessions() as session:
        assert len(session.scalars(select(HumanDecisionRow).where(HumanDecisionRow.decision == "APPROVE")).all()) == 1


def test_rejected_strategy_cannot_proceed(ready_incident) -> None:
    client, h, incident_id, sessions = ready_incident
    strategy = recommended(client, h["viewer"], incident_id)
    rejected = client.post(f"/incidents/{incident_id}/reject",
                           json=approval_body(strategy, reason="Supplier B audit outstanding"), headers=h["approver"])
    assert rejected.status_code == 200 and rejected.json()["approval_status"] == "REJECTED"
    for approver in ("approver", "approver2"):
        response = client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h[approver])
        assert response.status_code == 409
    assert _plans(sessions, incident_id) == []
    # a rejection without a reason is refused
    other = pending_strategies(client, h["viewer"], incident_id)[0]
    assert client.post(f"/incidents/{incident_id}/reject", json=approval_body(other), headers=h["approver"]).status_code == 422


def test_rejecting_an_approved_strategy_revokes_its_plan(ready_incident) -> None:
    client, h, incident_id, sessions = ready_incident
    strategy = recommended(client, h["viewer"], incident_id)
    assert client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver"]).status_code == 200
    revoke = client.post(f"/incidents/{incident_id}/reject",
                         json=approval_body(strategy, reason="new quality finding"), headers=h["approver2"])
    assert revoke.status_code == 200
    plan = _plans(sessions, incident_id)[0]
    assert plan.status == "REVOKED" and "new quality finding" in plan.revoked_reason
    assert client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver"]).status_code == 409


def test_modified_assumptions_after_approval_require_renewed_review(ready_incident) -> None:
    client, h, incident_id, sessions = ready_incident
    strategy = recommended(client, h["viewer"], incident_id)
    assert client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver"]).status_code == 200
    changed = client.put(f"/incidents/{incident_id}/assumptions", json={
        "assumptions": {"demand_multiplier": 1.2}, "reason": "customer pulled orders forward",
    }, headers=h["analyst"])
    assert changed.status_code == 200
    plan = _plans(sessions, incident_id)[0]
    assert plan.status == "REVOKED"
    old = client.get(f"/incidents/{incident_id}/strategies/{strategy['strategy_id']}", headers=h["viewer"]).json()
    assert old["approval_status"] == "INVALIDATED"
    assert client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver"]).status_code == 409
    renewed = recommended(client, h["viewer"], incident_id)
    assert renewed["approval_status"] == "PENDING_APPROVAL"
    assert client.post(f"/incidents/{incident_id}/approve", json=approval_body(renewed), headers=h["approver"]).status_code == 200


def test_source_data_change_invalidates_at_approval_time(ready_incident) -> None:
    client, h, incident_id, sessions = ready_incident
    strategy = recommended(client, h["viewer"], incident_id)
    with sessions() as session:
        session.get(SupplierRow, "SUP-B").available_capacity = 100  # supplier record changed underneath
        session.commit()
    response = client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver"])
    assert response.status_code == 409 and "renewed review" in response.json()["detail"]
    with sessions() as session:
        assert session.get(RecoveryStrategyRow, strategy["strategy_id"]).approval_status == "INVALIDATED"
    assert _plans(sessions, incident_id) == []


def test_tampered_strategy_content_is_refused(ready_incident) -> None:
    client, h, incident_id, sessions = ready_incident
    strategy = recommended(client, h["viewer"], incident_id)
    with sessions() as session:
        row = session.get(RecoveryStrategyRow, strategy["strategy_id"])
        data = dict(row.strategy_data)
        data["supplier_allocations"] = [{**a, "quantity": a["quantity"] + 1} for a in data["supplier_allocations"]]
        row.strategy_data = data
        session.commit()
    response = client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver"])
    assert response.status_code == 409 and "hash" in response.json()["detail"]


def test_infeasible_strategy_cannot_be_approved_and_author_cannot_approve(ready_incident) -> None:
    client, h, incident_id, _ = ready_incident
    proposal = client.post(f"/incidents/{incident_id}/strategies", json={
        "strategy_type": "FULL_SWITCH", "allocations": [{"supplier_id": "SUP-B", "quantity": 1000}],
        "rationale": "Move everything to SUP-B",
    }, headers=h["analyst"])
    assert proposal.status_code == 201, proposal.text
    rows = client.get(f"/incidents/{incident_id}/strategies", headers=h["viewer"]).json()
    infeasible = next(row for row in rows if row["strategy_type"] == "FULL_SWITCH"
                      and row["strategy_data"]["supplier_allocations"][0]["supplier_id"] == "SUP-B")
    assert infeasible["approval_status"] == "NOT_APPROVABLE"
    assert infeasible["provenance"]["output_kind"] == "HUMAN_AUTHORED"
    assert any(v["name"] == "supplier_capacity" for v in infeasible["feasibility"]["violations"])
    response = client.post(f"/incidents/{incident_id}/approve", json=approval_body(infeasible), headers=h["approver"])
    assert response.status_code == 409 and "feasibility" in response.json()["detail"]
