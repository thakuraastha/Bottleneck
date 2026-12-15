from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.investigations import ProposedAllocation
from app.services.scenario_inputs import ScenarioAssumptions


class ErrorResponse(BaseModel):
    error: str
    detail: str


class EventIngestionResponse(BaseModel):
    event_id: str
    incident_id: str
    duplicate: bool
    incident_created: bool


class EmailIncidentRequest(BaseModel):
    message_id: str = Field(min_length=1, max_length=200)
    sender: str = Field(min_length=3, max_length=320)
    subject: str = Field(min_length=3, max_length=500)
    body: str = Field(min_length=10, max_length=20_000)
    received_at: datetime


class EmailIncidentResponse(EventIngestionResponse):
    event_type: str
    supplier_id: str | None
    component_id: str | None
    order_id: str | None
    evidence_id: str | None


class DecisionRequest(BaseModel):
    """Approval/rejection of one exact strategy revision.

    There is deliberately no reviewer-name field: the decision maker is the
    authenticated caller. Unknown fields (for example ``decided_by``) are rejected.
    """

    model_config = ConfigDict(extra="forbid")

    strategy_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)
    content_hash: str = Field(min_length=10, max_length=100)
    reason: str | None = Field(default=None, max_length=2000)
    acknowledged_uncertainties: list[str] = Field(default_factory=list, max_length=50)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)


class DecisionResponse(BaseModel):
    decision_id: int
    incident_status: str
    execution_plan_id: str | None
    duplicate: bool
    strategy_id: str
    revision: int | None
    content_hash: str | None
    approval_status: str


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime
    user: dict[str, Any]


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["agents", "deterministic"] = "agents"


class StrategyProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy_type: Literal["WAIT", "EXPEDITE", "PARTIAL_SWITCH", "FULL_SWITCH", "SPLIT_ORDER"]
    allocations: list[ProposedAllocation] = Field(min_length=1, max_length=20)
    rationale: str = Field(min_length=5, max_length=2000)
    assumptions: list[str] = Field(default_factory=list, max_length=20)


class AssumptionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assumptions: ScenarioAssumptions
    reason: str = Field(min_length=3, max_length=2000)
    revalidate: bool = True


class SensitivityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overrides: ScenarioAssumptions
    apply: bool = False
    reason: str | None = Field(default=None, max_length=2000)


class StatusResponse(BaseModel):
    incident_id: str
    status: str
    latest_workflow_status: str | None


class IncidentReportResponse(BaseModel):
    incident: dict[str, Any]
    risk_assessment: dict[str, Any] | None
    strategies: list[dict[str, Any]]
    decisions: list[dict[str, Any]]
    execution_plan: dict[str, Any] | None
    disclaimer: str


class CriterionEvidence(BaseModel):
    criterion: int
    title: str
    status: Literal["PASS", "READY", "NEEDS_ACTION"]
    implementation: str
    evidence: list[str]


class ComplianceResponse(BaseModel):
    project: str
    generated_at: datetime
    passed: int
    total: int
    criteria: list[CriterionEvidence]

