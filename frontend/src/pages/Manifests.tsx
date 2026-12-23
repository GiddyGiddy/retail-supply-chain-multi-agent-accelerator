import { useCallback, useEffect, useState, type FormEvent } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";
import { PackingList } from "../components/PackingList";

interface Manifest {
  id: string;
  source_type: string;
  source_name: string;
  manifest_id: string;
  revision: number;
  status: "active" | "cancelled";
  line_count: number;
  received_at: string;
  duplicate?: boolean;
}

interface ManifestLine {
  id: string;
  source_allocation_id: string;
  po_number: string;
  po_line_no: number;
  item_sku: string;
  allocated_qty: string;
  uom: string;
  master_bol: string | null;
  tracking_number: string | null;
  container_number: string | null;
  sscc: string | null;
  tracker_provider: string;
  status: "verified" | "unverified";
  shipment_reference: string | null;
  resolution_status: string;
  resolution_reason: string | null;
  validation_reasons: string[] | null;
}

interface Validation {
  snapshot_id: string | null;
  lines: number;
  by_status: Record<string, number>;
}

const CSV_EXAMPLE =
  "allocation_id,po_number,po_line_no,item_sku,allocated_qty,uom,transport_mode,carrier_scac," +
  "master_bol_or_tracking,container_or_sscc,tracker_provider\n" +
  "A-1,106001,10000,1000,300,PCS,OCEAN,MAEU,MAEU987654321,MSKU1234567,TERMINAL49";

const REASON_HINTS: Record<string, string> = {
  shipment_unresolved: "no tracked shipment found yet",
  resolution_stale: "shipment lookup is too old; resolve again",
  bc_snapshot_unavailable_or_stale: "load open PO lines on the dashboard first",
  po_line_not_found: "no such open PO line in Business Central",
  item_mismatch: "item differs from the PO line",
  unit_unknown: "the PO line has no unit",
  unit_mismatch: "unit differs from the PO line",
  over_allocated: "manifests claim more than was ordered",
  line_fully_received: "the PO line is already received",
  bc_quantity_invalid: "Business Central quantity is unreadable",
  manifest_not_current: "replaced or cancelled",
  revalidation_required: "not validated since the last lookup",
};

const SUCCESS_REASONS = new Set(["exact_match", "provider_identity"]);

const EMPTY_FORM = { sourceType: "supplier_asn", sourceName: "", manifestId: "", revision: "1", content: "" };

function quantity(value: string): string {
  return value.includes(".") ? value.replace(/\.?0+$/, "") : value;
}

function words(value: string): string {
  return value.replaceAll("_", " ");
}

function summarize(result: Validation): string {
  const verified = result.by_status.verified ?? 0;
  const note = result.snapshot_id ? "" : " There is no Business Central snapshot yet.";
  return `${verified} of ${result.lines} current line(s) verified.${note}`;
}

export function Manifests({ account }: { account: AccountInfo | null }) {
  const [manifests, setManifests] = useState<Manifest[]>([]);
  const [selected, setSelected] = useState<Manifest | null>(null);
  const [lines, setLines] = useState<ManifestLine[]>([]);
  const [form, setForm] = useState(EMPTY_FORM);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  const load = useCallback(
    async () => setManifests(await apiRequest<Manifest[]>("/api/shipment-manifests", account)),
    [account],
  );

  useEffect(() => {
    setSelected(null);
    setError("");
    void load().catch((reason: unknown) => {
      setManifests([]);
      setError(reason instanceof Error ? reason.message : "Could not load manifests.");
    });
  }, [load]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await action();
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "The request failed.");
    } finally {
      setBusy(false);
    }
  }

  async function open(manifest: Manifest) {
    setSelected(manifest);
    setLines([]);
    setLines(await apiRequest<ManifestLine[]>(`/api/shipment-manifests/${manifest.id}/lines`, account));
  }

  function post<T>(path: string, body?: unknown) {
    return apiRequest<T>(path, account, { method: "POST", body: body ? JSON.stringify(body) : undefined });
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void run(async () => {
      const base = {
        source_type: form.sourceType,
        source_name: form.sourceName.trim(),
        revision: Number(form.revision),
      };
      const manifestId = form.manifestId.trim() || undefined;
      let body: object = { ...base, manifest_id: manifestId, csv: form.content };
      if (form.content.trim().startsWith("{")) {
        let document: unknown;
        try {
          document = JSON.parse(form.content);
        } catch {
          throw new Error("The JSON document could not be parsed.");
        }
        body = { ...base, manifest_id: manifestId, manifest: document };
      }
      const saved = await post<Manifest>("/api/shipment-manifests", body);
      setForm(EMPTY_FORM);
      setNotice(saved.duplicate
        ? "This revision is already stored; nothing changed."
        : `Stored ${saved.manifest_id} revision ${saved.revision}. Resolve and validate it next.`);
      await load();
      await open(saved);
    });
  }

  async function resolveAndValidate(targets: Manifest[]) {
    const failures: string[] = [];
    for (const manifest of targets) {
      try {
        await post(`/api/shipment-manifests/${manifest.id}/resolve`);
      } catch (reason: unknown) {
        failures.push(`${manifest.manifest_id}: ${reason instanceof Error ? reason.message : "lookup failed"}`);
      }
    }
    const result = await post<Validation>("/api/shipment-manifests/validate");
    setNotice(summarize(result));
    if (failures.length) setError(failures.join(" · "));
    if (selected || targets.length === 1) await open(targets.length === 1 ? targets[0] : selected!);
  }

  function cancel(manifest: Manifest) {
    if (!window.confirm(
      `Cancel manifest ${manifest.manifest_id} from ${manifest.source_name}? A cancelled manifest cannot be revised.`,
    )) return;
    void run(async () => {
      await post("/api/shipment-manifests", {
        source_type: manifest.source_type,
        source_name: manifest.source_name,
        manifest_id: manifest.manifest_id,
        revision: manifest.revision + 1,
        status: "cancelled",
      });
      setSelected(null);
      setNotice(`Cancelled ${manifest.manifest_id}.`);
      await load();
    });
  }

  function revise(manifest: Manifest) {
    setForm({
      sourceType: manifest.source_type,
      sourceName: manifest.source_name,
      manifestId: manifest.manifest_id,
      revision: String(manifest.revision + 1),
      content: "",
    });
    setError("");
    setNotice("Add the complete new revision below. It replaces the earlier one.");
  }

  const active = manifests.filter((manifest) => manifest.status === "active");
  const isJson = form.content.trim().startsWith("{");

  return (
    <main className="page">
      <div className="page-heading">
        <div>
          <p className="eyebrow">SHIPMENT MANIFESTS</p>
          <h1>What is on which shipment?</h1>
          <p className="muted">
            Approvers only. A row is the sender's claim until it matches Business Central and one tracked shipment.
          </p>
        </div>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="notice" role="status">{notice}</p>}

      <PackingList account={account} onDraft={(draft) => setForm((current) => ({
        ...current, content: draft.csv, manifestId: current.manifestId || (draft.document_number ?? ""),
      }))} />

      <section className="card">
        <p className="eyebrow">ADD OR REVISE</p>
        <h2>Submit a manifest</h2>
        <form className="manifest-form" onSubmit={submit}>
          <div className="form-grid">
            <label>Source type
              <select value={form.sourceType} onChange={(event) => setForm({ ...form, sourceType: event.target.value })}>
                <option value="supplier_asn">Supplier ASN</option>
                <option value="forwarder">Forwarder</option>
                <option value="three_pl">3PL</option>
              </select>
            </label>
            <label>Source name
              <input required maxLength={100} value={form.sourceName}
                onChange={(event) => setForm({ ...form, sourceName: event.target.value })} />
            </label>
            <label>Manifest ID
              <input required={!isJson} maxLength={100} value={form.manifestId}
                placeholder={isJson ? "Taken from the document" : ""}
                onChange={(event) => setForm({ ...form, manifestId: event.target.value })} />
            </label>
            <label>Revision
              <input required type="number" min={1} step={1} value={form.revision}
                onChange={(event) => setForm({ ...form, revision: event.target.value })} />
            </label>
          </div>
          <label className="form-block">CSV or JSON file
            <input type="file" accept=".csv,.json,text/csv,application/json"
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) void run(async () => {
                  const content = await file.text();
                  setForm((current) => ({ ...current, content }));
                });
              }} />
          </label>
          <label className="form-block">Content
            <textarea required rows={7} spellCheck={false} placeholder={CSV_EXAMPLE} value={form.content}
              onChange={(event) => setForm({ ...form, content: event.target.value })} />
          </label>
          <p className="muted">
            CSV columns are comma-separated and quantities use a decimal point. PO line numbers appear in the
            dashboard's open PO lines.
          </p>
          <button className="button" disabled={busy}>Submit manifest</button>
        </form>
      </section>

      <section className="card">
        <div className="section-heading">
          <h2>Current manifests</h2>
          <div className="actions">
            <button className="button button-muted button-small" disabled={busy || !active.length}
              onClick={() => void run(async () => {
                setNotice(summarize(await post<Validation>("/api/shipment-manifests/validate")));
                if (selected) await open(selected);
              })}>Validate all</button>
            <button className="button button-small" disabled={busy || !active.length}
              onClick={() => void run(() => resolveAndValidate(active))}>Resolve and validate all</button>
          </div>
        </div>
        <p className="muted">
          Resolving asks the tracking providers. A lookup expires after a day by default. While tracking collection is
          on, successful lookups are repeated before then; otherwise resolve again yourself.
        </p>
        {manifests.length === 0 ? <p className="empty-state">No manifests stored.</p> : (
          <div className="table-wrap">
            <table className="table-compact">
              <thead><tr><th>MANIFEST</th><th>SOURCE</th><th>STATUS</th><th>LINES</th><th>RECEIVED</th><th>ACTIONS</th></tr></thead>
              <tbody>{manifests.map((manifest) => (
                <tr key={manifest.id}>
                  <td><strong>{manifest.manifest_id}</strong><span className="table-summary">Revision {manifest.revision}</span></td>
                  <td>{manifest.source_name}<span className="table-summary">{words(manifest.source_type)}</span></td>
                  <td>{manifest.status}</td>
                  <td>{manifest.line_count}</td>
                  <td>{new Date(manifest.received_at).toLocaleString()}</td>
                  <td>
                    {manifest.status === "active" && (
                      <div className="actions">
                        <button className="button button-muted button-small" disabled={busy}
                          onClick={() => void run(() => open(manifest))}>View</button>
                        <button className="button button-small" disabled={busy}
                          onClick={() => void run(() => resolveAndValidate([manifest]))}>Resolve and validate</button>
                        <button className="button button-muted button-small" disabled={busy}
                          onClick={() => revise(manifest)}>New revision</button>
                        <button className="button button-muted button-small" disabled={busy}
                          onClick={() => cancel(manifest)}>Cancel</button>
                      </div>
                    )}
                  </td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        )}
      </section>

      {selected && (
        <section className="card">
          <p className="eyebrow">LINES</p>
          <h2>{selected.manifest_id} · revision {selected.revision}</h2>
          <div className="table-wrap">
            <table className="table-compact">
              <thead><tr><th>PO LINE</th><th>CLAIM</th><th>SHIPMENT</th><th>LOOKUP</th><th>CHECK</th></tr></thead>
              <tbody>{lines.map((line) => (
                <tr key={line.id}>
                  <td><strong>{line.po_number} · {line.po_line_no}</strong><span className="table-summary">{line.source_allocation_id}</span></td>
                  <td>{quantity(line.allocated_qty)} {line.uom}<span className="table-summary">{line.item_sku}</span></td>
                  <td>
                    {line.master_bol ?? line.tracking_number}
                    <span className="table-summary">{line.container_number ?? line.sscc ?? ""} · {line.tracker_provider}</span>
                  </td>
                  <td>
                    {line.resolution_status}
                    {line.resolution_reason && (
                      <span className="table-summary">
                        {line.resolution_status === "resolved" && !SUCCESS_REASONS.has(line.resolution_reason)
                          ? `last lookup failed (${words(line.resolution_reason)}); earlier result kept`
                          : words(line.resolution_reason)}
                      </span>
                    )}
                  </td>
                  <td>
                    <span className={`status-pill ${line.status === "verified" ? "approved" : ""}`}>{line.status}</span>
                    {line.validation_reasons?.map((reason) => (
                      <span className="table-summary" key={reason}>{REASON_HINTS[reason] ?? words(reason)}</span>
                    ))}
                  </td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        </section>
      )}
    </main>
  );
}
