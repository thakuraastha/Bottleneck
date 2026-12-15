"""Immutable, content-hashed strategy revisions and their explanations."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.tables import (
    ConstraintViolationRow,
    EvidenceRow,
    ExecutionPlanRow,
    IncidentRow,
    RecoveryStrategyRow,
    StrategyEvaluationRow,
)
from app.engines import APPROVABLE_STATUSES
from app.services.scenario_inputs import ScenarioInputs, canonical_hash
from app.services.strategy_pipeline import EvaluatedStrategy, StrategyPipelineResult


class ApprovalStatus:
    PENDING_APPROVAL = "PENDING_APPROVAL"
    NOT_APPROVABLE = "NOT_APPROVABLE"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"
    INVALIDATED = "INVALIDATED"


OPEN_STATUSES = {ApprovalStatus.PENDING_APPROVAL, ApprovalStatus.APPROVED}

# Output provenance labels used across the system.
ORIGIN_KIND = {
    "model": "MODEL_GENERATED",
    "deterministic_planner": "DETERMINISTIC",
    "fallback": "FALLBACK_GENERATED",
    "analyst": "HUMAN_AUTHORED",
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def content_payload(
    strategy_data: dict[str, Any],
    *,
    feasibility_status: str,
    input_version: str,
    constraint_version: str,
    evidence_fingerprint: str,
) -> dict[str, Any]:
    """The exact fields an approval is bound to.

    Revision ids, timestamps, and run-specific evidence ids are excluded; the
    evidence is represented by a run-independent fingerprint of its facts.
    """
    data = {key: value for key, value in strategy_data.items() if key not in {"strategy_id", "supporting_evidence"}}
    return {
        "strategy": data,
        "feasibility_status": feasibility_status,
        "input_version": input_version,
        "constraint_version": constraint_version,
        "evidence_fingerprint": evidence_fingerprint,
    }


def evidence_fingerprint(session: Session, evidence_ids: list[str]) -> str:
    if not evidence_ids:
        return "none"
    rows = session.scalars(select(EvidenceRow).where(EvidenceRow.evidence_id.in_(evidence_ids))).all()
    facts = sorted(
        (row.evidence_type, row.field, canonical_hash(row.value), row.unit or "", row.source_system, row.source_record_id)
        for row in rows
    )
    return "ev-" + canonical_hash(facts)[:24]


def compute_content_hash(row: RecoveryStrategyRow) -> str:
    return "sha256:" + canonical_hash(content_payload(
        row.strategy_data,
        feasibility_status=row.feasibility_status or "",
        input_version=row.input_version or "",
        constraint_version=row.constraint_version or "",
        evidence_fingerprint=(row.provenance or {}).get("evidence_fingerprint", ""),
    ))


class StrategyRevisionService:
    def __init__(self, session: Session) -> None:
        self.session = session

    # ------------------------------------------------------------------ persist
    def persist(
        self,
        *,
        incident_id: str,
        workflow_run_id: str,
        result: StrategyPipelineResult,
        inputs: ScenarioInputs,
        planning_round: int,
        created_by: str,
        evidence_ids: list[str],
        authors: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Persist each evaluated strategy as a revision; returns temp id -> stored id.

        Idempotent: identical content for the same strategy key reuses the
        existing open revision instead of creating a duplicate.
        """
        mapping: dict[str, str] = {}
        now = utc_now()
        for item in result.evaluated:
            stored = self._persist_one(
                item, incident_id=incident_id, workflow_run_id=workflow_run_id,
                inputs=inputs, planning_round=planning_round,
                created_by=(authors or {}).get(item.strategy.strategy_id, created_by), now=now,
            )
            mapping[item.strategy.strategy_id] = stored.strategy_id
        self.session.flush()
        recommended = mapping.get(result.recommended_strategy_id or "")
        for item in result.evaluated:
            row = self.session.get(RecoveryStrategyRow, mapping[item.strategy.strategy_id])
            row.explanation = self.build_explanation(
                row, item, result, inputs, evidence_ids,
                recommended_id=recommended, mapping=mapping,
                model_rationale=item.rationale if item.origin == "model" else None,
            )
        return mapping

    def _persist_one(self, item: EvaluatedStrategy, *, incident_id, workflow_run_id, inputs, planning_round, created_by, now) -> RecoveryStrategyRow:
        input_version = inputs.input_version()
        constraint_version = inputs.constraint_version()
        latest = self.latest_revision(incident_id, item.strategy_key)
        strategy_data = item.strategy.model_dump(mode="json")
        fingerprint = evidence_fingerprint(self.session, list(item.strategy.supporting_evidence))
        probe = RecoveryStrategyRow(
            strategy_data=strategy_data,
            feasibility_status=item.feasibility.status.value,
            input_version=input_version,
            constraint_version=constraint_version,
            provenance={"evidence_fingerprint": fingerprint},
        )
        content_hash = compute_content_hash(probe)
        if latest is not None and latest.content_hash == content_hash and latest.approval_status in (
            OPEN_STATUSES | {ApprovalStatus.NOT_APPROVABLE, ApprovalStatus.REJECTED}
        ):
            return latest
        revision = (latest.revision or 0) + 1 if latest else 1
        strategy_id = str(uuid5(NAMESPACE_URL, f"bottleneck:{item.strategy_key}:{revision}:{content_hash}"))
        existing = self.session.get(RecoveryStrategyRow, strategy_id)
        if existing is not None:
            return existing
        if latest is not None and latest.approval_status in OPEN_STATUSES:
            self._close(
                latest,
                ApprovalStatus.SUPERSEDED if latest.approval_status == ApprovalStatus.PENDING_APPROVAL else ApprovalStatus.INVALIDATED,
                f"superseded by revision {revision} (content changed)",
            )
        strategy_data = {**strategy_data, "strategy_id": strategy_id}
        row = RecoveryStrategyRow(
            strategy_id=strategy_id,
            incident_id=incident_id,
            workflow_run_id=workflow_run_id,
            strategy_type=item.strategy.strategy_type.value,
            strategy_data=strategy_data,
            revision_number=planning_round,
            created_at=now,
            strategy_key=item.strategy_key,
            revision=revision,
            input_version=input_version,
            constraint_version=constraint_version,
            assumption_version=inputs.assumption_version,
            evidence_refs=list(item.strategy.supporting_evidence),
            approval_status=(
                ApprovalStatus.PENDING_APPROVAL
                if item.feasibility.status.value in APPROVABLE_STATUSES
                else ApprovalStatus.NOT_APPROVABLE
            ),
            feasibility_status=item.feasibility.status.value,
            feasibility=item.feasibility.model_dump(mode="json"),
            provenance={
                "origin": item.origin,
                "output_kind": ORIGIN_KIND.get(item.origin, "UNSPECIFIED"),
                "feasibility": "DETERMINISTIC (" + "feasibility-v2" + ")",
                "simulation": "DETERMINISTIC (SupplySimulator)",
                "scoring": "DETERMINISTIC (" + item.evaluation.formula_version + ")",
                "rationale": item.rationale,
                "evidence_fingerprint": fingerprint,
            },
            created_by=created_by,
            supersedes_strategy_id=latest.strategy_id if latest else None,
        )
        row.content_hash = compute_content_hash(row)
        self.session.add(row)
        self.session.add(StrategyEvaluationRow(
            strategy_id=strategy_id,
            valid=item.evaluation.valid,
            weighted_score=item.evaluation.weighted_score,
            evaluation_data={**item.evaluation.model_dump(mode="json"), "strategy_id": strategy_id},
            evaluated_at=now,
        ))
        for violation in item.constraints.constraint_violations:
            self.session.add(ConstraintViolationRow(
                strategy_id=strategy_id,
                constraint_name=violation.constraint_name,
                expected_value=jsonable_encoder(violation.expected_value),
                actual_value=jsonable_encoder(violation.actual_value),
                affected_entity=violation.affected_entity,
                explanation=violation.explanation,
            ))
        return row

    def latest_revision(self, incident_id: str, strategy_key: str) -> RecoveryStrategyRow | None:
        return self.session.scalar(
            select(RecoveryStrategyRow)
            .where(RecoveryStrategyRow.incident_id == incident_id, RecoveryStrategyRow.strategy_key == strategy_key)
            .order_by(RecoveryStrategyRow.revision.desc())
            .limit(1)
        )

    # ------------------------------------------------------------- invalidation
    def invalidate_stale(self, incident_id: str, *, input_version: str, constraint_version: str, reason: str) -> list[str]:
        """Invalidate open revisions reviewed under different inputs or constraints."""
        changed: list[str] = []
        rows = self.session.scalars(
            select(RecoveryStrategyRow).where(
                RecoveryStrategyRow.incident_id == incident_id,
                RecoveryStrategyRow.approval_status.in_(sorted(OPEN_STATUSES)),
            )
        ).all()
        for row in rows:
            if row.input_version != input_version or row.constraint_version != constraint_version:
                self._close(row, ApprovalStatus.INVALIDATED, reason)
                changed.append(row.strategy_id)
        return changed

    def _close(self, row: RecoveryStrategyRow, status: str, reason: str) -> None:
        was_approved = row.approval_status == ApprovalStatus.APPROVED
        row.approval_status = status
        row.invalidated_reason = reason
        if was_approved:
            plan = self.session.scalar(select(ExecutionPlanRow).where(ExecutionPlanRow.strategy_id == row.strategy_id))
            if plan is not None and plan.status in (None, "AUTHORIZED"):
                plan.status = "REVOKED"
                plan.revoked_at = utc_now()
                plan.revoked_reason = reason
            incident = self.session.get(IncidentRow, row.incident_id)
            if incident is not None and incident.status == "APPROVED":
                incident.status = "WAITING_FOR_APPROVAL"
                incident.updated_at = utc_now()

    # -------------------------------------------------------------- explanation
    def build_explanation(
        self,
        row: RecoveryStrategyRow,
        item: EvaluatedStrategy,
        result: StrategyPipelineResult,
        inputs: ScenarioInputs,
        evidence_ids: list[str],
        *,
        recommended_id: str | None,
        mapping: dict[str, str],
        model_rationale: str | None,
    ) -> dict[str, Any]:
        incident = self.session.get(IncidentRow, row.incident_id)
        report = item.feasibility
        metrics = report.metrics
        evidence_rows = self.session.scalars(
            select(EvidenceRow).where(EvidenceRow.evidence_id.in_(row.evidence_refs or []))
        ).all() if row.evidence_refs else []
        delay_days = max(((s.revised_eta - s.original_eta).days for s in inputs.shipments), default=None)
        actions = []
        for allocation in item.strategy.supplier_allocations:
            supplier = inputs.suppliers.get(allocation.supplier_id)
            if allocation.supplier_id == inputs.primary_supplier_id and not allocation.expedite:
                actions.append({
                    "action": "retain_in_transit_shipment",
                    "supplier_id": allocation.supplier_id,
                    "quantity": allocation.quantity,
                    "expected_arrival": allocation.expected_arrival_date,
                    "source": "shipments.revised_eta",
                })
            else:
                actions.append({
                    "action": "expedite_order" if allocation.expedite else "place_replacement_order",
                    "supplier_id": allocation.supplier_id,
                    "quantity": allocation.quantity,
                    "unit_price": allocation.unit_price,
                    "expected_arrival": allocation.expected_arrival_date,
                    "lead_time_days": (supplier.expedite_lead_time_days if allocation.expedite else supplier.lead_time_days) if supplier else None,
                    "source": f"suppliers/{allocation.supplier_id}",
                })
        alternatives = []
        for other in result.evaluated:
            if other.strategy_key == item.strategy_key:
                continue
            alternatives.append({
                "strategy_id": mapping.get(other.strategy.strategy_id),
                "strategy_key": other.strategy_key,
                "strategy_type": other.strategy.strategy_type.value,
                "feasibility_status": other.feasibility.status.value,
                "weighted_score": other.evaluation.weighted_score,
                "additional_cost": other.strategy.estimated_additional_cost,
                "disruption_shortage_units": other.feasibility.metrics.disruption_shortage_units if other.feasibility.metrics else None,
                "note": (
                    other.feasibility.summary if not other.evaluation.valid
                    else "recommended strategy" if mapping.get(other.strategy.strategy_id) == recommended_id
                    else f"feasible; lower weighted score ({other.evaluation.weighted_score})"
                ),
            })
        uncertainty = {
            "unverified_constraints": [check.model_dump(mode="json") for check in report.unverified],
            "input_conflicts": [conflict.model_dump(mode="json") for conflict in inputs.conflicts],
            "missing_data": list(inputs.missing_data),
            "analyst_assumptions": inputs.assumptions.model_dump(mode="json", exclude_defaults=True),
            "modeling_assumptions": [
                "Lost-sales daily simulation: unmet demand is not back-ordered.",
                "Units moved off the primary order are cancelled without penalty (no cancellation terms in source data).",
                "Supplier lead times and capacities are taken as stated in supplier records.",
            ],
        }
        return jsonable_encoder({
            "is_recommended": row.strategy_id == recommended_id,
            "disruption": {
                "incident_id": row.incident_id,
                "title": incident.title if incident else None,
                "event_type": inputs.event_type,
                "supplier_id": inputs.primary_supplier_id,
                "order_id": inputs.order_id,
                "delay_days": delay_days,
                "source": "shipments.original_eta/revised_eta",
            },
            "affected_dependencies": {
                "component_id": inputs.component_id,
                "purchase_order": inputs.order_id,
                "outstanding_quantity": inputs.required_quantity,
                "production_lines": [line.production_line_id for line in inputs.production],
                "warehouses": [record.warehouse_id for record in inputs.inventory],
            },
            "constraints": [
                {"name": check.name, "hard": check.hard, "passed": check.passed, "basis": check.basis.value,
                 "entity": check.entity, "expected": check.expected, "actual": check.actual}
                for check in report.checks
            ],
            "feasibility": {"status": report.status.value, "summary": report.summary},
            "supporting_evidence": [
                {"evidence_id": ev.evidence_id, "field": ev.field, "value": ev.value, "unit": ev.unit,
                 "type": ev.evidence_type, "source": f"{ev.source_system}/{ev.source_record_id}"}
                for ev in evidence_rows
            ],
            "proposed_actions": actions,
            "expected_outcome": metrics.model_dump(mode="json") if metrics else None,
            "estimated_cost": {
                "additional_procurement_cost": item.strategy.estimated_additional_cost,
                "disruption_downtime_cost": metrics.disruption_downtime_cost if metrics else None,
                "total_recovery_cost": metrics.total_recovery_cost if metrics else None,
                "basis": "DETERMINISTIC: supplier unit prices, expedite surcharges, production downtime cost per day",
            },
            "uncertainty": uncertainty,
            "alternatives": alternatives,
            "approval_requirements": {
                "role": "approver",
                "bound_to": {"strategy_id": row.strategy_id, "revision": row.revision, "content_hash": row.content_hash},
                "must_acknowledge": [check.name for check in report.unverified if check.hard],
                "approvable": report.status.value in APPROVABLE_STATUSES,
                "separation_of_duties": "the approver cannot be the author of this revision",
                "execution": "Approval authorizes a plan record only. No purchase order, supplier, or carrier action is executed.",
            },
            "agent_statement_checks": verify_statements(model_rationale, item, inputs) if model_rationale else [],
            "provenance": row.provenance,
            "numbers_traceable_to": "deterministic simulation, feasibility engine, and persisted source records",
        })


_NUMBER = re.compile(r"(?<![\w-])\d[\d,]*(?:\.\d+)?")
_DATES = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b",
    re.I,
)
_ABSOLUTE = re.compile(r"\b(guarantee[sd]?|certain(?:ly)?|zero risk|no risk|always)\b", re.I)


def verify_statements(text: str, item: EvaluatedStrategy, inputs: ScenarioInputs) -> list[dict[str, Any]]:
    """Flag numbers in a model's rationale that no deterministic value supports."""
    known: set[float] = {float(inputs.required_quantity), float(inputs.horizon_days)}
    for allocation in item.strategy.supplier_allocations:
        known |= {float(allocation.quantity), float(allocation.unit_price)}
    for supplier in inputs.suppliers.values():
        known |= {
            float(supplier.available_capacity), float(supplier.lead_time_days), float(supplier.unit_price),
            float(supplier.quality_score), float(supplier.reliability_score),
        }
        if supplier.expedite_lead_time_days is not None:
            known.add(float(supplier.expedite_lead_time_days))
        if supplier.expedite_unit_surcharge is not None:
            known.add(float(supplier.expedite_unit_surcharge))
    known.add(float(item.strategy.estimated_additional_cost))
    if item.feasibility.metrics:
        metrics = item.feasibility.metrics
        known |= {float(metrics.disruption_shortage_units), float(metrics.total_shortage_units),
                  float(metrics.total_recovery_cost)}
    for shipment in inputs.shipments:
        known.add(float((shipment.revised_eta - shipment.original_eta).days))
    findings: list[dict[str, Any]] = []
    scrubbed = _DATES.sub(" ", text)
    for match in _NUMBER.finditer(scrubbed):
        try:
            value = float(match.group(0).replace(",", ""))
        except ValueError:
            continue
        if value in known:
            continue
        findings.append({
            "statement": scrubbed[max(0, match.start() - 40): match.end() + 40].strip(),
            "value": match.group(0),
            "status": "UNSUPPORTED",
            "detail": "No deterministic calculation or source record produced this number.",
        })
    for match in _ABSOLUTE.finditer(text):
        findings.append({
            "statement": text[max(0, match.start() - 40): match.end() + 40].strip(),
            "value": match.group(0),
            "status": "OVERSTATED",
            "detail": "Absolute certainty is not supported by a simulation-based estimate.",
        })
    if "feasib" in text.lower() and not item.feasibility.approvable:
        findings.append({
            "statement": text[:160],
            "value": "feasible",
            "status": "CONFLICTS_WITH_VALIDATION",
            "detail": f"Deterministic validation result is {item.feasibility.status.value}.",
        })
    return findings
