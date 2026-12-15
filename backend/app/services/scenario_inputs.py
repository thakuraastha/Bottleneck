"""Effective, versioned planning inputs for one incident.

Every recovery calculation runs against a ``ScenarioInputs`` snapshot: persisted
source records plus the incident's active analyst assumptions. The snapshot has
a content hash (``input_version``) so approvals can be bound to the exact data
and assumptions they were reviewed under.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import Any

from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.tables import AssumptionSetRow, IncidentRow, PurchaseOrderRow
from app.models.domain import (
    DemandRecord,
    InventoryRecord,
    ProductionRequirement,
    Shipment,
    Supplier,
)
from app.tools import SupplyChainTools


CONSTRAINT_ENGINE_VERSION = "feasibility-v2"

# Incident types where the named supplier itself cannot be relied on.
SUPPLIER_FAILURE_EVENT_TYPES = {"SUPPLIER_CAPACITY_FAILURE", "QUALITY_FAILURE"}
TERMINAL_INCIDENT_STATUSES = {"CLOSED"}


class ScenarioAssumptions(BaseModel):
    """Analyst-controlled overrides. Every field is optional; empty means 'use source data'."""

    model_config = ConfigDict(extra="forbid")

    demand_multiplier: float | None = Field(default=None, gt=0, le=10)
    supplier_capacity: dict[str, int] = Field(default_factory=dict)
    supplier_lead_time_delta_days: dict[str, int] = Field(default_factory=dict)
    lead_time_delta_days: int = Field(default=0, ge=-60, le=365)
    inventory_delta_units: int = Field(default=0, ge=-1_000_000, le=1_000_000)
    transport_capacity_units: int | None = Field(default=None, ge=0)
    transport_delay_days: int = Field(default=0, ge=0, le=365)
    budget: float | None = Field(default=None, ge=0)
    minimum_quality: float | None = Field(default=None, ge=0, le=100)
    max_disruption_shortage_units: int | None = Field(default=None, ge=0)
    reported_supplier_capacity: dict[str, int] = Field(default_factory=dict)
    unavailable_suppliers: list[str] = Field(default_factory=list)

    @field_validator("supplier_capacity", "reported_supplier_capacity")
    @classmethod
    def _non_negative(cls, value: dict[str, int]) -> dict[str, int]:
        if any(quantity < 0 for quantity in value.values()):
            raise ValueError("capacities cannot be negative")
        return value

    def is_empty(self) -> bool:
        return self == ScenarioAssumptions()


class InputConflict(BaseModel):
    field: str
    entity: str
    source_value: Any
    reported_value: Any
    resolution: str


class ScenarioInputs(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    incident_id: str
    event_type: str
    component_id: str | None
    primary_supplier_id: str | None
    order_id: str | None
    start_date: date
    horizon_days: int
    required_quantity: int
    suppliers: dict[str, Supplier]
    source_suppliers: dict[str, Supplier]
    inventory: list[InventoryRecord]
    demand: list[DemandRecord]
    shipments: list[Shipment]
    production: list[ProductionRequirement]
    budget: float
    minimum_quality: float
    max_disruption_shortage_units: int | None
    transport_capacity_units: int | None
    transport_delay_days: int
    disallowed_supplier_ids: list[str]
    assumptions: ScenarioAssumptions
    assumption_version: int
    missing_data: list[str] = Field(default_factory=list)
    conflicts: list[InputConflict] = Field(default_factory=list)
    basis: dict[str, str] = Field(default_factory=dict)

    @property
    def end_date(self) -> date:
        return self.start_date + timedelta(days=self.horizon_days - 1)

    def supplier_basis(self, supplier_id: str, field: str) -> str:
        return self.basis.get(f"supplier:{supplier_id}:{field}", "CONFIRMED")

    def input_version(self) -> str:
        """Hash of every value that can change a feasibility or cost result."""
        payload = {
            "incident_id": self.incident_id,
            "event_type": self.event_type,
            "component_id": self.component_id,
            "primary_supplier_id": self.primary_supplier_id,
            "order_id": self.order_id,
            "start_date": self.start_date,
            "horizon_days": self.horizon_days,
            "required_quantity": self.required_quantity,
            "suppliers": {key: value.model_dump(mode="json") for key, value in sorted(self.suppliers.items())},
            "inventory": [row.model_dump(mode="json") for row in sorted(self.inventory, key=lambda r: r.warehouse_id)],
            "demand": [row.model_dump(mode="json") for row in sorted(self.demand, key=lambda r: r.date)],
            "shipments": [row.model_dump(mode="json") for row in sorted(self.shipments, key=lambda r: r.shipment_id)],
            "production": [row.model_dump(mode="json") for row in sorted(self.production, key=lambda r: r.production_line_id)],
            "disallowed": sorted(self.disallowed_supplier_ids),
            "transport_capacity_units": self.transport_capacity_units,
            "transport_delay_days": self.transport_delay_days,
        }
        return "in-" + canonical_hash(payload)[:24]

    def constraint_version(self) -> str:
        payload = {
            "engine": CONSTRAINT_ENGINE_VERSION,
            "budget": self.budget,
            "minimum_quality": self.minimum_quality,
            "max_disruption_shortage_units": self.max_disruption_shortage_units,
        }
        return "cv-" + canonical_hash(payload)[:24]


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(jsonable_encoder(value), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ScenarioInputLoader:
    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.tools = SupplyChainTools(session)

    def active_assumption_set(self, incident_id: str) -> AssumptionSetRow | None:
        return self.session.scalar(
            select(AssumptionSetRow)
            .where(AssumptionSetRow.incident_id == incident_id, AssumptionSetRow.active.is_(True))
            .order_by(AssumptionSetRow.version.desc())
        )

    def load(
        self,
        incident_id: str,
        *,
        assumptions: ScenarioAssumptions | None = None,
        assumption_version: int | None = None,
    ) -> ScenarioInputs:
        incident = self.session.get(IncidentRow, incident_id)
        if incident is None:
            raise LookupError(f"incident not found: {incident_id}")
        if assumptions is None:
            active = self.active_assumption_set(incident_id)
            assumptions = ScenarioAssumptions.model_validate(active.assumptions) if active else ScenarioAssumptions()
            assumption_version = active.version if active else 0
        elif assumption_version is None:
            assumption_version = -1  # hypothetical (sensitivity) inputs, never persisted as approved
        return self.build(incident, assumptions, assumption_version)

    def build(
        self, incident: IncidentRow, assumptions: ScenarioAssumptions, assumption_version: int
    ) -> ScenarioInputs:
        settings = self.settings
        start = settings.simulation_date
        horizon = settings.planning_horizon_days
        end = start + timedelta(days=horizon - 1)
        missing: list[str] = []
        basis: dict[str, str] = {}
        component_id = incident.component_id

        source_suppliers: dict[str, Supplier] = {}
        inventory: list[InventoryRecord] = []
        demand: list[DemandRecord] = []
        production: list[ProductionRequirement] = []
        shipments: list[Shipment] = []
        required_quantity = 0

        if not component_id:
            missing.append("component_id")
        else:
            source_suppliers = {
                row.supplier_id: row
                for row in self.tools.get_component_suppliers(component_id, active_only=False)
            }
            try:
                inventory = self.tools.get_inventory(component_id)
            except LookupError:
                missing.append("inventory")
            demand = self.tools.get_demand(component_id, start, end)
            if not demand:
                missing.append("demand")
            production = self.tools.get_production_requirements(component_id)
            if not production:
                missing.append("production_requirements")
        if not incident.order_id:
            missing.append("order_id")
        else:
            order = self.session.get(PurchaseOrderRow, incident.order_id)
            if order is None:
                missing.append("purchase_order")
            else:
                required_quantity = max(0, order.ordered_quantity - order.received_quantity)
                shipments = self.tools.get_shipments(incident.order_id)
                if not shipments:
                    missing.append("shipments")
        if not incident.supplier_id:
            missing.append("supplier_id")

        # ---- apply assumptions ----
        suppliers: dict[str, Supplier] = {}
        conflicts: list[InputConflict] = []
        for supplier_id, supplier in source_suppliers.items():
            updates: dict[str, Any] = {}
            if supplier_id in assumptions.supplier_capacity:
                updates["available_capacity"] = assumptions.supplier_capacity[supplier_id]
                basis[f"supplier:{supplier_id}:available_capacity"] = "ASSUMED"
            reported = assumptions.reported_supplier_capacity.get(supplier_id)
            if reported is not None:
                current = updates.get("available_capacity", supplier.available_capacity)
                if reported != current:
                    conservative = min(reported, current)
                    conflicts.append(InputConflict(
                        field="available_capacity",
                        entity=supplier_id,
                        source_value=current,
                        reported_value=reported,
                        resolution=f"conservative minimum {conservative} used until reconciled",
                    ))
                    updates["available_capacity"] = conservative
                    basis[f"supplier:{supplier_id}:available_capacity"] = "CONFLICTING"
            lead_delta = assumptions.lead_time_delta_days + assumptions.supplier_lead_time_delta_days.get(supplier_id, 0)
            if lead_delta:
                updates["lead_time_days"] = max(0, supplier.lead_time_days + lead_delta)
                if supplier.expedite_lead_time_days is not None:
                    updates["expedite_lead_time_days"] = max(0, supplier.expedite_lead_time_days + lead_delta)
                basis[f"supplier:{supplier_id}:lead_time_days"] = "ASSUMED"
            if supplier_id in assumptions.unavailable_suppliers:
                updates["status"] = "UNAVAILABLE_ASSUMED"
                basis[f"supplier:{supplier_id}:status"] = "ASSUMED"
            suppliers[supplier_id] = supplier.model_copy(update=updates) if updates else supplier

        if assumptions.inventory_delta_units and inventory:
            first, *rest = inventory
            adjusted = max(0, first.on_hand_quantity + assumptions.inventory_delta_units)
            inventory = [first.model_copy(update={"on_hand_quantity": max(adjusted, first.reserved_quantity)}), *rest]
            basis["inventory"] = "ASSUMED"
        if assumptions.demand_multiplier is not None and demand:
            demand = [
                row.model_copy(update={"demand_quantity": int(round(row.demand_quantity * assumptions.demand_multiplier))})
                for row in demand
            ]
            basis["demand"] = "ASSUMED"

        if assumptions.transport_capacity_units is not None:
            basis["transport_capacity"] = "ASSUMED"
        else:
            basis["transport_capacity"] = "MISSING"
        if assumptions.transport_delay_days:
            basis["transport_delay"] = "ASSUMED"

        budget = assumptions.budget if assumptions.budget is not None else settings.maximum_additional_budget
        basis["budget"] = "ASSUMED" if assumptions.budget is not None else "POLICY"
        minimum_quality = (
            assumptions.minimum_quality if assumptions.minimum_quality is not None else settings.minimum_quality_score
        )
        basis["minimum_quality"] = "ASSUMED" if assumptions.minimum_quality is not None else "POLICY"
        tolerance = (
            assumptions.max_disruption_shortage_units
            if assumptions.max_disruption_shortage_units is not None
            else settings.max_disruption_shortage_units
        )

        return ScenarioInputs(
            incident_id=incident.incident_id,
            event_type=incident.event_type,
            component_id=component_id,
            primary_supplier_id=incident.supplier_id,
            order_id=incident.order_id,
            start_date=start,
            horizon_days=horizon,
            required_quantity=required_quantity,
            suppliers=suppliers,
            source_suppliers=source_suppliers,
            inventory=inventory,
            demand=demand,
            shipments=shipments,
            production=production,
            budget=float(budget),
            minimum_quality=float(minimum_quality),
            max_disruption_shortage_units=tolerance,
            transport_capacity_units=assumptions.transport_capacity_units,
            transport_delay_days=assumptions.transport_delay_days,
            disallowed_supplier_ids=sorted(self._disallowed_supplier_ids(incident)),
            assumptions=assumptions,
            assumption_version=assumption_version or 0,
            missing_data=missing,
            conflicts=conflicts,
            basis=basis,
        )

    def _disallowed_supplier_ids(self, incident: IncidentRow) -> set[str]:
        """Suppliers that a recovery plan must not rely on.

        A supplier is excluded when this incident or another open incident for
        the same component reports that supplier as failed (capacity or quality).
        A merely *delayed* supplier is not excluded: waiting for, or expediting,
        its in-transit shipment remains a legitimate option to compare.
        """
        disallowed: set[str] = set()
        if incident.supplier_id and incident.event_type in SUPPLIER_FAILURE_EVENT_TYPES:
            disallowed.add(incident.supplier_id)
        if incident.component_id:
            rows = self.session.scalars(
                select(IncidentRow).where(IncidentRow.component_id == incident.component_id)
            ).all()
            for row in rows:
                if (
                    row.incident_id != incident.incident_id
                    and row.supplier_id
                    and row.status not in TERMINAL_INCIDENT_STATUSES
                    and row.event_type in SUPPLIER_FAILURE_EVENT_TYPES
                ):
                    disallowed.add(row.supplier_id)
        return disallowed
