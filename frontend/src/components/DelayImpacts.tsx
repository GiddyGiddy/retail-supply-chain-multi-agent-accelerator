import { useEffect, useRef, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";
import type { StockProjection } from "../types";
import { Projection } from "./Projection";

interface DelayImpactReport {
  status: "ok" | "unavailable";
  reason: string | null;
  snapshot_fetched_at: string | null;
  inbound_buffer_days: number;
  items: {
    item_number: string;
    unit: string;
    on_hand: string;
    at_risk: boolean;
    first_short_date: string | null;
    delay_short_quantity: string;
    already_short_quantity: string;
    covered_again_on: string | null;
    late_lines: {
      po_number: string; po_line_no: number; quantity: string; expected_date: string; revised_date: string;
      carrier_eta: string; shipment_provider: string; shipment_reference: string;
      source_name: string; manifest_id: string; revision: number;
    }[];
    affected_sales: { order_number: string; line_no: number; due_date: string; short_quantity: string }[];
    local_shortages?: LocalShortage[];
    warnings: string[];
    projection?: StockProjection;
  }[];
  skipped: { po_number: string; po_line_no: number; item_number: string; reason: string }[];
  locations_error?: string | null;
  caveats: string[];
}

interface LocalShortage {
  location_code: string;
  short_quantity: string;
  first_short_date: string;
  uncovered_quantity: string;
  suggestions: {
    from_location: string; quantity: string; transit_days: number | null; arrives: string | null; in_time: boolean | null;
  }[];
}

function Transfers({ shortage, unit }: { shortage: LocalShortage; unit: string }) {
  return (
    <div>
      <p>
        <strong>
          {shortage.location_code} is short {shortage.short_quantity} {unit} from {shortage.first_short_date}
          {" "}because of the delay.
        </strong>
      </p>
      <ul>
        {shortage.suggestions.map((suggestion) => (
          <li key={suggestion.from_location}>
            Consider a transfer of {suggestion.quantity} {unit} from {suggestion.from_location}
            {suggestion.arrives === null
              ? " (no transit time set in Business Central; check it arrives in time)"
              : `: ${suggestion.transit_days} day(s), arrives ${suggestion.arrives}${suggestion.in_time ? "" : ", too late for the first order"}`}
          </li>
        ))}
        {shortage.uncovered_quantity !== "0" && (
          <li>{shortage.uncovered_quantity} {unit} cannot be covered from spare stock at another location.</li>
        )}
      </ul>
    </div>
  );
}

export function DelayImpacts({ account }: { account: AccountInfo | null }) {
  const [report, setReport] = useState<DelayImpactReport | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const currentRequest = useRef<AbortController | null>(null);

  useEffect(() => {
    setReport(null);
    setError("");
    setLoading(false);
    return () => currentRequest.current?.abort();
  }, [account]);

  async function load() {
    const request = new AbortController();
    currentRequest.current = request;
    setReport(null);
    setError("");
    setLoading(true);
    try {
      const result = await apiRequest<DelayImpactReport>("/api/delay-impacts", account, { signal: request.signal });
      if (!request.signal.aborted) setReport(result);
    } catch (reason: unknown) {
      if (!request.signal.aborted) {
        setError(reason instanceof Error ? reason.message : "Could not check delay impact.");
      }
    } finally {
      if (!request.signal.aborted) setLoading(false);
    }
  }

  const atRisk = report?.items.filter((item) => item.at_risk).length ?? 0;
  const local = report?.items.reduce((sum, item) => sum + (item.local_shortages?.length ?? 0), 0) ?? 0;

  return (
    <section className="card">
      <div className="section-heading">
        <div>
          <p className="eyebrow">SHIPMENT DELAY IMPACT · READ ONLY</p>
          <h2>Which orders will a late shipment leave short?</h2>
        </div>
        <button className="button button-muted" disabled={loading} onClick={() => void load()}>
          {loading ? "Checking..." : "Check delay impact"}
        </button>
      </div>
      <p className="muted">
        Approvers only. Uses the saved Business Central snapshot, verified <a href="/manifests">manifests</a> and
        current tracking.
      </p>
      {error && <p className="error" role="status">{error}</p>}
      {report?.status === "unavailable" && <p className="error" role="status">{report.reason}</p>}
      {report?.status === "ok" && (
        <>
          <p role="status">
            <strong>{atRisk}</strong> item(s) newly short because of a delay.
            {local > 0 && ` ${local} location shortage(s).`}
            {report.skipped.length > 0 && ` ${report.skipped.length} manifest line(s) could not be assessed.`}
          </p>
          {report.locations_error && (
            <p className="error">Stock by location could not be read: {report.locations_error}</p>
          )}
          {report.items.map((item) => (
            <article key={item.item_number}>
              <h3>{item.item_number}: {item.at_risk
                ? `short ${item.delay_short_quantity} ${item.unit} from ${item.first_short_date}`
                : item.local_shortages?.length
                  ? "enough stock company-wide, but short at a location"
                  : "late, but no extra shortfall"}</h3>
              <p className="muted">
                Company-wide stock {item.on_hand} {item.unit}
                {item.at_risk && ` · ${item.covered_again_on ? `covered again ${item.covered_again_on}` : "no open receipt covers it"}`}
                {item.already_short_quantity !== "0" && ` · ${item.already_short_quantity} ${item.unit} short even without the delay`}
              </p>
              {item.affected_sales.length > 0 && (
                <ul>{item.affected_sales.map((sale) => (
                  <li key={`${sale.order_number}-${sale.line_no}`}>
                    {sale.order_number} line {sale.line_no}, due {sale.due_date}: {sale.short_quantity} {item.unit} short
                  </li>
                ))}</ul>
              )}
              <Projection projection={item.projection} unit={item.unit} />
              {item.local_shortages?.map((shortage) => (
                <Transfers key={shortage.location_code} shortage={shortage} unit={item.unit} />
              ))}
              <ul>{item.late_lines.map((line, index) => (
                <li key={index} className="muted">
                  {line.po_number} line {line.po_line_no}: {line.quantity} {item.unit} expected {line.expected_date},
                  now {line.revised_date} (carrier {line.carrier_eta}, {line.shipment_provider} {line.shipment_reference};
                  manifest {line.source_name}/{line.manifest_id} rev {line.revision})
                </li>
              ))}</ul>
              {item.warnings.map((warning) => <p className="muted" key={warning}>{warning}</p>)}
            </article>
          ))}
          {report.skipped.length > 0 && (
            <details>
              <summary>Lines not assessed</summary>
              <ul>{report.skipped.map((line, index) => (
                <li key={index}>{line.po_number} line {line.po_line_no} ({line.item_number}): {line.reason.replaceAll("_", " ")}</li>
              ))}</ul>
            </details>
          )}
          <p className="muted">
            Snapshot {report.snapshot_fetched_at && new Date(report.snapshot_fetched_at).toLocaleString()}; ocean
            arrivals include {report.inbound_buffer_days} inbound day(s).
          </p>
          {report.caveats.map((caveat) => <p className="muted" key={caveat}>{caveat}</p>)}
        </>
      )}
    </section>
  );
}
