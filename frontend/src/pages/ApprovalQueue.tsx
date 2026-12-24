import { useEffect, useRef, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";
import { ApprovalTable } from "../components/ApprovalTable";
import { NegotiationDesk } from "../components/NegotiationDesk";
import { VendorConfirmation } from "../components/VendorConfirmation";
import { useApprovals } from "../hooks/useApprovals";
import type { Approval, DispatchTarget, PurchaseOrderDispatch, QuantityChoice, SupplyChoice } from "../types";

const attemptedKey = "inventarmind-sandbox-dispatch-attempts";

function describeOrder(approval: Approval): string {
  const payload = approval.payload;
  if (payload.sandbox_test === true) {
    return "Vendor V00010, item 1000, 10 units at EUR 5.00 each (EUR 50.00 before tax).";
  }
  const money = (value: unknown) => `${payload.cost_currency} ${Number(value).toFixed(2)}`;
  return `Vendor ${payload.selected_vendor_id}, item ${payload.sku}, ${payload.reorder_quantity} ` +
    `${payload.unit_of_measure ?? "units"} at ${money(payload.unit_cost)} each ` +
    `(${money(payload.total_estimated_cost)} before tax).\n` +
    `Calculated ${new Date(approval.created_at).toLocaleString()}; check Business Central has not changed since.`;
}

function readAttempts(): Set<string> {
  const raw = sessionStorage.getItem(attemptedKey);
  if (!raw) return new Set();
  const parsed: unknown = JSON.parse(raw);
  if (!Array.isArray(parsed) || !parsed.every((item) => typeof item === "string")) {
    throw new Error("Saved dispatch safety state is invalid.");
  }
  return new Set(parsed);
}

interface ApprovalQueueProps {
  account: AccountInfo | null;
}

export function ApprovalQueue({ account }: ApprovalQueueProps) {
  const { approvals, error, loading, refresh } = useApprovals(account);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [notice, setNotice] = useState("");
  const [dispatchError, setDispatchError] = useState("");
  const [attemptedIds, setAttemptedIds] = useState<Set<string>>(() => {
    try {
      return readAttempts();
    } catch {
      return new Set();
    }
  });
  const dispatching = useRef(false);
  const [target, setTarget] = useState<DispatchTarget | null>(null);
  const sandboxName = target
    ? `${target.environment}, company ID: ${target.company_id}`
    : "the pinned Business Central sandbox";

  useEffect(() => {
    let active = true;
    setTarget(null);
    void apiRequest<DispatchTarget>("/api/sandbox/dispatch-target", account)
      .then((result) => { if (active) setTarget(result); })
      .catch(() => undefined);
    return () => { active = false; };
  }, [account]);

  async function decide(
    id: string, decision: "approved" | "rejected", quantity?: QuantityChoice, includeIncrease?: boolean,
    supply?: SupplyChoice,
  ) {
    let notes: string | null = "";
    if (decision === "rejected" && target?.policy_memory) {
      notes = window.prompt(
        "Why are you rejecting this? Optional; used as a lesson for later proposals and sent to the model service. " +
        "Do not include personal or sensitive information.",
      );
      if (notes === null) return;
    }
    setBusyId(id);
    setNotice("");
    try {
      await apiRequest(`/api/approvals/${id}/decision`, account, {
        method: "POST",
        body: JSON.stringify({
          decision, ...(notes.trim() && { notes: notes.trim() }), ...(quantity && { quantity_choice: quantity }),
          ...(includeIncrease && decision === "approved" && { include_forecast_increase: true }),
          ...(supply && decision === "approved" && { supply_choice: supply }),
        }),
      });
      setNotice(`Proposal ${decision}.`);
      await refresh();
    } catch (reason) {
      setNotice(reason instanceof Error ? reason.message : "Decision could not be saved.");
    } finally {
      setBusyId(null);
    }
  }

  async function dispatch(approval: Approval) {
    if (dispatching.current || busyId !== null || attemptedIds.has(approval.id)) return;
    if (!window.confirm(
      "Create a draft purchase order in the Business Central sandbox?\n\n" +
      `Sandbox: ${sandboxName}\n` +
      `${describeOrder(approval)}\n\n` +
      "This creates a draft only; it will not release or post the order.",
    )) return;
    dispatching.current = true;
    setBusyId(approval.id);
    setNotice("");
    setDispatchError("");
    try {
      const attempts = readAttempts();
      if (attempts.has(approval.id)) {
        throw new Error("This handoff was already attempted in this browser session; check its outcome before retrying.");
      }
      attempts.add(approval.id);
      sessionStorage.setItem(attemptedKey, JSON.stringify([...attempts]));
      setAttemptedIds(attempts);
    } catch (reason) {
      setDispatchError(reason instanceof Error ? reason.message : "Could not save dispatch safety state; no request was sent.");
      dispatching.current = false;
      setBusyId(null);
      return;
    }
    try {
      const result = await apiRequest<PurchaseOrderDispatch>(`/api/approvals/${approval.id}/dispatch`, account, {
        method: "POST",
      });
      if (result.status !== "created" || !result.attempt?.erp_order_number) {
        throw new Error("The dispatch response did not confirm a created draft.");
      }
      setNotice(`Business Central draft created: ${result.attempt.erp_order_number}`);
    } catch (reason) {
      const detail = reason instanceof Error ? reason.message : "The dispatch request failed.";
      setDispatchError(`${detail} Check the handoff and Business Central before retrying; the outcome may be uncertain.`);
    } finally {
      await refresh();
      dispatching.current = false;
      setBusyId(null);
    }
  }

  async function reconcile(approval: Approval) {
    if (busyId !== null || dispatching.current || !approval.dispatch?.attempt) return;
    const evidence = window.prompt(
      "Describe your Business Central checks, including the sandbox company, time and checks for incomplete headers and lines. " +
      "Do not include sensitive information. This record is visible to users who can view the approval queue.",
    );
    if (evidence === null) return;
    if (evidence.trim().length < 20) {
      setDispatchError("Please provide at least 20 characters describing the checks performed.");
      return;
    }
    if (!window.confirm(
      `Reference: ${approval.dispatch?.reference}\n` +
      `Attempt started: ${approval.dispatch?.attempt?.started_at}\n` +
      `Sandbox: ${sandboxName}.\n\n` +
      "Have you independently confirmed that no purchase order or incomplete header exists in this company?\n\n" +
      "This records your findings and makes the handoff eligible for a separate dispatch. It does not send an order.",
    )) return;
    setBusyId(approval.id);
    setNotice("");
    setDispatchError("");
    try {
      const result = await apiRequest<PurchaseOrderDispatch>(
        `/api/approvals/${approval.id}/reconcile-no-order`, account,
        { method: "POST", body: JSON.stringify({
          confirmed_no_order: true, evidence: evidence.trim(), attempt_started_at: approval.dispatch.attempt.started_at,
        }) },
      );
      if (result.status !== "held" || result.attempt !== null) {
        throw new Error("The reconciliation response did not confirm a held handoff.");
      }
      const attempts = readAttempts();
      attempts.delete(approval.id);
      sessionStorage.setItem(attemptedKey, JSON.stringify([...attempts]));
      setAttemptedIds(attempts);
      setNotice("Reconciliation recorded. No order was sent; a separate dispatch confirmation is required.");
    } catch (reason) {
      setDispatchError(`${reason instanceof Error ? reason.message : "Reconciliation failed."} Refresh and check the handoff before taking further action.`);
    } finally {
      await refresh();
      setBusyId(null);
    }
  }

  async function recover(approval: Approval) {
    const attempt = approval.dispatch?.attempt;
    if (busyId !== null || dispatching.current || !attempt?.erp_order_id) return;
    if (!window.confirm(
      `Complete existing sandbox draft ID ${attempt.erp_order_id}?\n` +
      `Reference: ${approval.dispatch?.reference}\n` +
      `Sandbox: ${sandboxName}.\n` +
      `Add: ${describeOrder(approval)}\nNo order will be released or posted.\n\n` +
      "Confirm no one else is editing this draft or its lines during recovery. " +
      "The API cannot lock Business Central against other users. Only one recovery attempt is allowed; " +
      "an uncertain result requires manual review, not a retry.",
    )) return;
    dispatching.current = true;
    setBusyId(approval.id);
    setNotice("");
    setDispatchError("");
    try {
      const result = await apiRequest<PurchaseOrderDispatch>(
        `/api/approvals/${approval.id}/recover-sandbox-draft`, account,
        { method: "POST", body: JSON.stringify({
          confirmed_exclusive_access: true, erp_order_id: attempt.erp_order_id,
          attempt_started_at: attempt.started_at,
        }) },
      );
      if (result.status !== "created" || !result.attempt?.erp_order_number || result.recovery?.outcome !== "created") {
        throw new Error("The response did not confirm the completed draft.");
      }
      setNotice(`Existing Business Central draft completed: ${result.attempt.erp_order_number}`);
    } catch (reason) {
      setDispatchError(`${reason instanceof Error ? reason.message : "Draft recovery failed."} Check Business Central and the handoff; do not retry.`);
    } finally {
      await refresh();
      dispatching.current = false;
      setBusyId(null);
    }
  }

  return (
    <main className="page">
      <div className="page-heading">
        <div>
          <p className="eyebrow">HUMAN IN THE LOOP</p>
          <h1>Approval queue</h1>
          <p className="muted">Review agent proposals before they can move downstream.</p>
        </div>
        <button className="button button-muted" disabled={busyId !== null} onClick={() => void refresh()}>Refresh</button>
      </div>
      <NegotiationDesk account={account} />
      <section className="card">
        <div className="section-heading">
          <h2>Replenishment proposals <span className="count">{approvals.filter((item) => item.status === "pending").length}</span></h2>
        </div>
        {notice && <p className="notice" role="status">{notice}</p>}
        {dispatchError && <p className="error" role="alert">{dispatchError}</p>}
        {(error || loading) && <p className={error ? "error" : "muted"}>{error || "Loading approvals..."}</p>}
        {!loading && !error && (
          <ApprovalTable approvals={approvals} busyId={busyId} attemptedIds={attemptedIds}
            replenishmentDispatch={target?.replenishment_dispatch === true}
            confirmationPanel={target?.vendor_confirmation
              ? (approval) => <VendorConfirmation approval={approval} account={account} onChecked={refresh} />
              : undefined}
            onDecision={(approval, decision, quantity, includeIncrease, supply) =>
              void decide(approval.id, decision, quantity, includeIncrease, supply)}
            onDispatch={(approval) => void dispatch(approval)}
            onReconcile={(approval) => void reconcile(approval)}
            onRecover={(approval) => void recover(approval)} />
        )}
      </section>
    </main>
  );
}
