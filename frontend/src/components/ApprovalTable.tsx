import { useState, type ReactNode } from "react";
import type { Approval, QuantityChoice, StockoutBrief, StockProjection, SupplyChoice } from "../types";
import { Brief } from "./Brief";
import { ForecastEvidence, scenarioOf } from "./ForecastEvidence";
import { demandCheckOf, OrderCheck } from "./OrderCheck";
import { Projection } from "./Projection";
import { activePayload, costGuardOf, SupplyChoices } from "./SupplyChoices";

interface ApprovalTableProps {
  approvals: Approval[];
  confirmationPanel?: (approval: Approval) => ReactNode;
  onDecision: (
    approval: Approval, decision: "approved" | "rejected", quantity?: QuantityChoice, includeIncrease?: boolean,
    supply?: SupplyChoice,
  ) => void;
  onDispatch: (approval: Approval) => void;
  onReconcile: (approval: Approval) => void;
  onRecover: (approval: Approval) => void;
  attemptedIds: ReadonlySet<string>;
  busyId: string | null;
  replenishmentDispatch: boolean;
}

function lessonsOf(approval: Approval): { statement: string }[] {
  const lessons = approval.payload.policy_lessons;
  return Array.isArray(lessons) ? lessons : [];
}

export function ApprovalTable({ approvals, confirmationPanel, onDecision, onDispatch, onReconcile, onRecover, attemptedIds, busyId, replenishmentDispatch }: ApprovalTableProps) {
  const [choices, setChoices] = useState<Record<string, QuantityChoice>>({});
  const [increases, setIncreases] = useState<Record<string, boolean>>({});
  const [supplies, setSupplies] = useState<Record<string, SupplyChoice>>({});

  if (approvals.length === 0) {
    return <div className="empty-state">No proposals yet. Run the agent workflow to create one.</div>;
  }

  // The fixed test, or a proposal from Business Central data when sending those is enabled.
  const sendable = (approval: Approval) => approval.payload.sandbox_test === true ||
    (replenishmentDispatch && typeof approval.payload.planning_snapshot_id === "string");

  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr><th>Proposal</th><th>Status</th><th>Created</th><th>Decision</th></tr>
        </thead>
        <tbody>
          {approvals.map((approval) => {
            const check = demandCheckOf(approval);
            const scenario = scenarioOf(approval);
            const sourced = activePayload(approval, choices[approval.id], increases[approval.id] === true);
            const guard = costGuardOf(sourced);
            // A split picked for one quantity may not be offered for another.
            const supply = supplies[approval.id] === "split" && !guard?.split ? undefined : supplies[approval.id];
            const awaitingChoice = (check?.choice_required === true && !choices[approval.id])
              || (scenario?.only_scenario === true && !increases[approval.id])
              || (guard !== undefined && !supply);
            return (
            <tr key={approval.id}>
              <td>
                <strong>{approval.title}</strong>
                <Brief brief={approval.payload.brief as StockoutBrief | undefined} />
                <span className="table-summary">{approval.payload.sandbox_test === true
                  ? approval.summary.replace(
                    "This proposal cannot be dispatched.",
                    "Dispatch requires a separate sandbox enablement and target verification.",
                  )
                  : approval.summary}</span>
                {lessonsOf(approval).length > 0 && (
                  <span className="table-summary">
                    From past decisions: {lessonsOf(approval).map((lesson) => lesson.statement).join(" ")}
                  </span>
                )}
                <Projection projection={approval.payload.projection as StockProjection | undefined}
                  unit={String(approval.payload.unit_of_measure ?? "units")} />
                <SupplyChoices approval={approval} payload={sourced} choice={supply}
                  onChoose={(picked) => setSupplies((current) => ({ ...current, [approval.id]: picked }))} />
                {check && (
                  <OrderCheck approval={approval} check={check} choice={choices[approval.id]}
                    onChoose={(choice) => setChoices((current) => ({ ...current, [approval.id]: choice }))} />
                )}
                {scenario && (
                  <ForecastEvidence approval={approval} scenario={scenario} choice={choices[approval.id]}
                    included={increases[approval.id] === true}
                    onInclude={(included) => setIncreases((current) => ({ ...current, [approval.id]: included }))} />
                )}
                {approval.dispatch?.status === "created" && confirmationPanel?.(approval)}
              </td>
              <td>
                <span className={`status-pill ${approval.status}`}>{approval.status}</span>
                {approval.dispatch?.status === "created" && approval.dispatch.attempt?.erp_order_number && (
                  <div className="draft-confirmation">
                    <strong>Business Central draft confirmed: {approval.dispatch.attempt.erp_order_number}</strong>
                    <span>Recorded as a draft; not released or posted by InventarMind.</span>
                  </div>
                )}
                {approval.dispatch && (
                  <span className="table-summary">
                    PO handoff: {approval.dispatch.status}
                    {approval.dispatch.status === "held" && !attemptedIds.has(approval.id) && " (not sent to Business Central)"}
                    {approval.payload.sandbox_test === true && " — sandbox test; dispatch requires separate enablement and verification"}
                    {approval.dispatch.status === "in_progress" && " (in progress; check before retrying)"}
                    {approval.dispatch.status === "recovery_in_progress" && " (recovery in progress; do not retry)"}
                    {approval.dispatch.status === "needs_review" && " (manual reconciliation required)"}
                    {approval.dispatch.attempt?.erp_order_number && `: ${approval.dispatch.attempt.erp_order_number}`}
                  </span>
                )}
                {approval.dispatch?.reconciliations?.map((record) => (
                  <span className="table-summary" key={record.id}>
                    No-order reconciliation by {record.reconciled_by} on {new Date(record.reconciled_at).toLocaleString()}:
                    {" "}{record.evidence}
                  </span>
                ))}
                {approval.dispatch?.recovery && (
                  <span className="table-summary">
                    Draft recovery: {approval.dispatch.recovery.outcome} by {approval.dispatch.recovery.started_by}
                    {" "}on {new Date(approval.dispatch.recovery.started_at).toLocaleString()}
                  </span>
                )}
              </td>
              <td>{new Date(approval.created_at).toLocaleString()}</td>
              <td>
                {approval.status === "pending" ? (
                  <div className="actions">
                    <button className="button button-small" disabled={busyId !== null || awaitingChoice}
                      title={awaitingChoice ? "Make the choices above first" : undefined}
                      onClick={() => onDecision(
                        approval, "approved", choices[approval.id], increases[approval.id],
                        guard ? supply : undefined,
                      )}>Approve</button>
                    <button className="button button-small button-muted" disabled={busyId !== null} onClick={() => onDecision(approval, "rejected")}>Reject</button>
                  </div>
                ) : approval.status === "approved" && sendable(approval) &&
                  approval.dispatch?.status === "held" && !attemptedIds.has(approval.id) ? (
                    <button className="button button-small" disabled={busyId !== null} onClick={() => onDispatch(approval)}>
                      {approval.payload.sandbox_test === true
                        ? "Send test draft to Business Central"
                        : "Send draft to Business Central sandbox"}
                    </button>
                ) : approval.status === "approved" && sendable(approval) &&
                  approval.dispatch?.status === "needs_review" && approval.dispatch.attempt &&
                  approval.dispatch.attempt.outcome === "needs_review" &&
                  approval.dispatch.attempt.erp_order_id && !approval.dispatch.recovery ? (
                    <button className="button button-small button-muted" disabled={busyId !== null} onClick={() => onRecover(approval)}>
                      Complete existing sandbox draft
                    </button>
                ) : approval.status === "approved" && sendable(approval) &&
                  approval.dispatch?.status === "needs_review" && approval.dispatch.attempt &&
                  approval.dispatch.attempt.outcome === "needs_review" &&
                  !approval.dispatch.attempt.erp_order_id && !approval.dispatch.attempt.erp_order_number ? (
                    <button className="button button-small button-muted" disabled={busyId !== null} onClick={() => onReconcile(approval)}>
                      Reconcile no order found
                    </button>
                ) : attemptedIds.has(approval.id) && approval.dispatch?.status === "held" ? (
                  <span className="table-summary">Dispatch was attempted. Check the handoff and Business Central before any retry.</span>
                ) : <span className="muted">Recorded</span>}
              </td>
            </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
