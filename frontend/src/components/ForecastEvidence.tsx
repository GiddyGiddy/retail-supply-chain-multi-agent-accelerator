import type { Approval, ForecastScenario, QuantityChoice } from "../types";

export function scenarioOf(approval: Approval): ForecastScenario | null {
  const scenario = approval.payload.scenario as ForecastScenario | undefined;
  return scenario && Array.isArray(scenario.adjustments) ? scenario : null;
}

interface ForecastEvidenceProps {
  approval: Approval;
  scenario: ForecastScenario;
  choice: QuantityChoice | undefined;
  included: boolean;
  onInclude: (included: boolean) => void;
}

export function ForecastEvidence({ approval, scenario, choice, included, onInclude }: ForecastEvidenceProps) {
  const unit = String(approval.payload.unit_of_measure ?? "units");
  const quantity = scenario.quantities[choice ?? "standard"];
  return (
    <div className="order-check">
      <strong>Forecast increase from outside evidence: {scenario.extra_units} {unit} more demand</strong>
      <ul>
        {scenario.adjustments.map((row) => (
          <li key={`${row.evidence}-${row.from}`}>
            +{row.percent}% from {row.from} to {row.to}: “{row.quote}” ({row.evidence}). {row.rationale}
          </li>
        ))}
      </ul>
      {scenario.only_scenario && <p>Nothing is needed on the sales forecast alone.</p>}
      {approval.status === "pending" && quantity !== undefined && (
        <label>
          <input type="checkbox" checked={included} onChange={(event) => onInclude(event.target.checked)} />
          Include the forecast increase: order {quantity} {unit}
        </label>
      )}
      {scenario.included !== undefined && (
        <p>Approved {scenario.included ? "with" : "without"} the forecast increase.</p>
      )}
    </div>
  );
}
