from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator


class AgentRunRequest(BaseModel):
    command: str = Field(default="", max_length=2000)


class QuestionRequest(BaseModel):
    question: str = Field(min_length=3, max_length=1000)


class QuestionRisk(BaseModel):
    level: Literal["low", "medium", "high"]
    title: str
    detail: str
    # Ids of the facts the risk rests on.
    sources: list[str]


class QuestionFact(BaseModel):
    id: str
    text: str


class QuestionResponse(BaseModel):
    status: Literal["answered", "clarify", "unavailable"]
    message: str
    item: str | None = None
    vendor: str | None = None
    snapshot_fetched_at: datetime | None = None
    risks: list[QuestionRisk] = Field(default_factory=list)
    facts: list[QuestionFact] = Field(default_factory=list)
    not_checked: list[str] = Field(default_factory=list)


class ApprovedExternalReport(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    observed_at: datetime
    expires_at: datetime
    text: str = Field(min_length=1, max_length=10000)
    approved_and_sanitized: Literal[True]
    # Items (and optionally a location) the report concerns; only tagged reports can raise a forecast.
    item_numbers: list[str] = Field(default_factory=list, max_length=50)
    location_code: str | None = Field(default=None, max_length=20)
    # Vendors whose deliveries the report concerns, and the way of shipping if only one is affected.
    vendor_numbers: list[str] = Field(default_factory=list, max_length=50)
    shipping_mode: str | None = Field(default=None, pattern=r"^[A-Za-z ]{1,20}$")


class ApprovalDecision(BaseModel):
    decision: Literal["approved", "rejected"]
    # Why a proposal was rejected; used for lessons when policy memory is on.
    notes: str | None = Field(default=None, max_length=1000)
    # Required when the order check flagged orders that change the quantity.
    quantity_choice: Literal["standard", "adjusted"] | None = None
    # Add the evidence-backed forecast increase to the approved quantity.
    include_forecast_increase: bool = False
    # Required when arriving in time costs far more than a cheaper late order.
    supply_choice: Literal["proposed", "on_time", "split"] | None = None


class PolicyLessonStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "retracted"]


class PolicyLessonResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    category: str
    item_number: str | None
    vendor_id: str | None
    statement: str
    evidence: list
    contrary: int
    status: str
    retracted_by: str | None = None
    updated_at: datetime

    @field_serializer("updated_at")
    def utc(self, value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class PolicyObservationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    approval_id: str
    status: str
    outcome: str
    proposed: dict
    changes: list | None = None
    notes: str | None = None
    root_cause: str | None = None
    created_at: datetime

    @field_serializer("created_at")
    def utc(self, value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class PolicyMemoryResponse(BaseModel):
    lessons: list[PolicyLessonResponse]
    observations: list[PolicyObservationResponse]


class PurchaseOrderDispatchAttemptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    started_at: datetime
    outcome: str
    erp_order_id: str | None
    erp_order_number: str | None

    @field_serializer("started_at")
    def serialize_started_at(self, value: datetime) -> str:
        if value.utcoffset() is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()


class PurchaseOrderReconciliationRequest(BaseModel):
    confirmed_no_order: Literal[True]
    attempt_started_at: datetime
    evidence: str = Field(min_length=20, max_length=2000)


class PurchaseOrderReconciliationResponse(PurchaseOrderDispatchAttemptResponse):
    id: str
    started_by: str
    reconciled_by: str
    reconciled_at: datetime
    evidence: str


class PurchaseOrderDraftRecoveryRequest(BaseModel):
    confirmed_exclusive_access: Literal[True]
    erp_order_id: str = Field(min_length=36, max_length=36)
    attempt_started_at: datetime


class PurchaseOrderDraftRecoveryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    erp_order_id: str
    started_by: str
    started_at: datetime
    finished_at: datetime | None
    outcome: str


class PurchaseOrderDispatchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    reference: str
    status: str
    approved_at: datetime
    attempt: PurchaseOrderDispatchAttemptResponse | None = None
    reconciliations: list[PurchaseOrderReconciliationResponse] = Field(default_factory=list)
    recovery: PurchaseOrderDraftRecoveryResponse | None = None


class PackingListRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str | None = Field(default=None, min_length=20, max_length=40000)
    # Base64 of a PDF of at most 5 MB.
    pdf_base64: str | None = Field(default=None, max_length=6_700_000)

    @model_validator(mode="after")
    def one_source(self) -> "PackingListRequest":
        if (self.text is None) == (self.pdf_base64 is None):
            raise ValueError("Provide either text or a PDF")
        return self


class PackingListDraft(BaseModel):
    csv: str
    document_number: str | None
    warnings: list[str]


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: Literal["wait", "transfer", "buy", "expedite"]
    version: str = Field(min_length=64, max_length=64)
    expedite_cost: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    expedite_arrival: date | None = None


class DecisionCardResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    item_number: str
    status: str
    content: dict
    version: str
    expires_at: datetime
    created_at: datetime
    choice: str | None = None
    decision: dict | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    approval_id: str | None = None

    @field_serializer("expires_at", "created_at", "decided_at")
    def utc(self, value: datetime | None) -> datetime | None:
        # SQLite drops the timezone; the values are stored as UTC.
        return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


class HygieneFindingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    title: str
    severity: int
    status: str
    evidence: dict
    candidates: list
    choice: str
    explanation: str | None = None
    source: str
    closed_by: str | None = None


class HygieneLastRun(BaseModel):
    started_at: datetime
    report: dict | None = None


class HygieneOverview(BaseModel):
    enabled: bool
    interval_hours: int
    last_run: HygieneLastRun | None
    findings: list[HygieneFindingResponse]


class HygieneApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str = Field(min_length=1, max_length=60)


class NegotiationExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    option: Literal["A", "B"]
    version: str = Field(min_length=64, max_length=64)
    # The approver's edited text; the drafted one is used when empty.
    email_body: str | None = Field(default=None, max_length=5000)


class NegotiationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    approval_id: str
    round: int
    status: str
    po_number: str
    sender: str
    vendor_email: str | None
    subject: str
    received_at: datetime
    body: str | None = None
    offer: dict | None = None
    simulation: dict | None = None
    options: list | None = None
    recommendation: dict | None = None
    version: str | None = None
    error: str | None = None
    executed_option: str | None = None
    executed_by: str | None = None
    executed_at: datetime | None = None
    execution: dict | None = None

    @field_serializer("received_at", "executed_at")
    def utc(self, value: datetime | None) -> datetime | None:
        return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


class NegotiationList(BaseModel):
    enabled: bool
    send_enabled: bool
    cases: list[NegotiationResponse]


class ExceptionDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    option: Literal["A", "B", "C"]
    version: str = Field(min_length=64, max_length=64)


class ExceptionCaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    item_number: str
    status: str
    trigger: dict
    facts: dict | None = None
    options: list | None = None
    analysis: dict | None = None
    version: str | None = None
    error: str | None = None
    expires_at: datetime
    created_at: datetime
    choice: str | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    approval_id: str | None = None

    @field_serializer("expires_at", "created_at", "decided_at")
    def utc(self, value: datetime | None) -> datetime | None:
        return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


class VendorConfirmationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=20, max_length=20000)


class VendorConfirmationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    checked_by: str
    checked_at: datetime
    result: dict


class ApprovalResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    summary: str
    status: str
    payload: dict
    created_at: datetime
    dispatch: PurchaseOrderDispatchResponse | None = None
    confirmation: VendorConfirmationResponse | None = None


class AgentFunction(BaseModel):
    name: str
    mode: Literal["llm", "deterministic", "deterministic_fallback", "off"]


class AgentInfo(BaseModel):
    id: str
    name: str
    responsibility: str
    functions: list[AgentFunction]


class AgentRunResponse(BaseModel):
    approval: ApprovalResponse | None = None
    created: bool = True
    message: str = ""
