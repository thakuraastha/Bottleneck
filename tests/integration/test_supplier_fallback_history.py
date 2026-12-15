from datetime import datetime, timezone
from pathlib import Path

from app.config import Settings
from app.database import build_engine, session_factory
from app.database.tables import IncidentRow
from app.models.investigations import (
    ProposedAllocation,
    ProposedStrategy,
    RecoveryPlanningOutput,
)
from app.services.workflow_runs import IncidentWorkflowService
from scripts.seed_database import seed


ROOT = Path(__file__).resolve().parents[2]


def test_recovery_options_respect_prior_supplier_failures(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'supplier-history.db'}"
    seed(database_url=url, data_dir=ROOT / "data")
    engine = build_engine(url)
    sessions = session_factory(engine)
    now = datetime.now(timezone.utc)
    with sessions.begin() as session:
        session.add_all(
            [
                IncidentRow(
                    incident_id="INC-A",
                    title="Supplier A failed",
                    description="Capacity failure",
                    event_type="SUPPLIER_CAPACITY_FAILURE",
                    status="WAITING_FOR_APPROVAL",
                    supplier_id="SUP-A",
                    component_id="MOTOR-X7",
                    order_id="PO-X7-1001",
                    detected_at=now,
                    created_at=now,
                    updated_at=now,
                ),
                IncidentRow(
                    incident_id="INC-B",
                    title="Supplier B failed",
                    description="Capacity failure",
                    event_type="SUPPLIER_CAPACITY_FAILURE",
                    status="NEW",
                    supplier_id="SUP-B",
                    component_id="MOTOR-X7",
                    order_id="PO-X7-1001",
                    detected_at=now,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

    service = IncidentWorkflowService(sessions, settings=Settings(database_url=url))
    plan = service._deterministic_recovery_plan("INC-B", "MOTOR-X7", 1000)
    allocated_supplier_sets = [
        {allocation["supplier_id"] for allocation in proposal["allocations"]}
        for proposal in plan["proposals"]
    ]

    assert allocated_supplier_sets
    assert all("SUP-A" not in suppliers for suppliers in allocated_supplier_sets)
    assert all("SUP-B" not in suppliers for suppliers in allocated_supplier_sets)
    assert any("SUP-C" in suppliers for suppliers in allocated_supplier_sets)


def test_supplier_a_failure_offers_full_and_split_choices(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'supplier-choices.db'}"
    seed(database_url=url, data_dir=ROOT / "data")
    engine = build_engine(url)
    sessions = session_factory(engine)
    now = datetime.now(timezone.utc)
    with sessions.begin() as session:
        session.add(
            IncidentRow(
                incident_id="INC-A",
                title="Supplier A failed",
                description="Capacity failure",
                event_type="SUPPLIER_CAPACITY_FAILURE",
                status="NEW",
                supplier_id="SUP-A",
                component_id="MOTOR-X7",
                order_id="PO-X7-1001",
                detected_at=now,
                created_at=now,
                updated_at=now,
            )
        )

    service = IncidentWorkflowService(sessions, settings=Settings(database_url=url))
    plan = service._deterministic_recovery_plan("INC-A", "MOTOR-X7", 1000)
    choices = {
        proposal["strategy_type"]: {
            allocation["supplier_id"] for allocation in proposal["allocations"]
        }
        for proposal in plan["proposals"]
    }

    assert choices["FULL_SWITCH"] == {"SUP-C"}
    assert choices["SPLIT_ORDER"] == {"SUP-B", "SUP-C"}


def test_merge_keeps_model_plan_that_reuses_failed_supplier_for_visible_rejection() -> None:
    """Model proposals are never silently dropped; deterministic validation rejects them visibly."""
    model_plan = RecoveryPlanningOutput(
        incident_id="INC-B",
        proposals=[
            ProposedStrategy(
                strategy_type="PARTIAL_SWITCH",
                allocations=[
                    ProposedAllocation(supplier_id="SUP-A", quantity=900),
                    ProposedAllocation(supplier_id="SUP-D", quantity=100),
                ],
                rationale="Model-generated proposal that incorrectly reuses a failed supplier.",
            )
        ],
    )
    deterministic_plan = RecoveryPlanningOutput(
        incident_id="INC-B",
        proposals=[
            ProposedStrategy(
                strategy_type="FULL_SWITCH",
                allocations=[ProposedAllocation(supplier_id="SUP-C", quantity=1000)],
                rationale="Qualified replacement supplier.",
            )
        ],
    )

    proposals, origins = IncidentWorkflowService._merge_with_origins(model_plan, "model", deterministic_plan)

    assert [p.strategy_type for p in proposals] == ["PARTIAL_SWITCH", "FULL_SWITCH"]
    assert origins == ["model", "deterministic_planner"]


def test_failed_supplier_proposal_is_rejected_by_feasibility(tmp_path: Path) -> None:
    from app.services import StrategyPipeline

    url = f"sqlite:///{tmp_path / 'failed-supplier.db'}"
    seed(database_url=url, data_dir=ROOT / "data")
    engine = build_engine(url)
    sessions = session_factory(engine)
    now = datetime.now(timezone.utc)
    with sessions.begin() as session:
        for incident_id, supplier in (("INC-A", "SUP-A"), ("INC-B", "SUP-B")):
            session.add(IncidentRow(
                incident_id=incident_id, title=f"{supplier} failed", description="Capacity failure",
                event_type="SUPPLIER_CAPACITY_FAILURE", status="NEW", supplier_id=supplier,
                component_id="MOTOR-X7", order_id="PO-X7-1001", detected_at=now, created_at=now, updated_at=now,
            ))
    with sessions() as session:
        result = StrategyPipeline(session, Settings(database_url=url)).evaluate(
            incident=session.get(IncidentRow, "INC-B"),
            proposals=[ProposedStrategy(
                strategy_type="SPLIT_ORDER",
                allocations=[ProposedAllocation(supplier_id="SUP-A", quantity=750),
                             ProposedAllocation(supplier_id="SUP-D", quantity=250)],
                rationale="reuses failed SUP-A",
            )],
            evidence_ids=[],
            origins=["model"],
        )
    item = result.evaluated[0]
    assert item.feasibility.status.value == "INFEASIBLE"
    assert any(v.name == "supplier_not_failed" and v.entity == "SUP-A" for v in item.feasibility.violations)
    assert result.no_feasible_strategy is True
    engine.dispose()
