import { useCallback, useEffect, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";

interface Candidate {
  id: string;
  title: string;
  basis?: string;
  patch?: { variable: string; value: string };
  csv?: string;
}

interface Finding {
  id: string;
  title: string;
  status: "open" | "dismissed" | "resolved";
  severity: number;
  evidence: Record<string, unknown>;
  candidates: Candidate[];
  choice: string;
  explanation: string | null;
  source: "llm" | "rules";
  closed_by: string | null;
}

interface Hygiene {
  enabled: boolean;
  interval_hours: number;
  last_run: { started_at: string; report: { unavailable?: string[] } | null } | null;
  findings: Finding[];
}

function Item({ finding, busy, onApply, onDismiss }: {
  finding: Finding;
  busy: boolean;
  onApply: (candidate: Candidate) => void;
  onDismiss: () => void;
}) {
  const chosen = finding.candidates.find((candidate) => candidate.id === finding.choice) ?? finding.candidates[0];
  const others = finding.candidates.filter((candidate) => candidate !== chosen);
  const fix = (candidate: Candidate) => (
    <>
      {candidate.title}
      {candidate.basis && <span className="muted"> ({candidate.basis})</span>}
      {candidate.patch && <pre>{candidate.patch.variable}={candidate.patch.value}</pre>}
      {candidate.csv && (
        <>
          <details><summary>Corrected manifest</summary><pre>{candidate.csv}</pre></details>
          <button className="button button-small" disabled={busy} onClick={() => onApply(candidate)}>
            Submit as next revision
          </button>
        </>
      )}
    </>
  );
  return (
    <article>
      <h3>{finding.title}</h3>
      {finding.explanation && <p>{finding.explanation}</p>}
      <p><strong>{finding.source === "llm" ? "Proposed by the agent: " : "Proposed: "}</strong>{fix(chosen)}</p>
      <details>
        <summary>Evidence and other options</summary>
        <ul>{others.map((candidate) => <li key={candidate.id}>{fix(candidate)}</li>)}</ul>
        <pre>{JSON.stringify(finding.evidence, null, 2)}</pre>
      </details>
      <button className="button button-small button-muted" disabled={busy} onClick={onDismiss}>
        Dismiss for 30 days
      </button>
    </article>
  );
}

export function DataHygiene({ account }: { account: AccountInfo | null }) {
  const [data, setData] = useState<Hygiene | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    const result = await apiRequest<Hygiene>("/api/hygiene", account);
    setData(Array.isArray(result?.findings) ? result : null);
  }, [account]);

  useEffect(() => {
    setData(null);
    setError("");
    setNotice("");
    // Users without the approver role get an error; the section then stays hidden.
    void load().catch(() => undefined);
  }, [load]);

  async function post(path: string, body: object | undefined, success: string) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await apiRequest(path, account, { method: "POST", ...(body && { body: JSON.stringify(body) }) });
      setNotice(success);
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "The request failed.");
    } finally {
      await load().catch(() => undefined);
      setBusy(false);
    }
  }

  function apply(finding: Finding, candidate: Candidate) {
    if (!window.confirm(
      `Submit the corrected manifest as a new revision?\n\n${candidate.title}\n\n` +
      "This changes the supplier's claim in this app only; nothing is written to Business Central.",
    )) return;
    void post(`/api/hygiene/${finding.id}/apply`, { candidate_id: candidate.id },
      "Revision submitted, resolved and validated.");
  }

  if (data === null) return null;
  const open = data.findings.filter((finding) => finding.status === "open");
  const past = data.findings.filter((finding) => finding.status !== "open");
  const unavailable = data.last_run?.report?.unavailable ?? [];

  return (
    <section className="card hygiene">
      <div className="section-heading">
        <div>
          <p className="eyebrow">DATA HYGIENE</p>
          <h2>Data problems that distort planning</h2>
        </div>
        <button className="button button-muted" disabled={busy}
          onClick={() => void post("/api/hygiene/run", undefined, "Check finished.")}>
          {busy ? "Working…" : "Check now"}
        </button>
      </div>
      <p className="muted">
        {data.enabled ? `Checked every ${data.interval_hours} hours.` : "Scheduled checks are off."}
        {data.last_run && ` Last check ${new Date(data.last_run.started_at).toLocaleString()}.`}
      </p>
      {unavailable.length > 0 && <p className="muted">Not checked: {unavailable.join(" ")}</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="notice" role="status">{notice}</p>}
      {open.length === 0 && <p className="muted">Nothing to fix.</p>}
      {open.map((finding) => (
        <Item key={finding.id} finding={finding} busy={busy} onApply={(candidate) => apply(finding, candidate)}
          onDismiss={() => void post(`/api/hygiene/${finding.id}/dismiss`, undefined, "Dismissed.")} />
      ))}
      {past.length > 0 && (
        <details>
          <summary>Closed findings</summary>
          <ul>{past.map((finding) => (
            <li key={finding.id}>{finding.title}: {finding.status}{finding.closed_by && ` by ${finding.closed_by}`}</li>
          ))}</ul>
        </details>
      )}
    </section>
  );
}
