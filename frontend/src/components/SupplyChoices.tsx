import type { Approval } from "../types";

interface SourcingAnalysis {
  needed_by?: string;
  as_of?: string;
  ranking?: {
    strategy: "VENDOR_PO" | "INTERNAL_TRANSFER"; source_id: string; quantity: number; total_cost: number;
    lead_time_days: number; arrives?: string | null; days_late?: number | null; shipping_mode?: string | null;
  }[];
}

export function SupplyChoices({ approval }: { approval: Approval }) {
  const analysis = approval.payload.sourcing_analysis as SourcingAnalysis | undefined;
  const ranking = analysis?.ranking ?? [];
  // A single undated choice says nothing the summary does not.
  if (ranking.length === 0 || (ranking.length === 1 && !analysis?.needed_by)) return null;
  const unit = String(approval.payload.unit_of_measure ?? "units");
  const currency = String(approval.payload.cost_currency ?? "USD");
  return (
    <div className="order-check">
      <strong>Supply choices{analysis?.needed_by && `: stock runs out on ${analysis.needed_by}`}</strong>
      <ol>
        {ranking.map((choice, index) => (
          <li key={index}>
            {choice.quantity} {unit} from {choice.strategy === "VENDOR_PO" ? "vendor" : "location"} {choice.source_id}
            {choice.shipping_mode && ` by ${choice.shipping_mode}`},
            {" "}{currency} {choice.total_cost.toFixed(2)},{" "}
            {choice.arrives
              ? `arrives ${choice.arrives}${choice.days_late ? `, ${choice.days_late} day(s) too late` : ", in time"}`
              : `${choice.lead_time_days} day(s) lead time`}
            {index === 0 && " (proposed)"}
          </li>
        ))}
      </ol>
      <p className="muted">
        Totals include delivery cost.{analysis?.as_of && ` Arrival dates assume an order placed on ${analysis.as_of}.`}
      </p>
    </div>
  );
}
