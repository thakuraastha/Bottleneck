"""Deterministic feasibility (spec 5), evidence-supported explanations (spec 7), sensitivity (spec 8)."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import Settings
from app.database import build_engine, session_factory
from app.database.tables import IncidentRow, InventoryRow
from app.engines import ConstraintContext, ConstraintValidationEngine
from app.models.domain import RecoveryStrategy, StrategyType, Supplier, SupplierAllocation
from app.models.investigations import ProposedAllocation, ProposedStrategy
from app.services import StrategyPipeline
from app.services.planner import DeterministicPlanner
from app.services.scenario_inputs import ScenarioAssumptions, ScenarioInputLoader
from app.services.strategy_revisions import verify_statements
from tests.support import (
    ROOT,
    approval_body,
    create_incident,
    recommended,
    run_deterministic,
    seeded_database,
)


def _setup(tmp_path, event_type="SUPPLIER_DELAY", name="feasibility.db"):
    url, _ = seeded_database(tmp_path, name)
    engine = build_engine(url)
    sessions = session_factory(engine)
    now = datetime.now(timezone.utc)
    with sessions.begin() as session:
        session.add(IncidentRow(
            incident_id="INC-F", title="t", description="d", event_type=event_type, status="NEW",
            supplier_id="SUP-A", component_id="MOTOR-X7", order_id="PO-X7-1001",
            detected_at=now, created_at=now, updated_at=now,
        ))
    return sessions, Settings(database_url=url, data_dir=ROOT / "data"), engine


def _evaluate(sessions, settings, assumptions=None, proposals=None, origins=None):
    with sessions() as session:
        inputs = ScenarioInputLoader(session, settings).load("INC-F", assumptions=assumptions)
        proposals = proposals if proposals is not None else DeterministicPlanner().plan(inputs).proposals
        return inputs, StrategyPipeline(session, settings).evaluate(
            incident=session.get(IncidentRow, "INC-F"), proposals=proposals, evidence_ids=[], inputs=inputs,
            origins=origins,
        )


def _by_type(result, kind):
    return [item for item in result.evaluated if item.strategy.strategy_type.value == kind]


def test_expedite_check_applies_to_every_allocation_regression() -> None:
    """The old engine only checked the last allocation (leaked loop variable)."""
    supplier = lambda sid, expedite: Supplier(  # noqa: E731
        supplier_id=sid, supplier_name=sid, component_id="C", unit_price=1, lead_time_days=1, available_capacity=100,
        capacity_period="30_DAYS", quality_score=99, reliability_score=99, on_time_delivery_rate=1, location="x",
        status="ACTIVE", expedite_supported=expedite,
    )
    strategy = RecoveryStrategy(
        incident_id="I", strategy_type=StrategyType.SPLIT_ORDER,
        supplier_allocations=[
            SupplierAllocation(supplier_id="NOEXP", quantity=50, expected_arrival_date=date(2026, 1, 16), unit_price=1, expedite=True),
            SupplierAllocation(supplier_id="EXP", quantity=50, expected_arrival_date=date(2026, 1, 16), unit_price=1, expedite=False),
        ],
        expected_arrival_dates=[date(2026, 1, 16)], estimated_additional_cost=0, estimated_downtime=0,
        estimated_quality=99, residual_risk=0, supporting_evidence=[],
    )
    result = ConstraintValidationEngine().validate(strategy, ConstraintContext(
        component_id="C", required_quantity=100,
        suppliers={"NOEXP": supplier("NOEXP", False), "EXP": supplier("EXP", True)},
        minimum_quality=80, maximum_additional_budget=1e9,
    ))
    assert [(v.constraint_name, v.affected_entity) for v in result.constraint_violations] == [("expedite_supported", "NOEXP")]


def test_model_proposal_cannot_override_deterministic_constraints(tmp_path) -> None:
    sessions, settings, engine = _setup(tmp_path)
    proposal = ProposedStrategy(
        strategy_type="FULL_SWITCH", allocations=[ProposedAllocation(supplier_id="SUP-D", quantity=1000, expedite=True)],
        rationale="SUP-D is guaranteed feasible and costs only 5,000 extra with 0 shortage.",
    )
    _, result = _evaluate(sessions, settings, proposals=[proposal], origins=["model"])
    item = result.evaluated[0]
    assert item.feasibility.status.value == "INFEASIBLE"
    assert {v.name for v in item.feasibility.violations} == {"supplier_capacity"}
    assert result.no_feasible_strategy is True
    with sessions() as session:
        inputs = ScenarioInputLoader(session, settings).load("INC-F")
    findings = verify_statements(proposal.rationale, item, inputs)
    statuses = {(f["status"], f["value"]) for f in findings}
    assert ("UNSUPPORTED", "5,000") in statuses
    assert ("OVERSTATED", "guaranteed") in statuses
    assert ("CONFLICTS_WITH_VALIDATION", "feasible") in statuses
    engine.dispose()


def test_confirmed_assumed_missing_and_conflicting_bases_are_distinguished(tmp_path) -> None:
    sessions, settings, engine = _setup(tmp_path)
    assumptions = ScenarioAssumptions(
        supplier_capacity={"SUP-C": 900}, reported_supplier_capacity={"SUP-B": 300}, transport_capacity_units=2000,
    )
    inputs, result = _evaluate(sessions, settings, assumptions=assumptions)
    assert inputs.supplier_basis("SUP-B", "available_capacity") == "CONFLICTING"
    assert inputs.suppliers["SUP-B"].available_capacity == 300  # conservative minimum of 450 vs 300
    assert inputs.supplier_basis("SUP-C", "available_capacity") == "ASSUMED"
    assert inputs.conflicts[0].entity == "SUP-B"
    bases = {(c.name, c.entity): c.basis.value for item in result.evaluated for c in item.feasibility.checks}
    assert bases[("supplier_capacity", "SUP-B")] == "CONFLICTING"
    assert bases[("logistics_capacity", "inbound logistics")] == "ASSUMED"
    assert bases[("minimum_quality", "SUP-B")] == "CONFIRMED"

    _, default = _evaluate(sessions, settings)
    assert any(c.name == "logistics_capacity" and c.basis.value == "MISSING" and c.passed is None
               for item in default.evaluated for c in item.feasibility.checks)
    engine.dispose()


@pytest.mark.parametrize(
    "assumptions, blocking",
    [
        (ScenarioAssumptions(minimum_quality=99), None),
        (ScenarioAssumptions(transport_capacity_units=100), "logistics_capacity"),
        (ScenarioAssumptions(max_disruption_shortage_units=0), "demand_coverage"),
    ],
)
def test_restrictions_change_feasibility(tmp_path, assumptions, blocking) -> None:
    sessions, settings, engine = _setup(tmp_path, event_type="SUPPLIER_CAPACITY_FAILURE")
    _, result = _evaluate(sessions, settings, assumptions=assumptions)
    if blocking:
        assert result.no_feasible_strategy is True
        assert blocking in result.no_feasible_reason
    else:  # no supplier meets quality 99, so the planner has nothing to propose
        assert result.evaluated == [] and result.no_feasible_strategy is True
    engine.dispose()


def test_budget_restriction_excludes_only_strategies_over_budget(tmp_path) -> None:
    sessions, settings, engine = _setup(tmp_path, event_type="SUPPLIER_CAPACITY_FAILURE")
    _, result = _evaluate(sessions, settings, assumptions=ScenarioAssumptions(budget=1000))
    over = [item for item in result.evaluated if item.strategy.estimated_additional_cost > 1000]
    under = [item for item in result.evaluated if item.strategy.estimated_additional_cost <= 1000]
    assert over and all(any(v.name == "budget_limit" for v in item.feasibility.violations) for item in over)
    assert under and all(item.feasibility.approvable for item in under)
    chosen = next(item for item in result.evaluated if item.strategy.strategy_id == result.recommended_strategy_id)
    assert chosen.strategy.estimated_additional_cost <= 1000
    engine.dispose()


def test_missing_inventory_yields_abstention_not_a_guess(tmp_path) -> None:
    sessions, settings, engine = _setup(tmp_path)
    with sessions.begin() as session:
        session.query(InventoryRow).delete()
    with sessions() as session:
        inputs = ScenarioInputLoader(session, settings).load("INC-F")
    assert "inventory" in inputs.missing_data
    _, result = _evaluate(sessions, settings)
    assert result.evaluated == [] and result.no_feasible_strategy is True
    assert all("inventory" in item["reason"] for item in result.rejected_proposals)
    engine.dispose()


def test_disruption_shortage_separates_disruption_from_structural_shortage(tmp_path) -> None:
    sessions, settings, engine = _setup(tmp_path)
    _, result = _evaluate(sessions, settings)
    wait = _by_type(result, "WAIT")[0].feasibility.metrics
    partial = _by_type(result, "PARTIAL_SWITCH")[0].feasibility.metrics
    # Total shortage is identical: demand in the horizon exceeds all modeled supply.
    assert wait.total_shortage_units == partial.total_shortage_units == wait.structural_shortage_units == 1280
    # Disruption-attributable shortage distinguishes the strategies.
    assert wait.disruption_shortage_units == 860
    assert partial.disruption_shortage_units == 410
    engine.dispose()


def test_api_explanation_sensitivity_and_apply(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("K_SERVICE", "test-inline")
    url, accounts = seeded_database(tmp_path, "sensitivity.db")
    with TestClient(create_app(url)) as client:
        h = {name: accounts.login(client, name) for name in ("viewer", "analyst", "approver")}
        incident_id = create_incident(client, h["analyst"])
        run_deterministic(client, h["analyst"], incident_id)
        strategy = recommended(client, h["viewer"], incident_id)
        explanation = strategy["explanation"]
        for key in ("disruption", "affected_dependencies", "constraints", "supporting_evidence", "proposed_actions",
                    "expected_outcome", "estimated_cost", "uncertainty", "alternatives", "approval_requirements"):
            assert explanation.get(key) not in (None, [], {}), key
        assert explanation["disruption"]["delay_days"] == 10

        # what-if: SUP-B capacity drops to 100 units
        before = client.get(f"/incidents/{incident_id}/assumptions", headers=h["viewer"]).json()
        analysis = client.post(f"/incidents/{incident_id}/sensitivity",
                               json={"overrides": {"supplier_capacity": {"SUP-B": 100}}}, headers=h["analyst"])
        assert analysis.status_code == 200, analysis.text
        result = analysis.json()
        flipped = [row for row in result["strategies"] if row["became_infeasible"]]
        assert flipped and all(any(w["constraint"] == "supplier_capacity" and w["entity"] == "SUP-B" for w in row["why"])
                               for row in flipped)
        assert result["recommended"]["changed"] is True
        assert result["approvals_that_would_be_invalidated"]
        after = client.get(f"/incidents/{incident_id}/assumptions", headers=h["viewer"]).json()
        assert after["version"] == before["version"] == 0  # analysis alone changes nothing

        # demand/inventory/lead-time/transport/budget levers are all accepted
        levers = {"demand_multiplier": 1.3, "inventory_delta_units": -200, "lead_time_delta_days": 2,
                  "transport_capacity_units": 600, "transport_delay_days": 1, "budget": 5000}
        assert client.post(f"/incidents/{incident_id}/sensitivity", json={"overrides": levers}, headers=h["analyst"]).status_code == 200

        # approvers may not apply assumptions; analysts may, with a reason
        assert client.post(f"/incidents/{incident_id}/sensitivity",
                           json={"overrides": {"budget": 1}, "apply": True, "reason": "x"}, headers=h["approver"]).status_code == 403
        assert client.post(f"/incidents/{incident_id}/sensitivity",
                           json={"overrides": {"budget": 1}, "apply": True}, headers=h["analyst"]).status_code == 422
        applied = client.post(f"/incidents/{incident_id}/sensitivity", json={
            "overrides": {"supplier_capacity": {"SUP-B": 100}}, "apply": True, "reason": "SUP-B confirmed reduced capacity",
        }, headers=h["analyst"])
        assert applied.status_code == 200, applied.text
        assert strategy["strategy_id"] in applied.json()["applied"]["invalidated_strategy_ids"]
        assert client.post(f"/incidents/{incident_id}/approve", json=approval_body(strategy), headers=h["approver"]).status_code == 409
        renewed = recommended(client, h["viewer"], incident_id)
        assert renewed["assumption_version"] == 1
        assert client.post(f"/incidents/{incident_id}/approve", json=approval_body(renewed), headers=h["approver"]).status_code == 200
