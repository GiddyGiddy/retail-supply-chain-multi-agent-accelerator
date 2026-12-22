import { useEffect, useRef, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";

interface PurchaseOrderLine {
  id: string;
  sequence: number | null;
  item_number: string;
  location_id: string | null;
  item_variant_id: string | null;
  unit_of_measure: string | null;
  quantity: string;
  received_quantity: string;
  expected_receipt_date: string | null;
}

interface OpenPurchaseOrders {
  company_id: string;
  fetched_at: string;
  orders: { id: string; number: string; status: string; lines: PurchaseOrderLine[] }[];
  demand_error: string | null;
}

function displayId(value: string | null): string {
  return value && value !== "00000000-0000-0000-0000-000000000000" ? value : "Not specified";
}

export function SandboxPurchaseOrders({ account }: { account: AccountInfo | null }) {
  const [data, setData] = useState<OpenPurchaseOrders | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const currentRequest = useRef<AbortController | null>(null);

  useEffect(() => {
    setData(null);
    setError("");
    setLoading(false);
    return () => {
      currentRequest.current?.abort();
      currentRequest.current = null;
    };
  }, [account]);

  async function load() {
    const request = new AbortController();
    currentRequest.current = request;
    setData(null);
    setError("");
    setLoading(true);
    try {
      const result = await apiRequest<OpenPurchaseOrders>(
        "/api/sandbox/purchase-order-snapshots", account, { method: "POST", signal: request.signal },
      );
      if (!request.signal.aborted) setData(result);
    } catch (reason: unknown) {
      if (!request.signal.aborted) {
        setError(reason instanceof Error ? reason.message : "Could not load sandbox purchase orders.");
      }
    } finally {
      if (!request.signal.aborted) setLoading(false);
      if (currentRequest.current === request) currentRequest.current = null;
    }
  }

  return (
    <section className="card">
      <div className="section-heading">
        <div>
          <p className="eyebrow">BUSINESS CENTRAL · READ ONLY</p>
          <h2>Sandbox purchase orders</h2>
        </div>
        <button className="button button-muted" disabled={loading} onClick={() => void load()}>
          {loading ? "Loading..." : "Load open PO lines"}
        </button>
      </div>
      <p className="muted">
        Approvers only. Shows item lines on open, not fully received orders; no shipment or external risk is inferred.
      </p>
      {error && <p className="error" role="status">{error}</p>}
      {data && (
        <>
          <p className="muted">Company {data.company_id} · retrieved {new Date(data.fetched_at).toLocaleString()}</p>
          {data.demand_error && (
            <p className="error" role="status">Stock and sales were not read, so delay impact is unavailable: {data.demand_error}</p>
          )}
          {data.orders.length === 0 ? (
            <p className="muted">No open, not fully received orders with item lines were returned.</p>
          ) : (
            <div className="table-wrap">
              <table>
                <thead>
                  <tr><th>PO</th><th>Item / variant</th><th>Location ID</th><th>Ordered / received</th><th>Expected receipt</th></tr>
                </thead>
                <tbody>
                  {data.orders.flatMap((order) => order.lines.map((line) => (
                    <tr key={`${order.id}-${line.id}`}>
                      <td><strong>{order.number}</strong><span className="table-summary">{order.status} · line {line.sequence ?? "unknown"}</span></td>
                      <td>{line.item_number}<span className="table-summary">Variant: {displayId(line.item_variant_id)}</span></td>
                      <td>{displayId(line.location_id)}</td>
                      <td>{line.quantity} / {line.received_quantity} {line.unit_of_measure ?? ""}</td>
                      <td>{line.expected_receipt_date ?? "Not specified"}</td>
                    </tr>
                  )))}
                </tbody>
              </table>
            </div>
          )}
          <p className="muted">Saved results are read over multiple requests and are not an atomic snapshot.</p>
        </>
      )}
    </section>
  );
}
