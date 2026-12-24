import type { StockProjection } from "../types";

function summary(projection: StockProjection, unit: string) {
  if (projection.trajectory === "none") return "stock stays at or above safety stock.";
  const out = projection.stockout_from ? `, out of stock from ${projection.stockout_from}` : "";
  const shape = projection.trajectory === "temporary_bridge_gap"
    ? `A temporary gap: it recovers on ${projection.recovers_on}, so only the gap needs covering.`
    : "A structural shortfall: it does not recover, so more has to be ordered.";
  return `below safety stock from ${projection.below_safety_from}${out}; short by up to `
    + `${projection.bridge_quantity} ${unit}. ${shape}`;
}

export function Projection({ projection, unit }: { projection: StockProjection | undefined; unit: string }) {
  if (!projection?.trajectory) return null;
  return (
    <div className="projection">
      <p><strong>Projected stock: </strong>{summary(projection, unit)}</p>
      {projection.weeks && (
        <details>
          <summary>By week, over {projection.horizon_days} days</summary>
          <table className="table-compact">
            <thead>
              <tr><th>Week from</th><th>Receipts</th><th>Open orders</th><th>More forecast</th><th>Lowest</th><th>At end</th></tr>
            </thead>
            <tbody>
              {projection.weeks.map((week) => (
                <tr key={week.start}>
                  <td>{week.start}</td><td>{week.receipts}</td><td>{week.orders}</td>
                  <td>{week.forecast}</td><td>{week.lowest}</td><td>{week.end}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="muted">
            Forecast {projection.weekly_forecast} a week; safety stock {projection.safety_stock}. Open orders use up
            their week's forecast.
          </p>
        </details>
      )}
    </div>
  );
}
