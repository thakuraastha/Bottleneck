"""Version-bound human approval.

An approval authorizes exactly one strategy revision, identified by its
revision id, revision number, and content hash, under the inputs and
constraints it was computed with. Identity comes from the authenticated
principal only.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from fastapi.encoders import jsonable_encoder
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.tables import (
    ExecutionPlanRow,
    HumanDecisionRow,
    IncidentRow,
    RecoveryStrategyRow,
    ReflectionRunRow,
    WorkflowRunRow,
)
from app.models.domain import DecisionType, IncidentStatus, utc_now
from app.security.auth import Permission, Principal, record_audit
from app.services.scenario_inputs import ScenarioInputLoader
from app.services.strategy_revisions import ApprovalStatus, StrategyRevisionService, compute_content_hash


class DecisionError(Exception):
    status_code = 409


class DecisionConflictError(DecisionError):
    status_code = 409


class DecisionForbiddenError(DecisionError):
    status_code = 403


class DecisionNotFoundError(DecisionError):
    status_code = 404


class DecisionValidationError(DecisionError):
    status_code = 422


class StaleRevisionError(DecisionConflictError):
    """Inputs or constraints changed since the revision was computed."""


@dataclass(frozen=True)
class DecisionResult:
    decision_id: int
    incident_status: str
    execution_plan_id: str | None
    duplicate: bool
    strategy_id: str
    revision: int | None
    content_hash: str | None
    approval_status: str


class HumanDecisionService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    def decide(
        self,
        *,
        principal: Principal,
        incident_id: str,
        strategy_id: str,
        decision: DecisionType,
        expected_revision: int,
        expected_content_hash: str,
        reason: str | None = None,
        idempotency_key: str | None = None,
        acknowledged_uncertainties: list[str] | None = None,
        request_id: str | None = None,
    ) -> DecisionResult:
        action = f"strategy.{decision.value.lower()}"
        try:
            result = self._decide(
                principal=principal, incident_id=incident_id, strategy_id=strategy_id, decision=decision,
                expected_revision=expected_revision, expected_content_hash=expected_content_hash,
                reason=reason, idempotency_key=idempotency_key,
                acknowledged=set(acknowledged_uncertainties or []),
            )
        except DecisionError as exc:
            self.session.rollback()
            record_audit(
                self.session, user_id=principal.user_id, role=principal.role.value, action=action,
                outcome="DENIED", target=strategy_id,
                detail={"incident_id": incident_id, "reason": str(exc), "revision": expected_revision},
                request_id=request_id,
            )
            raise
        record_audit(
            self.session, user_id=principal.user_id, role=principal.role.value, action=action,
            outcome="DUPLICATE" if result.duplicate else "ALLOWED", target=strategy_id,
            detail={"incident_id": incident_id, "revision": result.revision, "content_hash": result.content_hash,
                    "execution_plan_id": result.execution_plan_id},
            request_id=request_id,
        )
        return result

    # ------------------------------------------------------------------ core
    def _decide(self, *, principal, incident_id, strategy_id, decision, expected_revision,
                expected_content_hash, reason, idempotency_key, acknowledged) -> DecisionResult:
        if not principal.can(Permission.DECIDE_STRATEGY):
            raise DecisionForbiddenError(f"role '{principal.role.value}' cannot approve or reject strategies")
        if decision == DecisionType.REJECT and not (reason and reason.strip()):
            raise DecisionValidationError("a rejection reason is required")

        if idempotency_key:
            prior = self.session.scalar(select(HumanDecisionRow).where(HumanDecisionRow.idempotency_key == idempotency_key))
            if prior is not None:
                if (prior.decided_by_user_id, prior.strategy_id, prior.decision) != (principal.user_id, strategy_id, decision.value):
                    raise DecisionConflictError("idempotency key was already used for a different decision")
                return self._result_for(prior, duplicate=True)

        incident = self.session.get(IncidentRow, incident_id)
        if incident is None:
            raise DecisionNotFoundError(f"incident not found: {incident_id}")
        row = self.session.get(RecoveryStrategyRow, strategy_id)
        if row is None or row.incident_id != incident_id:
            raise DecisionNotFoundError("strategy revision does not belong to incident")
        if row.content_hash is None or row.revision is None:
            raise DecisionConflictError("legacy strategy without a revision binding cannot be decided; re-run the workflow")

        # ---- exact-revision binding ----
        if expected_revision != row.revision:
            raise DecisionConflictError(
                f"decision targets revision {expected_revision} but this record is revision {row.revision}"
            )
        if expected_content_hash != row.content_hash:
            raise DecisionConflictError("content hash does not match the reviewed revision")
        if compute_content_hash(row) != row.content_hash:
            raise DecisionConflictError("stored strategy content no longer matches its hash; refusing decision")
        latest = StrategyRevisionService(self.session).latest_revision(incident_id, row.strategy_key)
        if latest is not None and latest.strategy_id != row.strategy_id:
            raise StaleRevisionError(
                f"revision {row.revision} is superseded by revision {latest.revision}; review the latest revision"
            )

        # ---- repeat of an identical decision by the same principal ----
        same = self.session.scalar(select(HumanDecisionRow).where(
            HumanDecisionRow.strategy_id == strategy_id,
            HumanDecisionRow.decision == decision.value,
            HumanDecisionRow.decided_by_user_id == principal.user_id,
        ))
        settled = ApprovalStatus.APPROVED if decision == DecisionType.APPROVE else ApprovalStatus.REJECTED
        if same is not None and row.approval_status == settled:
            # Only a repeat of the decision that is still in force is a harmless duplicate.
            return self._result_for(same, duplicate=True)

        # ---- status gates ----
        if row.approval_status == ApprovalStatus.REJECTED:
            raise DecisionConflictError("rejected strategies cannot proceed; an analyst must create a new revision")
        if row.approval_status in {ApprovalStatus.SUPERSEDED, ApprovalStatus.INVALIDATED}:
            raise StaleRevisionError(
                f"revision is {row.approval_status.lower()}: {row.invalidated_reason or 'renewed review required'}"
            )
        if decision == DecisionType.APPROVE and row.approval_status == ApprovalStatus.NOT_APPROVABLE:
            raise DecisionConflictError(
                f"strategy failed deterministic feasibility ({row.feasibility_status}) and cannot be approved"
            )
        if decision == DecisionType.APPROVE and row.approval_status == ApprovalStatus.APPROVED:
            raise DecisionConflictError("revision is already approved by another approver")

        # ---- assumptions / data freshness ----
        inputs = ScenarioInputLoader(self.session, self.settings).load(incident_id)
        current_input, current_constraints = inputs.input_version(), inputs.constraint_version()
        if row.input_version != current_input or row.constraint_version != current_constraints:
            StrategyRevisionService(self.session).invalidate_stale(
                incident_id, input_version=current_input, constraint_version=current_constraints,
                reason="source data or assumptions changed after this revision was computed",
            )
            self.session.commit()
            raise StaleRevisionError("assumptions or source data changed since this revision was computed; renewed review required")

        if decision == DecisionType.APPROVE:
            return self._approve(principal, incident, row, reason, idempotency_key, acknowledged)
        return self._reject(principal, incident, row, reason, idempotency_key)

    def _approve(self, principal, incident, row, reason, idempotency_key, acknowledged) -> DecisionResult:
        if incident.status != IncidentStatus.WAITING_FOR_APPROVAL.value:
            raise DecisionConflictError(f"incident status {incident.status} does not accept an approval")
        if row.created_by == principal.user_id:
            raise DecisionForbiddenError("separation of duties: the author of a revision cannot approve it")
        reflection = self.session.scalar(
            select(ReflectionRunRow)
            .where(ReflectionRunRow.workflow_run_id == row.workflow_run_id)
            .order_by(ReflectionRunRow.revision_number.desc(), ReflectionRunRow.created_at.desc())
        )
        if reflection is None or not reflection.passed:
            raise DecisionConflictError("the review stage for this revision's run did not pass")
        required = set((row.explanation or {}).get("approval_requirements", {}).get("must_acknowledge", []))
        missing = sorted(required - acknowledged)
        if missing:
            raise DecisionValidationError(
                "approval must acknowledge unverified assumptions: " + ", ".join(missing)
            )
        active_plan = self.session.scalar(select(ExecutionPlanRow).where(ExecutionPlanRow.incident_id == incident.incident_id))
        if active_plan is not None and active_plan.status in (None, "AUTHORIZED"):
            raise DecisionConflictError(
                f"incident already has an authorized plan for strategy {active_plan.strategy_id}; reject it first"
            )

        decision_row = self._decision_row(principal, row, DecisionType.APPROVE, reason, idempotency_key, sorted(acknowledged))
        self.session.add(decision_row)
        self.session.flush()
        plan_data = {
            "strategy": row.strategy_data,
            "strategy_id": row.strategy_id,
            "strategy_key": row.strategy_key,
            "revision": row.revision,
            "content_hash": row.content_hash,
            "input_version": row.input_version,
            "approved_by": {"user_id": principal.user_id, "display_name": principal.display_name},
            "approval_decision_id": decision_row.decision_id,
            "acknowledged_uncertainties": sorted(acknowledged),
            "authorization": "HUMAN_APPROVED_PLAN_ONLY",
            "real_orders_executed": False,
            "execution_integration": "none: no procurement, supplier, or logistics system is called",
        }
        now = utc_now()
        if active_plan is None:
            plan = ExecutionPlanRow(
                execution_plan_id=str(uuid4()), incident_id=incident.incident_id, strategy_id=row.strategy_id,
                plan_data=plan_data, created_at=now, status="AUTHORIZED", content_hash=row.content_hash,
                approval_decision_id=decision_row.decision_id,
            )
            self.session.add(plan)
        else:
            history = list((active_plan.plan_data or {}).get("history", []))
            history.append(jsonable_encoder({
                "strategy_id": active_plan.strategy_id, "status": active_plan.status,
                "content_hash": active_plan.content_hash,
                "revoked_at": active_plan.revoked_at, "revoked_reason": active_plan.revoked_reason,
            }))
            plan = active_plan
            plan.strategy_id = row.strategy_id
            plan.plan_data = {**plan_data, "history": history}
            plan.created_at = now
            plan.status = "AUTHORIZED"
            plan.content_hash = row.content_hash
            plan.approval_decision_id = decision_row.decision_id
            plan.revoked_at = None
            plan.revoked_reason = None
        row.approval_status = ApprovalStatus.APPROVED
        incident.status = IncidentStatus.APPROVED.value
        incident.updated_at = now
        self._complete_run(row.workflow_run_id)
        try:
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            raise DecisionConflictError("a concurrent decision was recorded first; reload and retry") from exc
        return self._result_for(decision_row, duplicate=False)

    def _reject(self, principal, incident, row, reason, idempotency_key) -> DecisionResult:
        if incident.status not in {IncidentStatus.WAITING_FOR_APPROVAL.value, IncidentStatus.APPROVED.value}:
            raise DecisionConflictError(f"incident status {incident.status} does not accept a rejection")
        decision_row = self._decision_row(principal, row, DecisionType.REJECT, reason, idempotency_key, [])
        self.session.add(decision_row)
        self.session.flush()
        now = utc_now()
        if row.approval_status == ApprovalStatus.APPROVED:
            plan = self.session.scalar(select(ExecutionPlanRow).where(ExecutionPlanRow.strategy_id == row.strategy_id))
            if plan is not None:
                plan.status = "REVOKED"
                plan.revoked_at = now
                plan.revoked_reason = f"rejected by {principal.display_name}: {reason}"
        row.approval_status = ApprovalStatus.REJECTED
        incident.status = IncidentStatus.REJECTED.value
        incident.updated_at = now
        self._complete_run(row.workflow_run_id)
        try:
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            raise DecisionConflictError("a concurrent decision was recorded first; reload and retry") from exc
        return self._result_for(decision_row, duplicate=False)

    # ---------------------------------------------------------------- helpers
    def _complete_run(self, workflow_run_id: str) -> None:
        run = self.session.get(WorkflowRunRow, workflow_run_id)
        if run is not None and run.status == "WAITING_FOR_REVIEW":
            run.status = "COMPLETED"
            run.completed_at = utc_now()

    @staticmethod
    def _decision_row(principal, row, decision, reason, idempotency_key, acknowledged) -> HumanDecisionRow:
        return HumanDecisionRow(
            incident_id=row.incident_id,
            strategy_id=row.strategy_id,
            decision=decision.value,
            decided_by=principal.display_name,
            decided_by_user_id=principal.user_id,
            decided_by_role=principal.role.value,
            reason=reason,
            decided_at=utc_now(),
            strategy_key=row.strategy_key,
            strategy_revision=row.revision,
            content_hash=row.content_hash,
            input_version=row.input_version,
            idempotency_key=idempotency_key,
            acknowledged_uncertainties=acknowledged,
            status="RECORDED",
        )

    def _result_for(self, decision_row: HumanDecisionRow, *, duplicate: bool) -> DecisionResult:
        incident = self.session.get(IncidentRow, decision_row.incident_id)
        strategy = self.session.get(RecoveryStrategyRow, decision_row.strategy_id)
        plan = self.session.scalar(select(ExecutionPlanRow).where(
            ExecutionPlanRow.incident_id == decision_row.incident_id,
            ExecutionPlanRow.strategy_id == decision_row.strategy_id,
            ExecutionPlanRow.status == "AUTHORIZED",
        ))
        return DecisionResult(
            decision_id=decision_row.decision_id,
            incident_status=incident.status if incident else "UNKNOWN",
            execution_plan_id=plan.execution_plan_id if plan else None,
            duplicate=duplicate,
            strategy_id=decision_row.strategy_id,
            revision=decision_row.strategy_revision,
            content_hash=decision_row.content_hash,
            approval_status=strategy.approval_status if strategy else "UNKNOWN",
        )
