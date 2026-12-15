from __future__ import annotations

from datetime import timedelta
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.tables import IncidentRow
from app.engines import FeasibilityEngine, FeasibilityReport, StrategyScoringEngine
from app.models.domain import (
    ConstraintResult,
    ConstraintViolation,
    RecoveryStrategy,
    StrategyEvaluation,
    StrategyType,
    SupplierAllocation,
    ValidationStatus,
)
from app.models.investigations import ProposedStrategy
from app.services.scenario_inputs import ScenarioAssumptions, ScenarioInputLoader, ScenarioInputs, canonical_hash
from app.simulation import SimulationResult, SupplySimulator


class EvaluatedStrategy(BaseModel):
    strategy: RecoveryStrategy
    simulation: SimulationResult
    constraints: ConstraintResult
    evaluation: StrategyEvaluation
    feasibility: FeasibilityReport
    origin: str = "unspecified"
    rationale: str | None = None
    strategy_key: str


class StrategyPipelineResult(BaseModel):
    evaluated: list[EvaluatedStrategy] = Field(default_factory=list)
    rejected_proposals: list[dict[str, Any]] = Field(default_factory=list)
    recommended_strategy_id: str | None = None
    input_version: str | None = None
    constraint_version: str | None = None
    no_feasible_strategy: bool = False
    no_feasible_reason: str | None = None


def strategy_key_for(incident_id: str, strategy_type: str, allocations: list[tuple[str, bool]]) -> str:
    """Stable identifier for 'the same strategy' across revisions.

    Defined by incident, strategy type, and the set of suppliers used (with the
    expedite flag); quantities and dates may change between revisions.
    """
    signature = {"incident": incident_id, "type": strategy_type, "suppliers": sorted(allocations)}
    return "stg-" + canonical_hash(signature)[:16]


class StrategyPipeline:
    """Converts proposals (model or deterministic) into simulated, validated, scored strategies.

    Feasibility is decided only by ``FeasibilityEngine``; a proposal's origin
    never affects whether it passes.
    """

    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.simulator = SupplySimulator()
        self.feasibility = FeasibilityEngine(self.simulator)
        self.scoring = StrategyScoringEngine()

    def load_inputs(self, incident_id: str, assumptions: ScenarioAssumptions | None = None) -> ScenarioInputs:
        return ScenarioInputLoader(self.session, self.settings).load(incident_id, assumptions=assumptions)

    def evaluate(
        self,
        *,
        incident: IncidentRow,
        proposals: list[ProposedStrategy],
        maximum_additional_budget: float | None = None,
        evidence_ids: list[str],
        inputs: ScenarioInputs | None = None,
        origins: list[str] | None = None,
    ) -> StrategyPipelineResult:
        if inputs is None:
            inputs = self.load_inputs(incident.incident_id)
            if maximum_additional_budget is not None and inputs.assumptions.budget is None:
                inputs = inputs.model_copy(update={"budget": float(maximum_additional_budget)})
        if not inputs.component_id or not inputs.order_id or not inputs.primary_supplier_id:
            raise ValueError("strategy evaluation requires component_id, order_id, and supplier_id")

        modeled: list[tuple[RecoveryStrategy, SimulationResult, FeasibilityReport, float, str, str | None, str]] = []
        rejected: list[dict[str, Any]] = []
        delayed_shipments = self.feasibility._delayed_shipments(inputs)
        for index, proposal in enumerate(proposals):
            origin = (origins[index] if origins and index < len(origins) else "unspecified")
            try:
                strategy_type = StrategyType(proposal.strategy_type)
                allocations: list[SupplierAllocation] = []
                uses_existing = False
                for proposed in proposal.allocations:
                    supplier = inputs.suppliers.get(proposed.supplier_id)
                    if supplier is None:
                        raise ValueError(f"unknown or component-incompatible supplier: {proposed.supplier_id}")
                    arrival, existing = self._arrival_date(inputs, delayed_shipments, proposed.supplier_id, proposed.expedite, supplier)
                    uses_existing = uses_existing or existing
                    allocations.append(SupplierAllocation(
                        supplier_id=supplier.supplier_id,
                        quantity=proposed.quantity,
                        expected_arrival_date=arrival,
                        unit_price=supplier.unit_price,
                        expedite=proposed.expedite,
                    ))
                cost = self._additional_expenditure(strategy_type, allocations, inputs)
                existing_receipts = delayed_shipments if uses_existing else []
                new_allocations = [
                    allocation for allocation in allocations
                    if not (uses_existing and allocation.supplier_id == inputs.primary_supplier_id and not allocation.expedite)
                ]
                if uses_existing:
                    retained = sum(a.quantity for a in allocations if a.supplier_id == inputs.primary_supplier_id and not a.expedite)
                    existing_receipts = self._scale_shipments(delayed_shipments, retained)
                simulation = self.simulator.simulate(
                    start_date=inputs.start_date,
                    horizon_days=inputs.horizon_days,
                    inventory=inputs.inventory,
                    demand=inputs.demand,
                    shipments=existing_receipts,
                    strategy_allocations=new_allocations,
                    production_requirements=inputs.production,
                ) if inputs.inventory else None
                if simulation is None:
                    raise ValueError("inventory data missing; cannot simulate")
                total_demand = sum(row.demand_quantity for row in inputs.demand)
                total_quantity = sum(allocation.quantity for allocation in allocations)
                quality = (
                    sum(inputs.suppliers[a.supplier_id].quality_score * a.quantity for a in allocations) / total_quantity
                    if total_quantity else 0
                )
                residual_risk = min(100.0, simulation.total_shortage_quantity / max(1, total_demand) * 100)
                report = self.feasibility.evaluate(
                    inputs,
                    strategy_type=strategy_type.value,
                    allocations=allocations,
                    additional_cost=cost,
                    uses_existing_shipment=uses_existing,
                    simulation=simulation,
                )
                key = strategy_key_for(
                    inputs.incident_id, strategy_type.value,
                    [(a.supplier_id, a.expedite) for a in allocations],
                )
                strategy = RecoveryStrategy(
                    incident_id=inputs.incident_id,
                    strategy_type=strategy_type,
                    supplier_allocations=allocations,
                    expected_arrival_dates=sorted({a.expected_arrival_date for a in allocations}),
                    expedite_assumptions=["Supplier source record explicitly supports expedite"] if any(a.expedite for a in allocations) else [],
                    estimated_additional_cost=round(cost, 2),
                    estimated_downtime=simulation.estimated_downtime_days,
                    estimated_quality=round(quality, 2),
                    residual_risk=round(residual_risk, 2),
                    supporting_evidence=sorted(set(evidence_ids + proposal.supporting_evidence_ids)),
                    assumptions=proposal.assumptions,
                )
                delivery_days = (
                    sum((a.expected_arrival_date - inputs.start_date).days * a.quantity for a in allocations)
                    / max(1, total_quantity)
                    if allocations else inputs.horizon_days
                )
                modeled.append((strategy, simulation, report, float(delivery_days), origin, proposal.rationale, key))
            except (ValueError, KeyError) as exc:
                rejected.append({"proposal": proposal.model_dump(mode="json"), "origin": origin, "reason": str(exc)})

        maximum_cost = max(
            [s.estimated_additional_cost + sim.financial_exposure for s, sim, *_ in modeled] + [1.0]
        )
        evaluated: list[EvaluatedStrategy] = []
        seen_keys: set[str] = set()
        for strategy, simulation, report, delivery_days, origin, rationale, key in modeled:
            if key in seen_keys:
                rejected.append({
                    "proposal": {"strategy_type": strategy.strategy_type.value},
                    "origin": origin,
                    "reason": f"duplicate of an earlier proposal with strategy key {key}",
                })
                continue
            seen_keys.add(key)
            evaluation = self.scoring.evaluate(
                strategy,
                valid=report.approvable,
                maximum_modeled_cost=maximum_cost,
                planning_horizon_days=inputs.horizon_days,
                expected_delivery_days=min(delivery_days, inputs.horizon_days),
                expected_downtime_cost=simulation.financial_exposure,
            )
            evaluated.append(EvaluatedStrategy(
                strategy=strategy,
                simulation=simulation,
                constraints=self._constraint_result(strategy.strategy_id, report),
                evaluation=evaluation,
                feasibility=report,
                origin=origin,
                rationale=rationale,
                strategy_key=key,
            ))
        best = self._select_best(evaluated)
        no_feasible = best is None
        reason = None
        if no_feasible:
            if not evaluated:
                reason = self._diagnose_no_candidates(inputs)
            else:
                blocking = sorted({v.name for item in evaluated for v in item.feasibility.violations})
                insufficient = any(item.feasibility.status.value == "INSUFFICIENT_DATA" for item in evaluated)
                reason = (
                    "Every candidate failed hard constraints: " + ", ".join(blocking)
                    if blocking else
                    "Mandatory data is missing, so no candidate can be validated." if insufficient else
                    "No candidate passed validation."
                )
        return StrategyPipelineResult(
            evaluated=evaluated,
            rejected_proposals=rejected,
            recommended_strategy_id=best.strategy.strategy_id if best else None,
            input_version=inputs.input_version(),
            constraint_version=inputs.constraint_version(),
            no_feasible_strategy=no_feasible,
            no_feasible_reason=reason,
        )

    @staticmethod
    def _diagnose_no_candidates(inputs: ScenarioInputs) -> str:
        mandatory = [item for item in inputs.missing_data if item in {"inventory", "demand", "component_id", "order_id", "purchase_order"}]
        if mandatory:
            return "Mandatory data is missing (" + ", ".join(mandatory) + "); no strategy can be validated."
        qualified = [
            supplier for supplier in inputs.suppliers.values()
            if supplier.supplier_id != inputs.primary_supplier_id
            and supplier.supplier_id not in inputs.disallowed_supplier_ids
            and supplier.status == "ACTIVE"
            and supplier.quality_score >= inputs.minimum_quality
            and inputs.start_date + timedelta(days=supplier.lead_time_days + inputs.transport_delay_days) <= inputs.end_date
        ]
        capacity = sum(supplier.available_capacity for supplier in qualified)
        primary_note = (
            f"; primary supplier {inputs.primary_supplier_id} is excluded (open failure)"
            if inputs.primary_supplier_id in inputs.disallowed_supplier_ids else ""
        )
        return (
            f"No candidate strategy: qualified alternative capacity deliverable within the horizon is {capacity} units "
            f"({', '.join(s.supplier_id for s in qualified) or 'none'}) against {inputs.required_quantity} required{primary_note}."
        )

    @staticmethod
    def _select_best(evaluated: list[EvaluatedStrategy]) -> EvaluatedStrategy | None:
        valid = [item for item in evaluated if item.evaluation.valid]
        if not valid:
            return None
        return max(
            valid,
            key=lambda item: (
                item.evaluation.weighted_score,
                -item.strategy.estimated_additional_cost,
                item.strategy_key,
            ),
        )

    @staticmethod
    def _constraint_result(strategy_id: str, report: FeasibilityReport) -> ConstraintResult:
        return ConstraintResult(
            strategy_id=strategy_id,
            status=ValidationStatus.PASS if report.approvable else ValidationStatus.FAIL,
            constraint_violations=[
                ConstraintViolation(
                    constraint_name=check.name,
                    expected_value=check.expected,
                    actual_value=check.actual,
                    affected_entity=check.entity,
                    explanation=check.explanation,
                )
                for check in report.violations
            ],
            validation_details={"feasibility_status": report.status.value, "summary": report.summary},
        )

    @staticmethod
    def _arrival_date(inputs: ScenarioInputs, shipments, supplier_id: str, expedite: bool, supplier):
        """Return (arrival date, uses the existing in-transit shipment)."""
        if supplier_id == inputs.primary_supplier_id and not expedite:
            if not shipments:
                raise ValueError("keeping the primary supplier requires a confirmed inbound shipment")
            return max(row.revised_eta for row in shipments), True
        lead_time = (
            supplier.expedite_lead_time_days
            if expedite and supplier.expedite_lead_time_days is not None
            else supplier.lead_time_days
        )
        return inputs.start_date + timedelta(days=lead_time + inputs.transport_delay_days), False

    @staticmethod
    def _scale_shipments(shipments, retained: int):
        """Keep only ``retained`` units of the in-transit shipments (earliest first)."""
        remaining = retained
        scaled = []
        for row in sorted(shipments, key=lambda item: item.revised_eta):
            open_quantity = max(0, row.shipped_quantity - row.received_quantity)
            keep = min(open_quantity, remaining)
            remaining -= keep
            scaled.append(row.model_copy(update={"shipped_quantity": row.received_quantity + keep}))
        return scaled

    @staticmethod
    def _additional_expenditure(strategy_type: StrategyType, allocations: list[SupplierAllocation], inputs: ScenarioInputs) -> float:
        """Modeled incremental spend versus the original purchase order.

        Assumes units moved off the primary order are cancelled without penalty
        (cancellation terms are not in the source data; see LIMITATIONS.md).
        """
        if strategy_type == StrategyType.WAIT:
            return 0.0
        primary = inputs.suppliers.get(inputs.primary_supplier_id or "")
        primary_price = primary.unit_price if primary else 0.0
        total = 0.0
        for allocation in allocations:
            supplier = inputs.suppliers[allocation.supplier_id]
            if allocation.expedite:
                total += (supplier.expedite_unit_surcharge or 0.0) * allocation.quantity
            if allocation.supplier_id != inputs.primary_supplier_id:
                total += max(0.0, allocation.unit_price - primary_price) * allocation.quantity
        return total
