import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from openai import OpenAIError
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from agents.graph.registry import agent_catalog
from agents.graph.workflow import run_supply_chain_workflow
from agents.external_context.summarizer import summarize_approved_report
from src.auth import CurrentUser, get_current_user, require_approval_user
from src.config.settings import settings
from src.database import Base, engine, get_db
from src.event_bus import event_bus
from src.external_context import get_latest as latest_external_context, scheduler as external_context_scheduler
from src.integrations.business_central_reader import (
    BusinessCentralReadClient, BusinessCentralReadConfig, BusinessCentralReadConfigError,
    BusinessCentralReadError, OpenPurchaseOrders,
)
from src.models import Approval, BusinessCentralOrderSnapshot, ExternalContextReport, PurchaseOrderDispatch
from src.purchase_order_dispatch import dispatch_held_order, reconcile_sandbox_order, recover_sandbox_draft
from src.sandbox_proposal import build_sandbox_proposal, sandbox_proposals_enabled
from src.sandbox_target import SandboxVerificationError, SandboxVerifierCredentials, verify_sandbox_target
from agents.tools.business_central import BusinessCentralConfig
from src.schemas import (
    AgentInfo, AgentRunRequest, AgentRunResponse, ApprovalDecision, ApprovalResponse, ApprovedExternalReport,
    PurchaseOrderDispatchResponse, PurchaseOrderReconciliationRequest, PurchaseOrderDraftRecoveryRequest,
)

logger = logging.getLogger(__name__)


class SyncedPurchaseOrders(OpenPurchaseOrders):
    snapshot_id: UUID


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    await event_bus.start()
    context_task = asyncio.create_task(external_context_scheduler())
    try:
        yield
    finally:
        context_task.cancel()
        with suppress(asyncio.CancelledError):
            await context_task
        await event_bus.stop()


app = FastAPI(title="InventarMind API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/agents", response_model=list[AgentInfo])
def list_agents(_: Annotated[CurrentUser, Depends(get_current_user)]) -> list[dict]:
    return agent_catalog()


@app.get("/api/external-context")
def external_context(
    _: Annotated[CurrentUser, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    return latest_external_context(db)


def _read_sandbox_open_purchase_orders(config: BusinessCentralReadConfig) -> OpenPurchaseOrders:
    try:
        config.validate()
        verify_sandbox_target(
            BusinessCentralConfig(
                tenant_id=config.tenant_id,
                client_id=config.client_id,
                client_secret=config.client_secret,
                company_id=config.company_id,
                environment=config.environment,
            ),
            SandboxVerifierCredentials.from_env(),
        )
        with BusinessCentralReadClient(config) as client:
            return client.list_open_item_orders()
    except (BusinessCentralReadConfigError, SandboxVerificationError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except BusinessCentralReadError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@app.get("/api/sandbox/open-purchase-orders", response_model=OpenPurchaseOrders)
def list_sandbox_open_purchase_orders(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
) -> OpenPurchaseOrders:
    return _read_sandbox_open_purchase_orders(BusinessCentralReadConfig.from_env())


@app.post("/api/sandbox/purchase-order-snapshots", response_model=SyncedPurchaseOrders, status_code=201)
def sync_sandbox_purchase_orders(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SyncedPurchaseOrders:
    config = BusinessCentralReadConfig.from_env()
    result = _read_sandbox_open_purchase_orders(config)
    snapshot = BusinessCentralOrderSnapshot(
        tenant_id=str(UUID(config.tenant_id)), environment=config.environment,
        company_id=str(result.company_id), fetched_at=result.fetched_at,
        snapshot=result.model_dump(mode="json"),
    )
    try:
        db.add(snapshot)
        db.flush()
        response = SyncedPurchaseOrders(**result.model_dump(), snapshot_id=UUID(snapshot.id))
        db.commit()
    except SQLAlchemyError as error:
        db.rollback()
        logger.error("Could not persist Business Central purchase order snapshot")
        raise HTTPException(status_code=503, detail="Could not persist purchase order snapshot") from error
    return response


@app.get("/api/sandbox/purchase-order-snapshots/latest", response_model=SyncedPurchaseOrders)
def latest_sandbox_purchase_orders(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> SyncedPurchaseOrders:
    config = BusinessCentralReadConfig.from_env()
    try:
        config.validate()
    except BusinessCentralReadConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    try:
        snapshot = db.scalar(
            select(BusinessCentralOrderSnapshot)
            .where(
                BusinessCentralOrderSnapshot.tenant_id == str(UUID(config.tenant_id)),
                BusinessCentralOrderSnapshot.environment == config.environment,
                BusinessCentralOrderSnapshot.company_id == str(UUID(config.company_id)),
            )
            .order_by(BusinessCentralOrderSnapshot.fetched_at.desc(), BusinessCentralOrderSnapshot.id.desc())
            .limit(1)
        )
    except SQLAlchemyError as error:
        logger.error("Could not retrieve Business Central purchase order snapshot")
        raise HTTPException(status_code=503, detail="Could not retrieve purchase order snapshot") from error
    if snapshot is None:
        raise HTTPException(status_code=404, detail="No purchase order snapshot is available")
    if not isinstance(snapshot.snapshot, dict):
        logger.error("Stored Business Central purchase order snapshot is invalid")
        raise HTTPException(status_code=503, detail="Stored purchase order snapshot is invalid")
    try:
        return SyncedPurchaseOrders.model_validate({**snapshot.snapshot, "snapshot_id": snapshot.id})
    except ValidationError as error:
        logger.error("Stored Business Central purchase order snapshot is invalid")
        raise HTTPException(status_code=503, detail="Stored purchase order snapshot is invalid") from error


@app.post("/api/external-context/reports", status_code=status.HTTP_201_CREATED)
def summarize_external_report(
    report: ApprovedExternalReport,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    if report.observed_at.utcoffset() is None or report.expires_at.utcoffset() is None:
        raise HTTPException(status_code=422, detail="Report timestamps must include a timezone")
    if report.expires_at <= report.observed_at:
        raise HTTPException(status_code=422, detail="Report expiry must follow its observation time")
    try:
        result = summarize_approved_report(report.text)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except (OpenAIError, ValidationError, ValueError, IndexError):
        raise HTTPException(status_code=502, detail="Report summarization failed validation or the model request failed")
    saved = ExternalContextReport(
        source=report.source,
        observed_at=report.observed_at,
        expires_at=report.expires_at,
        approved_by=user.subject,
        result=result.model_dump(),
    )
    db.add(saved)
    db.commit()
    db.refresh(saved)
    return {
        "id": saved.id, "source": saved.source, "observed_at": saved.observed_at,
        "fetched_at": saved.created_at, "forecast_for": None, "confidence": None,
        "expires_at": saved.expires_at, "advisory_only": True, **saved.result,
    }


@app.get("/api/approvals", response_model=list[ApprovalResponse])
def list_approvals(
    _: Annotated[CurrentUser, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[Approval]:
    return list(db.scalars(
        select(Approval).options(
            selectinload(Approval.dispatch).selectinload(PurchaseOrderDispatch.attempt),
            selectinload(Approval.dispatch).selectinload(PurchaseOrderDispatch.reconciliations),
            selectinload(Approval.dispatch).selectinload(PurchaseOrderDispatch.recovery),
        )
        .order_by(Approval.created_at.desc())
    ).all())


@app.post("/api/approvals/{approval_id}/decision", response_model=ApprovalResponse)
async def decide_approval(
    approval_id: str,
    decision: ApprovalDecision,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> Approval:
    approval = db.get(Approval, approval_id)
    if approval is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found")
    if approval.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Approval was already decided")

    updated = db.execute(
        update(Approval)
        .where(Approval.id == approval_id, Approval.status == "pending")
        .values(status=decision.decision)
        .execution_options(synchronize_session=False)
    )
    if updated.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Approval was already decided")

    if decision.decision == "approved" and approval.payload.get("sourcing_strategy") == "VENDOR_PO":
        db.add(PurchaseOrderDispatch(
            approval_id=approval.id,
            reference=f"IM-{approval.id}",
            status="held",
            approved_by=user.subject,
            approved_payload=approval.payload,
        ))
    db.commit()
    db.refresh(approval)
    await event_bus.publish(
        "approval-decisions",
        {"approval_id": approval.id, "decision": approval.status},
    )
    return approval


@app.post("/api/approvals/{approval_id}/dispatch", response_model=PurchaseOrderDispatchResponse)
def dispatch_approval(
    approval_id: str,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> PurchaseOrderDispatch:
    return dispatch_held_order(db, approval_id, user.subject)


@app.post("/api/approvals/{approval_id}/reconcile-no-order", response_model=PurchaseOrderDispatchResponse)
def reconcile_approval(
    approval_id: str,
    request: PurchaseOrderReconciliationRequest,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> PurchaseOrderDispatch:
    return reconcile_sandbox_order(db, approval_id, user.subject, request.evidence, request.attempt_started_at)


@app.post("/api/approvals/{approval_id}/recover-sandbox-draft", response_model=PurchaseOrderDispatchResponse)
def recover_approval(
    approval_id: str,
    request: PurchaseOrderDraftRecoveryRequest,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> PurchaseOrderDispatch:
    return recover_sandbox_draft(db, approval_id, user.subject, request.erp_order_id, request.attempt_started_at)


@app.get("/api/sandbox/proposals/status")
def sandbox_proposal_status(_: Annotated[CurrentUser, Depends(get_current_user)]) -> dict[str, bool]:
    return {"enabled": sandbox_proposals_enabled()}


@app.post("/api/sandbox/verify-target")
def verify_target(_: Annotated[CurrentUser, Depends(require_approval_user)]) -> dict[str, str]:
    if not settings.auth_enabled:
        raise HTTPException(status_code=503, detail="Sandbox verification requires authentication")
    try:
        verify_sandbox_target(BusinessCentralConfig.from_env(), SandboxVerifierCredentials.from_env())
    except SandboxVerificationError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return {"status": "verified", "scope": "environment type and configured target"}


@app.post("/api/sandbox/proposals", response_model=AgentRunResponse, status_code=status.HTTP_201_CREATED)
def create_sandbox_proposal(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> AgentRunResponse:
    if not sandbox_proposals_enabled():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sandbox proposals are disabled")
    proposal = build_sandbox_proposal()
    approval = Approval(title=proposal["title"], summary=proposal["summary"], status="pending", payload=proposal)
    db.add(approval)
    db.commit()
    db.refresh(approval)
    return AgentRunResponse(approval=approval)


@app.post("/api/agents/runs", response_model=AgentRunResponse, status_code=status.HTTP_201_CREATED)
def run_agent(
    _: Annotated[CurrentUser, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    request: AgentRunRequest | None = None,
) -> AgentRunResponse:
    proposal = run_supply_chain_workflow(
        request.command.strip() if request else None,
        external_context=latest_external_context(db),
    )
    approval = Approval(
        title=proposal["title"],
        summary=proposal["summary"],
        status="pending",
        payload=proposal,
    )
    db.add(approval)
    db.commit()
    db.refresh(approval)
    return AgentRunResponse(approval=approval)
