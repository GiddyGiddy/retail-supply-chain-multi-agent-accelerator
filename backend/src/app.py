import asyncio
import logging
import os
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload, sessionmaker

from agents.graph.registry import agent_catalog
from agents.graph.workflow import DEMO_INPUTS, run_agent_job, run_supply_chain_workflow
from agents.data_quality.manifest import ManifestSubmission
from agents.data_quality.packing_list import extraction_enabled, read_packing_list
from agents.data_quality.resolvers import ShipmentResolver
from agents.external_context.summarizer import summarize_approved_report
from agents.procurement_vendor.vendor_confirmation import confirmation_enabled, extract_confirmation
from src.allocation_sourcing.supply_options import split_orders
from src.data_quality.allocation_validation import latest_snapshot, validate_allocations
from src.auth import CurrentUser, get_current_user, require_approval_user
from src.bc_webhooks import (
    TOPIC as INVENTORY_TOPIC, WebhookRejected, change_event, client_state, subscription_loop, trigger_loop,
    webhooks_enabled,
)
from src.external_context.carrier_eta import carrier_eta_loop
from src.config.settings import settings
from src.orchestrator.decision_cards import decide, decision_card_loop, list_cards, refresh as refresh_cards
from src.orchestrator.questions import answer_question
from src.database import Base, SessionLocal, engine, get_db
from src.demand_inventory.delay_impact import DelayImpactReport, delay_impacts
from src.event_bus import event_bus
from src.integrations.graph_mail import GraphMailClient, MailConfig, MailError
from src.procurement_vendor.negotiation import (
    cases as negotiation_cases, dismiss as dismiss_negotiation, enabled as negotiation_enabled,
    execute as execute_negotiation, negotiation_loop, send_enabled as negotiation_send_enabled,
)
from src.orchestrator.exception_strategy import (
    decide as decide_exception, detect_delays, detect_demand_spikes, enabled as exception_strategy_enabled,
    exception_loop, list_cases, record_confirmation,
)
from src.external_context.collection import get_latest as latest_external_context, scheduler as external_context_scheduler
from src.data_quality.hygiene import (
    Sources as HygieneSources, apply_correction, dismiss as dismiss_finding, hygiene_loop,
    overview as hygiene_overview, run as run_hygiene, run_slot as run_hygiene_slot,
)
from src.integrations.business_central_reader import (
    BusinessCentralReadClient, BusinessCentralReadConfig, BusinessCentralReadConfigError,
    BusinessCentralReadError, DemandSnapshot, OpenPurchaseOrders,
)
from src.data_quality.manifests import (
    ManifestConfigError, ManifestConflict, ManifestNotFound, current_manifests, manifest_lines,
    manifest_scope_from_env, resolve_manifest, submit_manifest,
)
from src.models import (
    Approval, BusinessCentralOrderSnapshot, ExternalContextReport, PurchaseOrderDispatch, ReplenishmentRun,
    ShipmentManifestLine as ManifestLine, VendorConfirmationCheck, DecisionCard, ExceptionCase, PolicyLesson,
    NegotiationCase, HygieneFinding,
)
from src.open_proposals import find_open_proposal, lock_item_location
from src.planning import PlanningError, load_planning, planning_path
from src.policy_memory.lessons import (
    enabled as policy_memory_enabled, memory as policy_memory, policy_loop, record_rejection, relevant_lessons,
    watch_drafts,
)
from src.procurement_vendor.purchase_order_dispatch import (
    dispatch_held_order, live_sandbox_dispatch_enabled, reconcile_sandbox_order, recover_sandbox_draft,
)
from src.demand_inventory.replenishment import (
    ReplenishmentReport, evaluate, interval_hours, planned_skus, run_scheduled, run_trigger, run_triggered,
    schedule_enabled, scheduler as replenishment_scheduler,
)
from src.retention import purge_expired
from src.procurement_vendor.sandbox_proposal import build_sandbox_proposal, sandbox_proposals_enabled
from src.sandbox_target import (
    EXPECTED_COMPANY_ID, EXPECTED_ENVIRONMENT, SandboxVerificationError, SandboxVerifierCredentials,
    matches_sandbox_target, verify_sandbox_target,
)
from agents.tools.business_central import BusinessCentralClient, BusinessCentralConfig
from src.schemas import (
    AgentInfo, AgentRunRequest, AgentRunResponse, ApprovalDecision, ApprovalResponse, ApprovedExternalReport,
    PurchaseOrderDispatchResponse, PurchaseOrderReconciliationRequest, PurchaseOrderDraftRecoveryRequest,
    VendorConfirmationRequest, VendorConfirmationResponse, PackingListDraft, PackingListRequest,
    DecisionCardResponse, DecisionRequest, ExceptionCaseResponse, ExceptionDecisionRequest,
    PolicyLessonResponse, PolicyLessonStatus, PolicyMemoryResponse, NegotiationExecuteRequest, NegotiationList,
    NegotiationResponse, HygieneApplyRequest, HygieneFindingResponse, HygieneOverview, QuestionRequest,
    QuestionResponse,
)
from src.data_quality.packing_list import draft_manifest, pdf_text
from src.procurement_vendor.vendor_confirmation import compare, material_changes

logger = logging.getLogger(__name__)


class SyncedPurchaseOrders(OpenPurchaseOrders):
    snapshot_id: UUID


class ManifestLineView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    source_allocation_id: str
    po_number: str
    po_line_no: int
    item_sku: str
    allocated_qty: Decimal
    uom: str
    transport_mode: str
    carrier_code: str
    tracker_provider: str
    master_bol: str | None
    tracking_number: str | None
    container_number: str | None
    sscc: str | None
    status: str
    shipment_reference: str | None
    resolution_status: str
    resolution_reason: str | None
    resolved_at: datetime | None
    validation_reasons: list[str] | None
    validated_at: datetime | None
    bc_purchase_order_line_id: str | None


class ValidationSummary(BaseModel):
    snapshot_id: str | None
    snapshot_fetched_at: datetime | None
    manifests: int
    lines: int
    by_status: dict[str, int]
    by_reason: dict[str, int]


class ResolutionSummary(BaseModel):
    manifest_id: str
    revision: int
    lookups: int
    lines: int
    by_status: dict[str, int]
    by_reason: dict[str | None, int]


class ManifestSummary(BaseModel):
    id: str
    source_type: str
    source_name: str
    manifest_id: str
    revision: int
    status: str
    line_count: int
    received_at: datetime
    duplicate: bool = False


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    await event_bus.start()
    tasks = [
        asyncio.create_task(external_context_scheduler()),
        asyncio.create_task(replenishment_scheduler(_scheduled_replenishment)),
        asyncio.create_task(subscription_loop(SessionLocal)),
        asyncio.create_task(trigger_loop(_triggered_replenishment)),
        asyncio.create_task(carrier_eta_loop(SessionLocal)),
        asyncio.create_task(decision_card_loop(SessionLocal)),
        asyncio.create_task(exception_loop(SessionLocal, _sync_snapshot)),
        asyncio.create_task(policy_loop(SessionLocal, _verified_reader)),
        asyncio.create_task(negotiation_loop(
            SessionLocal, open_reader=_verified_reader, open_mail=_mail_client, refresh=_sync_snapshot,
        )),
        asyncio.create_task(hygiene_loop(SessionLocal, _hygiene_run)),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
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


def _with_demand(
    config: BusinessCentralReadConfig, result: OpenPurchaseOrders, extra_items: set[str] | None = None,
) -> OpenPurchaseOrders:
    """Add stock and demand for open PO and planned items; a failure here never hides the PO lines."""
    items = {line.item_number for order in result.orders for line in order.lines} | planned_skus()
    items |= extra_items or set()
    if not items and not config.planning_api:
        return result.model_copy(update={"demand": DemandSnapshot(items=[], sales_lines=[])})
    try:
        with BusinessCentralReadClient(config) as client:
            demand = client.read_demand(items)
    except BusinessCentralReadError as error:
        return result.model_copy(update={"demand_error": str(error)})
    return result.model_copy(update={"demand": demand})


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
    return _sync_snapshot(db)


def _sync_snapshot(db: Session, extra_items: set[str] | None = None) -> SyncedPurchaseOrders:
    config = BusinessCentralReadConfig.from_env()
    result = _with_demand(config, _read_sandbox_open_purchase_orders(config), extra_items)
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
    # Verification is tied to one snapshot, so a new one would otherwise silence delay impact.
    try:
        validate_allocations(db, manifest_scope_from_env())
    except (ManifestConfigError, SQLAlchemyError):
        db.rollback()
        logger.error("Could not revalidate shipment manifests against the new snapshot")
    # Every new snapshot can make older ones removable; after revalidation, so references are current.
    try:
        purge_expired(db)
    except SQLAlchemyError:
        db.rollback()
        logger.error("Could not delete expired snapshots")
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


@app.post("/api/shipment-manifests", response_model=ManifestSummary, status_code=201)
def submit_shipment_manifest(
    submission: ManifestSubmission,
    response: Response,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> ManifestSummary:
    try:
        scope = manifest_scope_from_env()
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    try:
        manifest, created = submit_manifest(db, scope, submission, user.subject)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ManifestConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except SQLAlchemyError as error:
        db.rollback()
        logger.error("Could not store the shipment manifest")
        raise HTTPException(status_code=503, detail="Could not store the manifest") from error
    if not created:
        response.status_code = 200
    return ManifestSummary(
        id=manifest.id, source_type=manifest.source_type, source_name=manifest.source_name,
        manifest_id=manifest.manifest_id, revision=manifest.revision, status=manifest.status,
        line_count=len(manifest.lines), received_at=manifest.received_at, duplicate=not created,
    )


@app.get("/api/shipment-manifests", response_model=list[ManifestSummary])
def list_shipment_manifests(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[ManifestSummary]:
    try:
        scope = manifest_scope_from_env()
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    try:
        rows = current_manifests(db, scope)
    except SQLAlchemyError as error:
        logger.error("Could not read shipment manifests")
        raise HTTPException(status_code=503, detail="Could not read manifests") from error
    return [
        ManifestSummary(
            id=manifest.id, source_type=manifest.source_type, source_name=manifest.source_name,
            manifest_id=manifest.manifest_id, revision=manifest.revision, status=manifest.status,
            line_count=count, received_at=manifest.received_at,
        )
        for manifest, count in rows
    ]


@app.post("/api/shipment-manifests/validate", response_model=ValidationSummary)
def validate_shipment_manifests(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Re-check all current manifest rows against the latest saved BC snapshot. No BC call is made."""
    try:
        return run_agent_job("data_quality", lambda: validate_allocations(db, manifest_scope_from_env()))
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except SQLAlchemyError as error:
        db.rollback()
        logger.error("Could not validate shipment manifests")
        raise HTTPException(status_code=503, detail="Could not validate manifests") from error


@app.get("/api/decision-cards", response_model=list[DecisionCardResponse])
def get_decision_cards(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[DecisionCard]:
    """Refresh the cards from saved data, then list them. No provider or Business Central call is made."""
    try:
        run_agent_job("orchestrator", lambda: refresh_cards(db, manifest_scope_from_env(), latest_external_context(db)))
        return list_cards(db)
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except SQLAlchemyError as error:
        db.rollback()
        logger.error("Could not refresh decision cards")
        raise HTTPException(status_code=503, detail="Could not load decision cards") from error


@app.post("/api/decision-cards/{card_id}/decision", response_model=DecisionCardResponse)
def decide_card(
    card_id: str,
    request: DecisionRequest,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> DecisionCard:
    try:
        return decide(
            db, card_id, request.choice, request.version, user.subject, scope=manifest_scope_from_env(),
            context=latest_external_context(db), expedite_cost=request.expedite_cost,
            expedite_arrival=request.expedite_arrival,
        )
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except SQLAlchemyError as error:
        db.rollback()
        logger.error("Could not save the decision")
        raise HTTPException(status_code=503, detail="Could not save the decision") from error


@app.get("/api/shipment-manifests/draft")
def packing_list_status(_: Annotated[CurrentUser, Depends(require_approval_user)]) -> dict[str, bool]:
    return {"enabled": extraction_enabled()}


@app.post("/api/shipment-manifests/draft", response_model=PackingListDraft)
def draft_from_packing_list(
    request: PackingListRequest,
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> PackingListDraft:
    """Draft manifest rows from a supplier document. Nothing is stored; a person submits the rows."""
    if not extraction_enabled():
        raise HTTPException(status_code=503, detail="Packing list reading is not enabled")
    try:
        text = request.text if request.pdf_base64 is None else pdf_text(request.pdf_base64)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        saved = latest_snapshot(db, manifest_scope_from_env())
        snapshot = None if saved is None else OpenPurchaseOrders.model_validate(saved.snapshot)
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ValidationError:
        snapshot = None
    try:
        document = run_agent_job("data_quality", lambda: read_packing_list(text))
    except (OpenAIError, ValueError) as error:
        logger.warning("Packing list extraction failed: %s", type(error).__name__)
        raise HTTPException(status_code=502, detail="The model request failed or returned unusable data") from error
    if not document.rows:
        raise HTTPException(status_code=422, detail="No goods rows were found in the document")
    draft, warnings = draft_manifest(document, snapshot)
    return PackingListDraft(csv=draft, document_number=document.document_number, warnings=warnings)


@app.get("/api/shipment-manifests/{manifest_pk}/lines", response_model=list[ManifestLineView])
def list_manifest_lines(
    manifest_pk: str,
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[ManifestLine]:
    try:
        return manifest_lines(db, manifest_scope_from_env(), manifest_pk)
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ManifestNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/api/shipment-manifests/{manifest_pk}/resolve", response_model=ResolutionSummary)
def resolve_shipment_manifest(
    manifest_pk: str,
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    try:
        scope = manifest_scope_from_env()
        with ShipmentResolver() as resolver:
            return run_agent_job("data_quality", lambda: resolve_manifest(db, scope, manifest_pk, resolver))
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ManifestNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ManifestConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except SQLAlchemyError as error:
        db.rollback()
        logger.error("Could not record shipment resolutions")
        raise HTTPException(status_code=503, detail="Could not record resolutions") from error


@app.get("/api/delay-impacts", response_model=DelayImpactReport)
def list_delay_impacts(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> DelayImpactReport:
    """Read saved BC, manifest and tracking data only; no provider or ERP call is made."""
    try:
        scope = manifest_scope_from_env()
        context = latest_external_context(db)
        report = run_agent_job("demand_inventory", lambda: delay_impacts(db, scope, context))
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except SQLAlchemyError as error:
        logger.error("Could not assess shipment delay impact")
        raise HTTPException(status_code=503, detail="Could not assess delay impact") from error
    if exception_strategy_enabled():
        try:
            detect_delays(db, scope, context, report=report)
        except SQLAlchemyError:
            db.rollback()
            logger.exception("Could not raise delay exceptions")
    return report


def _evaluate_replenishment(db: Session) -> ReplenishmentReport:
    planning = load_planning() if planning_path() else None
    if planning is None and not BusinessCentralReadConfig.from_env().planning_api:
        raise PlanningError("Set REPLENISHMENT_PLANNING_FILE or enable BC_PLANNING_API_ENABLED")
    return evaluate(db, manifest_scope_from_env(), planning, context=latest_external_context(db))


def _sync_and_evaluate(db: Session) -> ReplenishmentReport:
    _sync_snapshot(db)
    return _evaluate_replenishment(db)


def _sync_evaluate_and_check_spikes(db: Session) -> ReplenishmentReport:
    """For Business Central changes: replenish, then look for a demand spike since the previous snapshot."""
    previous = latest_snapshot(db, manifest_scope_from_env()) if exception_strategy_enabled() else None
    report = _sync_and_evaluate(db)
    if exception_strategy_enabled() and report.status == "ok":
        try:
            detect_demand_spikes(db, manifest_scope_from_env(), previous, latest_external_context(db))
        except (ManifestConfigError, SQLAlchemyError):
            db.rollback()
            logger.exception("Could not look for demand spikes")
    return report


def _scheduled_replenishment() -> None:
    run_agent_job("demand_inventory", lambda: run_scheduled(SessionLocal, _sync_and_evaluate))


def _triggered_replenishment() -> bool:
    return run_agent_job("demand_inventory", lambda: run_triggered(SessionLocal, _sync_evaluate_and_check_spikes))


MAX_WEBHOOK_BYTES = 1_000_000


@app.post("/api/bc-webhooks")
async def business_central_webhook(request: Request, validationToken: str | None = None) -> Response:
    """Receive Business Central change notifications. Authenticated by the shared client state.

    Business Central deletes a subscription after most error responses; 5xx makes it retry.
    """
    if not webhooks_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    if validationToken is not None:
        # The subscription handshake: the token has to be returned unchanged.
        if len(validationToken) > 2048:
            raise HTTPException(status_code=400, detail="Invalid validation token")
        return PlainTextResponse(validationToken, headers={"X-Content-Type-Options": "nosniff"})
    state = client_state()
    if not state:
        raise HTTPException(status_code=503, detail="Webhook client state is not configured")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413, detail="Notification is too large")
    try:
        event = change_event(bytes(body), state)
    except WebhookRejected as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    if event is not None and not await event_bus.publish(INVENTORY_TOPIC, event):
        raise HTTPException(status_code=503, detail="Event streaming is unavailable")
    return Response(status_code=200)


@app.post("/api/replenishment/evaluate", response_model=ReplenishmentReport)
def evaluate_replenishment(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> ReplenishmentReport:
    """Propose orders for planned items from the saved snapshot; no Business Central call is made."""
    try:
        return run_agent_job("demand_inventory", lambda: _evaluate_replenishment(db))
    except (ManifestConfigError, PlanningError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except SQLAlchemyError as error:
        db.rollback()
        logger.error("Could not evaluate replenishment")
        raise HTTPException(status_code=503, detail="Could not evaluate replenishment") from error


@app.get("/api/replenishment/status")
def replenishment_status(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    last = db.scalar(select(ReplenishmentRun).order_by(ReplenishmentRun.started_at.desc()).limit(1))
    return {
        "scheduled": schedule_enabled(),
        "interval_hours": interval_hours(),
        "change_triggered": webhooks_enabled(),
        "last_run": None if last is None else {
            "slot": last.slot, "trigger": run_trigger(last.slot), "status": last.status,
            "finished_at": last.finished_at, "report": last.report,
        },
    }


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
        result = run_agent_job("external_context", lambda: summarize_approved_report(report.text))
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except (OpenAIError, ValidationError, ValueError, IndexError):
        raise HTTPException(status_code=502, detail="Report summarization failed validation or the model request failed")
    saved = ExternalContextReport(
        source=report.source,
        observed_at=report.observed_at,
        expires_at=report.expires_at,
        approved_by=user.subject,
        result={
            **result.model_dump(), "item_numbers": report.item_numbers, "location_code": report.location_code,
            "vendor_numbers": report.vendor_numbers, "shipping_mode": report.shipping_mode,
        },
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
            selectinload(Approval.confirmations),
        )
        .order_by(Approval.created_at.desc())
    ).all())


def _approved_payload(
    payload: dict[str, Any], choice: str | None, include_increase: bool,
) -> dict[str, Any] | None:
    """The payload to approve after a person's choices, or None to keep it."""
    orders = _chosen_quantity(payload, choice)
    scenario = payload.get("scenario")
    if not scenario:
        if include_increase:
            raise HTTPException(status_code=422, detail="This proposal has no forecast increase to include")
        return orders
    selected = orders or payload
    record = {key: value for key, value in scenario.items() if key != "variants"}
    record["included"] = include_increase
    if scenario.get("only_scenario"):
        if not include_increase:
            raise HTTPException(
                status_code=422, detail="Nothing is needed without the forecast increase; include it or reject",
            )
        return {**selected, "scenario": record}
    if not include_increase:
        return {**selected, "scenario": record}
    orders_choice = "adjusted" if choice == "adjusted" and payload.get("demand_check") else "standard"
    variant = scenario.get("variants", {}).get(orders_choice)
    if not variant:
        raise HTTPException(status_code=422, detail="The forecast increase does not change this quantity")
    check = selected.get("demand_check")
    return {**variant, **({"demand_check": check} if check else {}), "scenario": record}


def _chosen_quantity(payload: dict[str, Any], choice: str | None) -> dict[str, Any] | None:
    """The payload to approve once a person has chosen between flagged quantities, or None to keep it."""
    check = payload.get("demand_check")
    if not check or not check.get("choice_required"):
        return None
    if choice is None:
        raise HTTPException(status_code=422, detail="Unusual orders were flagged: choose which quantity to approve")
    record = {**check, "chosen": choice}
    record.pop("adjusted", None)
    if check.get("only_adjusted"):
        if choice != "adjusted":
            raise HTTPException(status_code=422, detail="The standard quantity is zero; approve the adjusted one or reject")
        return {**payload, "demand_check": record}
    if choice == "standard":
        return {**payload, "demand_check": record}
    if not check.get("adjusted"):
        raise HTTPException(status_code=422, detail="Nothing is needed without the flagged orders; reject instead")
    return {**check["adjusted"], "demand_check": record}


def _chosen_supply(payload: dict[str, Any], choice: str | None) -> dict[str, Any] | None:
    """The payload to approve once a person has chosen between a cheaper late and an on-time order."""
    guard = (payload.get("sourcing_analysis") or {}).get("cost_guard")
    alternative = payload.get("supply_alternative")
    if not guard or not alternative:
        if choice:
            raise HTTPException(status_code=422, detail="This proposal has no supply choice")
        return None
    if choice is None:
        raise HTTPException(status_code=422, detail="Arriving in time costs far more: choose which order to approve")
    if choice == "split" and not guard.get("split"):
        raise HTTPException(status_code=422, detail="No split order is offered for this proposal")
    chosen = dict(payload)
    if choice == "on_time":
        kept = {key: payload[key] for key in ("demand_check", "scenario", "brief", "replaces_approval_id") if key in payload}
        chosen = {**alternative, **kept}
    chosen.pop("supply_alternative", None)
    chosen["sourcing_analysis"] = {**chosen["sourcing_analysis"], "cost_guard": {**guard, "chosen": choice}}
    return chosen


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
    chosen = None
    if decision.decision == "approved":
        chosen = _approved_payload(approval.payload, decision.quantity_choice, decision.include_forecast_increase)
        # The supply choice belongs to whichever quantity was chosen.
        chosen = _chosen_supply(chosen or approval.payload, decision.supply_choice) or chosen

    updated = db.execute(
        update(Approval)
        .where(Approval.id == approval_id, Approval.status == "pending")
        .values(status=decision.decision)
        .execution_options(synchronize_session=False)
    )
    if updated.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Approval was already decided")

    if chosen is not None:
        if decision.supply_choice == "split":
            chosen, rest = split_orders(approval.id, chosen)
            db.add(rest)
        approval.payload = chosen
    if decision.decision == "rejected":
        # Scheduled evaluation reads this so a rejection is not immediately re-proposed.
        approval.payload = {**approval.payload, "rejected_at": datetime.now(timezone.utc).isoformat()}
        if policy_memory_enabled():
            run_agent_job("policy_memory", lambda: record_rejection(db, approval, decision.notes, user.subject))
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
    dispatch = dispatch_held_order(db, approval_id, user.subject)
    if policy_memory_enabled() and dispatch.status == "created":
        # Capture the draft as Business Central created it, before anyone edits it.
        try:
            with _verified_reader() as client:
                watch_drafts(db, client.read_purchase_order, only=approval_id)
        except Exception as error:
            # The order was sent; a failure here must not look like an uncertain dispatch.
            db.rollback()
            logger.warning("The new draft is not watched yet; it is picked up later: %s", error)
        db.refresh(dispatch)
    return dispatch


@contextmanager
def _verified_reader():
    """A read-only Business Central client, once the target is verified to be the sandbox."""
    config = BusinessCentralReadConfig.from_env()
    config.validate()
    verify_sandbox_target(
        BusinessCentralConfig(
            tenant_id=config.tenant_id, client_id=config.client_id, client_secret=config.client_secret,
            company_id=config.company_id, environment=config.environment,
        ),
        SandboxVerifierCredentials.from_env(),
    )
    with BusinessCentralReadClient(config) as client:
        yield client


def _mail_client() -> GraphMailClient:
    return GraphMailClient(MailConfig.from_env())


def _draft_writer() -> BusinessCentralClient:
    """Changing a draft needs every sandbox sending switch, like sending one."""
    if not settings.auth_enabled:
        raise HTTPException(status_code=503, detail="Changing a draft order requires authentication")
    if not live_sandbox_dispatch_enabled():
        raise HTTPException(status_code=503, detail="Changing sandbox draft orders is disabled")
    try:
        config = BusinessCentralConfig.from_env()
        config.validate()
        verify_sandbox_target(config, SandboxVerifierCredentials.from_env())
    except (NotImplementedError, SandboxVerificationError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return BusinessCentralClient(config)


def _hygiene_run(db_factory=None) -> dict:
    """One watchdog pass, reading Business Central and AfterShip where they are configured."""
    factory = db_factory or SessionLocal
    config = BusinessCentralReadConfig.from_env()
    reading = True
    try:
        config.validate()
    except BusinessCentralReadConfigError:
        reading = False
    with ShipmentResolver() as resolver:
        if not reading:
            return run_hygiene(factory, HygieneSources(aftership_slugs=resolver.aftership_slugs))
        with _verified_reader() as client:
            return run_hygiene(factory, HygieneSources(
                draft_orders=client.list_draft_orders,
                item_units=client.item_units if config.planning_api else None,
                aftership_slugs=resolver.aftership_slugs,
            ), refresh=_sync_snapshot)


@app.get("/api/hygiene", response_model=HygieneOverview)
def get_hygiene(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    return hygiene_overview(db)


@app.post("/api/hygiene/run", response_model=HygieneOverview)
def run_hygiene_now(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Check now, without waiting for the schedule."""
    factory = sessionmaker(bind=db.get_bind(), expire_on_commit=False)
    now = datetime.now(timezone.utc)
    try:
        run_agent_job("data_quality", lambda: run_hygiene_slot(
            factory, lambda: _hygiene_run(factory), slot=f"M{now:%y%m%d%H%M%S}",
        ))
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    db.expire_all()
    return hygiene_overview(db)


@app.post("/api/hygiene/{finding_id}/dismiss", response_model=HygieneFindingResponse)
def dismiss_hygiene_finding(
    finding_id: str,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> HygieneFinding:
    return dismiss_finding(db, finding_id, user.subject)


@app.post("/api/hygiene/{finding_id}/apply", response_model=HygieneFindingResponse)
def apply_hygiene_correction(
    finding_id: str,
    request: HygieneApplyRequest,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> HygieneFinding:
    """Submit a proposed manifest correction as the next revision."""
    try:
        return apply_correction(
            db, finding_id, request.candidate_id, user.subject, scope=manifest_scope_from_env(),
            resolver=ShipmentResolver(),
        )
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/api/negotiations", response_model=NegotiationList)
def list_negotiations(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    return {
        "enabled": negotiation_enabled(), "send_enabled": negotiation_send_enabled(),
        "cases": negotiation_cases(db),
    }


@app.post("/api/negotiations/{case_id}/execute", response_model=NegotiationResponse)
def execute_negotiation_option(
    case_id: str,
    request: NegotiationExecuteRequest,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> NegotiationCase:
    """Apply the chosen counter to the draft order, then send it if sending is enabled."""
    if negotiation_send_enabled():
        try:
            MailConfig.from_env().validate()
        except MailError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
    return execute_negotiation(
        db, case_id, request.option, request.version, request.email_body, user.subject,
        open_writer=_draft_writer, open_mail=_mail_client,
    )


@app.post("/api/negotiations/{case_id}/dismiss", response_model=NegotiationResponse)
def dismiss_negotiation_case(
    case_id: str,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> NegotiationCase:
    return dismiss_negotiation(db, case_id, user.subject)


@app.get("/api/policy-lessons", response_model=PolicyMemoryResponse)
def get_policy_memory(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    return policy_memory(db)


@app.post("/api/policy-lessons/{lesson_id}/status", response_model=PolicyLessonResponse)
def set_policy_lesson_status(
    lesson_id: str,
    request: PolicyLessonStatus,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> PolicyLesson:
    """Retract a wrong lesson so agents no longer see it, or restore it."""
    lesson = db.get(PolicyLesson, lesson_id)
    if lesson is None:
        raise HTTPException(status_code=404, detail="Lesson not found")
    lesson.status = request.status
    lesson.retracted_by = user.subject if request.status == "retracted" else None
    lesson.updated_at = datetime.now(timezone.utc)
    db.commit()
    return lesson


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


@app.post("/api/approvals/{approval_id}/vendor-confirmation", response_model=VendorConfirmationResponse, status_code=201)
def check_vendor_confirmation(
    approval_id: str,
    request: VendorConfirmationRequest,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> VendorConfirmationCheck:
    """Compare a supplier's confirmation with the draft PO. Nothing is written to Business Central."""
    if not confirmation_enabled():
        raise HTTPException(status_code=503, detail="Vendor confirmation checks are not enabled")
    approval = db.get(Approval, approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    dispatch = approval.dispatch
    if dispatch is None or dispatch.status != "created" or not dispatch.attempt or not dispatch.attempt.erp_order_id:
        raise HTTPException(status_code=409, detail="This proposal has no draft purchase order in Business Central")
    payload = dispatch.approved_payload
    config = BusinessCentralReadConfig.from_env()
    try:
        config.validate()
        verify_sandbox_target(
            BusinessCentralConfig(
                tenant_id=config.tenant_id, client_id=config.client_id, client_secret=config.client_secret,
                company_id=config.company_id, environment=config.environment,
            ),
            SandboxVerifierCredentials.from_env(),
        )
        with BusinessCentralReadClient(config) as client:
            order = client.read_purchase_order(dispatch.attempt.erp_order_id)
    except (BusinessCentralReadConfigError, SandboxVerificationError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except BusinessCentralReadError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    try:
        extraction = run_agent_job("procurement_vendor", lambda: extract_confirmation(request.text, payload["sku"]))
    except (OpenAIError, ValueError) as error:
        logger.warning("Vendor confirmation extraction failed: %s", type(error).__name__)
        raise HTTPException(status_code=502, detail="The model request failed or returned unusable data") from error
    requested = (payload.get("po_draft") or {}).get("requested_delivery_date")
    currency = order.currency_code or os.getenv("BC_LOCAL_CURRENCY", "") or payload["cost_currency"]
    requested_date = date.fromisoformat(requested) if requested else None
    result = compare(order, extraction, sku=payload["sku"], currency=currency, requested_date=requested_date)
    check = VendorConfirmationCheck(approval_id=approval.id, checked_by=user.subject, result=result)
    db.add(check)
    db.commit()
    db.refresh(check)
    if exception_strategy_enabled():
        changes = material_changes(
            order, extraction, result, sku=payload["sku"], currency=currency, requested_date=requested_date,
        )
        try:
            record_confirmation(db, approval.id, payload["sku"], payload.get("selected_vendor_id"), changes)
        except SQLAlchemyError:
            # The check itself is saved; only the trade-off analysis is missing.
            db.rollback()
            logger.exception("Could not raise a vendor confirmation exception")
            db.refresh(check)
    return check


@app.get("/api/exceptions", response_model=list[ExceptionCaseResponse])
def get_exceptions(
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> list[ExceptionCase]:
    return list_cases(db)


@app.post("/api/exceptions/{case_id}/decision", response_model=ExceptionCaseResponse)
def decide_exception_case(
    case_id: str,
    request: ExceptionDecisionRequest,
    user: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> ExceptionCase:
    try:
        return decide_exception(
            db, manifest_scope_from_env(), case_id, request.option, request.version, user.subject,
            context=latest_external_context(db),
        )
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except SQLAlchemyError as error:
        db.rollback()
        logger.error("Could not save the exception decision")
        raise HTTPException(status_code=503, detail="Could not save the decision") from error


@app.get("/api/sandbox/proposals/status")
def sandbox_proposal_status(_: Annotated[CurrentUser, Depends(get_current_user)]) -> dict[str, bool]:
    return {"enabled": sandbox_proposals_enabled()}


@app.get("/api/sandbox/dispatch-target")
def sandbox_dispatch_target(_: Annotated[CurrentUser, Depends(get_current_user)]) -> dict:
    """The only sandbox the app may write to, and whether replenishment proposals can be sent there."""
    config = BusinessCentralConfig.from_env()
    return {
        "environment": EXPECTED_ENVIRONMENT,
        "company_id": EXPECTED_COMPANY_ID,
        "replenishment_dispatch": live_sandbox_dispatch_enabled()
        and matches_sandbox_target(config.tenant_id, config.environment, config.company_id),
        "vendor_confirmation": confirmation_enabled(),
        "policy_memory": policy_memory_enabled(),
    }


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


@app.post("/api/agents/questions", response_model=QuestionResponse)
def ask_supervisor(
    request: QuestionRequest,
    _: Annotated[CurrentUser, Depends(require_approval_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Read saved data and answer; nothing is created, changed or ordered."""
    try:
        scope = manifest_scope_from_env()
        return run_agent_job("orchestrator", lambda: answer_question(
            db, scope, request.question.strip(), latest_external_context(db),
        ))
    except ManifestConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.post("/api/agents/runs", response_model=AgentRunResponse, status_code=status.HTTP_201_CREATED)
def run_agent(
    response: Response,
    _: Annotated[CurrentUser, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    request: AgentRunRequest | None = None,
) -> AgentRunResponse:
    proposal = run_supply_chain_workflow(
        request.command.strip() if request else None,
        external_context=latest_external_context(db),
        lessons=relevant_lessons(
            db, DEMO_INPUTS["sku"], [vendor["vendor_id"] for vendor in DEMO_INPUTS["vendor_options"]],
        ),
    )
    if not proposal["requires_human_approval"]:
        response.status_code = status.HTTP_200_OK
        return AgentRunResponse(created=False, message=proposal["summary"])
    if proposal.get("status") != "needs_human_review" and (proposal.get("reorder_quantity") or 0) > 0:
        sku, warehouse_id = proposal["sku"], proposal.get("warehouse_id", "")
        lock_item_location(db, sku, warehouse_id)
        existing = find_open_proposal(db, sku, warehouse_id)
        if existing is not None:
            response.status_code = status.HTTP_200_OK
            return AgentRunResponse(
                approval=existing,
                created=False,
                message=(
                    f"A proposal for {sku} at {warehouse_id} is already open ({existing.status}); "
                    "no new one was created."
                ),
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
