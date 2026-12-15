"""Deterministic recovery planner.

This is both the fallback used when a model is unavailable and the baseline
the multi-agent workflow is benchmarked against. It enumerates candidate
allocations from source data only; feasibility is decided separately by
``FeasibilityEngine``.
"""

from __future__ import annotations

from app.models.investigations import ProposedAllocation, ProposedStrategy, RecoveryPlanningOutput
from app.services.scenario_inputs import ScenarioInputs


class DeterministicPlanner:
    ORIGIN = "deterministic_planner"

    def plan(self, inputs: ScenarioInputs) -> RecoveryPlanningOutput:
        required = inputs.required_quantity
        if inputs.component_id is None:
            return RecoveryPlanningOutput(
                incident_id=inputs.incident_id,
                escalation_required=True,
                escalation_reason="Component identifier is missing.",
            )
        if required == 0:
            return RecoveryPlanningOutput(
                incident_id=inputs.incident_id,
                proposals=[ProposedStrategy(
                    strategy_type="WAIT", allocations=[],
                    rationale="No outstanding order quantity remains.",
                )],
            )

        primary = inputs.suppliers.get(inputs.primary_supplier_id or "")
        primary_allowed = primary is not None and primary.supplier_id not in inputs.disallowed_supplier_ids
        in_transit = sum(max(0, row.shipped_quantity - row.received_quantity) for row in inputs.shipments)
        eligible = sorted(
            [
                supplier
                for supplier in inputs.suppliers.values()
                if supplier.supplier_id != inputs.primary_supplier_id
                and supplier.supplier_id not in inputs.disallowed_supplier_ids
                and supplier.status == "ACTIVE"
                and supplier.quality_score >= inputs.minimum_quality
                and supplier.available_capacity > 0
            ],
            key=lambda supplier: (supplier.lead_time_days, supplier.unit_price, supplier.supplier_id),
        )
        proposals: list[ProposedStrategy] = []

        if primary_allowed and in_transit >= required:
            proposals.append(ProposedStrategy(
                strategy_type="WAIT",
                allocations=[ProposedAllocation(supplier_id=primary.supplier_id, quantity=required)],
                rationale="Keep the delayed in-transit shipment; no new procurement.",
                assumptions=["The revised ETA on the shipment record holds."],
            ))
            if primary.expedite_supported:
                proposals.append(ProposedStrategy(
                    strategy_type="EXPEDITE",
                    allocations=[ProposedAllocation(supplier_id=primary.supplier_id, quantity=required, expedite=True)],
                    rationale="Primary supplier record declares an expedite capability.",
                ))

        for supplier in eligible:
            if supplier.available_capacity >= required:
                proposals.append(ProposedStrategy(
                    strategy_type="FULL_SWITCH",
                    allocations=[ProposedAllocation(supplier_id=supplier.supplier_id, quantity=required)],
                    rationale=f"{supplier.supplier_id} can cover the complete requirement.",
                ))

        standard = [supplier for supplier in eligible if not supplier.expedite_supported]
        pool = standard if sum(s.available_capacity for s in standard) >= required else eligible
        split = self._greedy(pool, required)
        if split is not None and len(split) > 1:
            proposals.append(ProposedStrategy(
                strategy_type="SPLIT_ORDER", allocations=split,
                rationale="Split across qualified suppliers, fastest lead time first.",
                assumptions=["No supplier with an open failure incident is reused."],
            ))

        if primary_allowed and in_transit and eligible:
            fastest = eligible[0]
            moved = min(fastest.available_capacity, required)
            if 0 < moved < required and in_transit >= required - moved:
                proposals.append(ProposedStrategy(
                    strategy_type="PARTIAL_SWITCH",
                    allocations=[
                        ProposedAllocation(supplier_id=primary.supplier_id, quantity=required - moved),
                        ProposedAllocation(supplier_id=fastest.supplier_id, quantity=moved),
                    ],
                    rationale=f"Move {moved} units to the fastest qualified supplier; keep the rest in transit.",
                ))

        return RecoveryPlanningOutput(
            incident_id=inputs.incident_id,
            proposals=proposals,
            escalation_required=not proposals,
            escalation_reason="Qualified capacity is insufficient." if not proposals else None,
        )

    @staticmethod
    def _greedy(pool, required: int) -> list[ProposedAllocation] | None:
        remaining = required
        allocations: list[ProposedAllocation] = []
        for supplier in pool:
            quantity = min(remaining, supplier.available_capacity)
            if quantity:
                allocations.append(ProposedAllocation(supplier_id=supplier.supplier_id, quantity=quantity))
                remaining -= quantity
            if remaining <= 0:
                return allocations
        return None
