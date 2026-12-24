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

export interface DemandCheck {
  flags: {
    order_number: string; quantity: number; same_as: string | null;
    label: string; reason: string; source: "llm" | "rules";
  }[];
  standard_quantity: number;
  adjusted_quantity: number;
  choice_required: boolean;
  only_adjusted?: boolean;
  chosen?: QuantityChoice;
}

export type QuantityChoice = "standard" | "adjusted";

export type SupplyChoice = "proposed" | "on_time" | "split";

export interface ForecastScenario {
  adjustments: {
    level: "low" | "medium" | "high"; percent: number; from: string; to: string;
    evidence: string; quote: string; rationale: string;
  }[];
  extra_units: number;
  quantities: Partial<Record<QuantityChoice, number>>;
  only_scenario?: boolean;
  included?: boolean;
}

export interface StockProjection {
  horizon_days: number;
  weekly_forecast: string;
  safety_stock: string;
  below_safety_from: string | null;
  stockout_from: string | null;
  recovers_on: string | null;
  bridge_quantity: string;
  trajectory: "none" | "temporary_bridge_gap" | "structural_deficit";
  weeks?: { start: string; receipts: string; orders: string; forecast: string; lowest: string; end: string }[];
}

export interface StockoutBrief {
  text: string;
  source: "llm" | "rules";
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
