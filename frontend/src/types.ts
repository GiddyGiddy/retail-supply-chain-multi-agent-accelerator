export interface PurchaseOrderDispatch {
  reference: string;
  status: string;
  approved_at: string;
  attempt: { started_at: string; outcome: string; erp_order_id: string | null; erp_order_number: string | null } | null;
  reconciliations: {
    id: string; started_by: string; started_at: string; outcome: string;
    erp_order_id: string | null; erp_order_number: string | null;
    reconciled_by: string; reconciled_at: string; evidence: string;
  }[];
  recovery: { erp_order_id: string; started_by: string; started_at: string; finished_at: string | null; outcome: string } | null;
}

export interface DispatchTarget {
  environment: string;
  company_id: string;
  replenishment_dispatch: boolean;
  vendor_confirmation?: boolean;
  policy_memory?: boolean;
}

export interface VendorConfirmationCheck {
  id: string;
  checked_by: string;
  checked_at: string;
  result: {
    verdict: "differs" | "check" | "matches";
    order_number: string;
    item_number: string;
    findings: {
      field: string;
      level: "differs" | "check" | "ok";
      message: string;
      ordered: string | null;
      confirmed: string | null;
      quote: string | null;
    }[];
  };
}

export interface Approval {
  id: string;
  title: string;
  summary: string;
  status: "pending" | "approved" | "rejected" | "superseded";
  payload: Record<string, unknown>;
  created_at: string;
  dispatch: PurchaseOrderDispatch | null;
  confirmation?: VendorConfirmationCheck | null;
}
