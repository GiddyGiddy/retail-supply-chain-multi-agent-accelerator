import type { Approval, QuantityChoice, SupplyChoice } from "../types";

interface Impact {
  late_units?: number;
  late_value?: number | null;
  late_orders?: { order_number: string }[];
}

interface Candidate extends Impact {
  strategy: "VENDOR_PO" | "INTERNAL_TRANSFER"; source_id: string; quantity: number; total_cost: number;
  lead_time_days: number; arrives?: string | null; days_late?: number | null; shipping_mode?: string | null;
  surplus_units?: number; risk_days?: number; risk?: { quote: string } | null;
}

interface Split extends Impact {
  first: Candidate;
  rest: Candidate;
  total_cost: number;
}

interface SourcingAnalysis {
  needed_by?: string;
  as_of?: string;
  ranking?: Candidate[];
  cost_guard?: {
    on_time: Candidate; limit: number; chosen?: SupplyChoice; split?: Split;
    advice?: { recommended: SupplyChoice; reason: string };
  };
}

type Payload = Record<string, unknown>;

/** The proposal the chosen quantity would approve; the backend applies the same rule. */
export function activePayload(approval: Approval, quantity: QuantityChoice | undefined, increase: boolean): Payload {
  const check = approval.payload.demand_check as { adjusted?: Payload; only_adjusted?: boolean } | undefined;
  const scenario = approval.payload.scenario as { variants?: Partial<Record<QuantityChoice, Payload>> } | undefined;
  const variant = increase ? scenario?.variants?.[quantity === "adjusted" && check ? "adjusted" : "standard"] : undefined;
  if (variant) return variant;
  return quantity === "adjusted" && check?.adjusted && !check.only_adjusted ? check.adjusted : approval.payload;
}

export function costGuardOf(payload: Payload) {
  return (payload.sourcing_analysis as SourcingAnalysis | undefined)?.cost_guard;
}

function impact(choice: Impact, currency: string): string {
  if (choice.late_orders === undefined) return "";
  if (choice.late_orders.length === 0) return ", no sales order late";
  const value = choice.late_value == null ? "" : ` (${currency} ${choice.late_value.toFixed(2)} of sales)`;
  return `, late: ${choice.late_orders.map((order) => order.order_number).join(", ")}${value}`;
}

function describe(choice: Candidate, unit: string, currency: string): string {
  const source = `${choice.strategy === "VENDOR_PO" ? "vendor" : "location"} ${choice.source_id}`;
  const mode = choice.shipping_mode ? ` by ${choice.shipping_mode}` : "";
  const surplus = choice.surplus_units ? ` (${choice.surplus_units} more than needed)` : "";
  const arrival = choice.arrives
    ? `arrives ${choice.arrives}${choice.days_late ? `, ${choice.days_late} day(s) too late` : ", in time"}`
    : `${choice.lead_time_days} day(s) lead time`;
  const risk = choice.risk_days ? `, includes ${choice.risk_days} day(s) of risk: “${choice.risk?.quote}”` : "";
  return `${choice.quantity} ${unit}${surplus} from ${source}${mode}, ${currency} ${choice.total_cost.toFixed(2)}, `
    + `${arrival}${risk}${impact(choice, currency)}`;
}

interface SupplyChoicesProps {
  approval: Approval;
  payload: Payload;
  choice: SupplyChoice | undefined;
  onChoose: (choice: SupplyChoice) => void;
}

export function SupplyChoices({ approval, payload, choice, onChoose }: SupplyChoicesProps) {
  const analysis = payload.sourcing_analysis as SourcingAnalysis | undefined;
  const ranking = analysis?.ranking ?? [];
  // A single undated choice says nothing the summary does not.
  if (ranking.length === 0 || (ranking.length === 1 && !analysis?.needed_by)) return null;
  const unit = String(payload.unit_of_measure ?? "units");
  const currency = String(payload.cost_currency ?? "USD");
  const guard = analysis?.cost_guard;
  const names: Record<SupplyChoice, string> = { proposed: "the cheaper order", on_time: "the order in time", split: "the split" };
  const option = (value: SupplyChoice, label: string) => (
    <label>
      <input type="radio" name={`supply-${approval.id}`} checked={choice === value} onChange={() => onChoose(value)} />
      {label}
    </label>
  );
  return (
    <div className="order-check">
      <strong>Supply choices{analysis?.needed_by && `: stock runs out on ${analysis.needed_by}`}</strong>
      <ol>
        {ranking.map((candidate, index) => (
          <li key={index}>{describe(candidate, unit, currency)}{index === 0 && " (proposed)"}</li>
        ))}
      </ol>
      {guard && approval.status === "pending" && (
        <fieldset>
          <legend>Arriving in time costs more than {guard.limit} times as much. Which order?</legend>
          {option("proposed", `Cheaper but late: ${describe(ranking[0], unit, currency)}`)}
          {option("on_time", `In time: ${describe(guard.on_time, unit, currency)}`)}
          {guard.split && option("split",
            `Split, ${currency} ${guard.split.total_cost.toFixed(2)}: ${describe(guard.split.first, unit, currency)}; `
            + `then ${describe(guard.split.rest, unit, currency)}. Together${impact(guard.split, currency)}. `
            + "The second order is approved separately.")}
          {guard.advice && <p>Agent recommends {names[guard.advice.recommended]}: {guard.advice.reason}</p>}
        </fieldset>
      )}
      {guard?.chosen && <p>Approved {names[guard.chosen]}.</p>}
      <p className="muted">
        Totals include delivery cost.{analysis?.as_of && ` Arrival dates assume an order placed on ${analysis.as_of}.`}
      </p>
    </div>
  );
}
