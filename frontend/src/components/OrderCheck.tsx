import type { Approval, DemandCheck, QuantityChoice } from "../types";

export function demandCheckOf(approval: Approval): DemandCheck | null {
  const check = approval.payload.demand_check as DemandCheck | undefined;
  return check && Array.isArray(check.flags) ? check : null;
}

interface OrderCheckProps {
  approval: Approval;
  check: DemandCheck;
  choice: QuantityChoice | undefined;
  onChoose: (choice: QuantityChoice) => void;
}

export function OrderCheck({ approval, check, choice, onChoose }: OrderCheckProps) {
  const unit = String(approval.payload.unit_of_measure ?? "units");
  const option = (value: QuantityChoice, label: string) => (
    <label>
      <input type="radio" name={`quantity-${approval.id}`} checked={choice === value} onChange={() => onChoose(value)} />
      {label}
    </label>
  );
  return (
    <div className="order-check">
      <strong>Unusual sales orders</strong>
      <ul>
        {check.flags.map((flag) => (
          <li key={flag.order_number}>
            {flag.order_number} ({flag.quantity} {unit}): {flag.label}, {flag.source === "llm" ? "per the agent" : "per the rules"}.
            {" "}{flag.reason}
          </li>
        ))}
      </ul>
      {check.only_adjusted && <p>Counting all orders as entered, nothing needs ordering.</p>}
      {approval.status === "pending" && check.choice_required && (
        <fieldset>
          <legend>Quantity to approve</legend>
          {!check.only_adjusted && option("standard", `All orders as entered: ${check.standard_quantity} ${unit}`)}
          {check.adjusted_quantity > 0
            ? option("adjusted", `Adjusted for these orders: ${check.adjusted_quantity} ${unit}`)
            : <p className="muted">Without these orders nothing is needed; reject if they are mistakes.</p>}
        </fieldset>
      )}
      {check.chosen && (
        <p>Approved on {check.chosen === "adjusted" ? "the adjusted quantity" : "all orders as entered"}.</p>
      )}
    </div>
  );
}
