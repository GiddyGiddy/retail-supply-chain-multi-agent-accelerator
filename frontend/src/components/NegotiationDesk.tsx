import { useCallback, useEffect, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";

interface SaleBreak {
  order_number: string;
  line_no: number;
  units: string;
  days_late: number | null;
}

interface Option {
  key: "A" | "B";
  title: string;
  lines: { quantity: string; unit_price: string; expected_date: string }[];
  cost_change: number;
  breaks: SaleBreak[];
  over_limit: boolean;
  email: { subject: string; body: string };
}

interface Negotiation {
  id: string;
  round: number;
  status: string;
  po_number: string;
  sender: string;
  vendor_email: string | null;
  subject: string;
  body: string | null;
  error: string | null;
  version: string | null;
  simulation: { scenarios: { name: string; breaks: SaleBreak[] }[] } | null;
  offer: { questions: string[] } | null;
  options: Option[] | null;
  recommendation: { recommended: "A" | "B"; rationale: string; questions: string[]; source: string } | null;
  executed_option: string | null;
  executed_by: string | null;
  execution: { email: "sent" | "not_sent" | "failed"; email_body: string } | null;
}

interface Negotiations {
  enabled: boolean;
  send_enabled: boolean;
  cases: Negotiation[];
}

const CLOSED = ["executed", "dismissed", "superseded"];
const PENDING = ["received", "analyzing", "executing"];

function broken(rows: SaleBreak[]) {
  if (rows.length === 0) return "no customer order is delayed";
  return rows.map((row) =>
    `${row.order_number} line ${row.line_no}: ${row.units} units ` +
    (row.days_late === null ? "with no delivery date" : `${row.days_late} day(s) late`)).join("; ");
}

function Case({ entry, busy, sendEnabled, onExecute, onDismiss }: {
  entry: Negotiation;
  busy: boolean;
  sendEnabled: boolean;
  onExecute: (option: Option, body: string) => void;
  onDismiss: () => void;
}) {
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const recommendation = entry.recommendation;
  const questions = [...(entry.offer?.questions ?? []), ...(recommendation?.questions ?? [])];

  return (
    <article>
      <h3>{entry.po_number}: reply {entry.round} from {entry.sender}</h3>
      {entry.body && <blockquote className="muted">{entry.body}</blockquote>}
      {PENDING.includes(entry.status) && <p className="muted">{entry.error ?? "Reading the reply and simulating…"}</p>}
      {entry.status === "needs_review" && <p className="error">{entry.error}</p>}
      {entry.status === "awaiting_approval" && entry.options && (
        <>
          <ul>{entry.simulation?.scenarios.map((scenario) => (
            <li key={scenario.name}><strong>{scenario.name}:</strong> {broken(scenario.breaks)}</li>
          ))}</ul>
          {recommendation && (
            <p>Recommended: <strong>{recommendation.recommended}</strong>. {recommendation.rationale}</p>
          )}
          {questions.length > 0 && <p className="muted">Still unclear: {questions.join(" ")}</p>}
          {entry.options.map((option) => (
            <details key={option.key} open={option.key === recommendation?.recommended}>
              <summary>
                {option.key}: {option.title} · cost {option.cost_change >= 0 ? "+" : ""}{option.cost_change.toFixed(2)}
              </summary>
              <p><strong>Customer orders:</strong> {broken(option.breaks)}</p>
              <p>
                <strong>Draft order lines:</strong>
                {option.key === "B" && " the supplier's dates at your price, until they agree to yours"}
              </p>
              <ul>{option.lines.map((line, index) => (
                <li key={index}>{line.quantity} units at {line.unit_price}, expected {line.expected_date}</li>
              ))}</ul>
              <label>
                Email to {entry.vendor_email}: {option.email.subject}
                <textarea rows={10} maxLength={5000} value={drafts[option.key] ?? option.email.body}
                  onChange={(event) => setDrafts({ ...drafts, [option.key]: event.target.value })} />
              </label>
              {option.over_limit && <p className="muted">Above the value limit; change the order in Business Central.</p>}
              <button className="button button-small" disabled={busy || option.over_limit}
                onClick={() => onExecute(option, drafts[option.key] ?? option.email.body)}>
                {sendEnabled ? `Update draft and send ${option.key}` : `Update draft for ${option.key}`}
              </button>
            </details>
          ))}
        </>
      )}
      {!PENDING.includes(entry.status) && (
        <button className="button button-small button-muted" disabled={busy} onClick={onDismiss}>Dismiss</button>
      )}
    </article>
  );
}

export function NegotiationDesk({ account }: { account: AccountInfo | null }) {
  const [data, setData] = useState<Negotiations | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    const result = await apiRequest<Negotiations>("/api/negotiations", account);
    setData(Array.isArray(result?.cases) ? result : null);
  }, [account]);

  useEffect(() => {
    setData(null);
    setError("");
    setNotice("");
    // Users without the approver role get an error; the section then stays hidden.
    void load().catch(() => undefined);
  }, [load]);

  const waiting = data?.cases.some((entry) => PENDING.includes(entry.status)) ?? false;
  useEffect(() => {
    if (!waiting) return;
    const timer = window.setInterval(() => void load().catch(() => undefined), 15000);
    return () => window.clearInterval(timer);
  }, [waiting, load]);

  async function send(path: string, body: object | undefined, success: (result: Negotiation) => string) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await apiRequest<Negotiation>(path, account, {
        method: "POST",
        ...(body && { body: JSON.stringify(body) }),
      });
      setNotice(success(result));
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "The request failed.");
    } finally {
      await load().catch(() => undefined);
      setBusy(false);
    }
  }

  function execute(entry: Negotiation, option: Option, body: string) {
    if (!window.confirm(
      `Change draft order ${entry.po_number} in the Business Central sandbox` +
      (data?.send_enabled ? ` and email ${entry.vendor_email}?` : "? The email is not sent; copy it yourself."),
    )) return;
    void send(`/api/negotiations/${entry.id}/execute`, { option: option.key, version: entry.version, email_body: body },
      (result) => result.execution?.email === "sent"
        ? "Draft updated and email sent."
        : result.execution?.email === "failed"
          ? "Draft updated, but the email could not be sent. Send it yourself from the text below."
          : "Draft updated. Send the email yourself from the text below.");
  }

  if (data === null || (!data.enabled && data.cases.length === 0)) return null;
  const live = data.cases.filter((entry) => !CLOSED.includes(entry.status));
  const past = data.cases.filter((entry) => CLOSED.includes(entry.status));

  return (
    <section className="card negotiation">
      <div className="section-heading">
        <div>
          <p className="eyebrow">VENDOR NEGOTIATION</p>
          <h2>Supplier replies</h2>
        </div>
        <button className="button button-muted" disabled={busy}
          onClick={() => void load().catch(() => setError("Could not refresh the replies."))}>Refresh</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="notice" role="status">{notice}</p>}
      {live.length === 0 && <p className="muted">No replies waiting.</p>}
      {live.map((entry) => (
        <Case key={`${entry.id}-${entry.version}`} entry={entry} busy={busy} sendEnabled={data.send_enabled}
          onExecute={(option, body) => execute(entry, option, body)}
          onDismiss={() => void send(`/api/negotiations/${entry.id}/dismiss`, undefined, () => "Dismissed.")} />
      ))}
      {past.length > 0 && (
        <details>
          <summary>Earlier replies</summary>
          <ul>{past.map((entry) => (
            <li key={entry.id}>
              {entry.po_number}, reply {entry.round}: {entry.status === "executed"
                ? `option ${entry.executed_option} by ${entry.executed_by}`
                : entry.status === "superseded" ? "replaced by a newer reply" : "dismissed"}
              {entry.execution && entry.execution.email !== "sent" && (
                <details><summary>Email to send</summary><pre>{entry.execution.email_body}</pre></details>
              )}
            </li>
          ))}</ul>
        </details>
      )}
    </section>
  );
}
