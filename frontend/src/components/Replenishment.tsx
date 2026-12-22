import { useEffect, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";

interface ReplenishmentReport {
  status: "ok" | "unavailable";
  reason: string | null;
  snapshot_fetched_at?: string | null;
  results: {
    sku: string;
    outcome: "proposed" | "already_open" | "recently_rejected" | "no_order" | "skipped";
    quantity: number | null;
    message: string;
    source?: "planning_file" | "business_central";
    attention?: boolean;
  }[];
}

interface ReplenishmentStatus {
  scheduled: boolean;
  interval_hours: number;
  change_triggered?: boolean;
  last_run: {
    trigger?: "schedule" | "bc_change";
    status: string;
    finished_at: string | null;
    report: ReplenishmentReport | null;
  } | null;
}

function Results({ report }: { report: ReplenishmentReport }) {
  if (report.status === "unavailable") return <p className="error" role="status">{report.reason}</p>;
  if (report.results.length === 0) {
    return (
      <p className="muted">
        No planned items. In Business Central, give an item a vendor and a reorder point or safety stock.
      </p>
    );
  }
  return (
    <ul>
      {report.results.map((result) => (
        <li key={result.sku}>
          <strong>{result.sku}: {result.outcome.replaceAll("_", " ")}</strong>
          {result.quantity ? ` · ${result.quantity} units` : ""}
          {result.source === "business_central" ? " · from item card" : ""}
          <span className="muted"> · {result.message}</span>
        </li>
      ))}
    </ul>
  );
}

export function Replenishment({ account, onEvaluated }: { account: AccountInfo | null; onEvaluated: () => void }) {
  const [report, setReport] = useState<ReplenishmentReport | null>(null);
  const [schedule, setSchedule] = useState<ReplenishmentStatus | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    let active = true;
    setReport(null);
    setSchedule(null);
    setError("");
    // Users without the approver role get a 403; the card then just omits the schedule.
    void apiRequest<ReplenishmentStatus>("/api/replenishment/status", account)
      .then((result) => { if (active) setSchedule(result); })
      .catch(() => undefined);
    return () => { active = false; };
  }, [account]);

  async function evaluate() {
    setReport(null);
    setError("");
    setLoading(true);
    try {
      setReport(await apiRequest<ReplenishmentReport>("/api/replenishment/evaluate", account, { method: "POST" }));
      onEvaluated();
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "Could not evaluate replenishment.");
    } finally {
      setLoading(false);
    }
  }

  const lastRun = schedule?.last_run;

  return (
    <section className="card">
      <div className="section-heading">
        <div>
          <p className="eyebrow">BUSINESS CENTRAL REPLENISHMENT</p>
          <h2>Propose orders from live data</h2>
        </div>
        <button className="button button-muted" disabled={loading} onClick={() => void evaluate()}>
          {loading ? "Evaluating..." : "Evaluate replenishment"}
        </button>
      </div>
      <p className="muted">
        Approvers only. Uses the saved snapshot, item cards and your planning file. Proposals wait in the approval queue.
      </p>
      {error && <p className="error" role="status">{error}</p>}
      {report && <Results report={report} />}
      {schedule && (
        <p className="muted">
          {schedule.scheduled ? `Scheduled every ${schedule.interval_hours} hour(s).` : "Scheduled runs are off."}
          {schedule.change_triggered && " Also runs after Business Central changes."}
          {lastRun && ` Last automatic run${lastRun.trigger === "bc_change" ? " (after a change)" : ""}: ${lastRun.status}${
            lastRun.finished_at ? ` at ${new Date(lastRun.finished_at).toLocaleString()}` : ""}.`}
        </p>
      )}
      {lastRun?.report?.results.filter((result) => result.attention).map((result) => (
        <p className="error" role="status" key={result.sku}>{result.sku}: {result.message}</p>
      ))}
      {lastRun?.report && (
        <details>
          <summary>Last automatic results</summary>
          <Results report={lastRun.report} />
        </details>
      )}
    </section>
  );
}
