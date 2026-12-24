import { useCallback, useEffect, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";
import type { StockProjection } from "../types";
import { Projection } from "./Projection";

type OptionKey = "A" | "B" | "C";

interface MitigationOption {
  key: OptionKey;
  title: string;
  feasible: boolean;
  units_short_after: string;
  max_days_late: number | null;
  added_cost: number;
  currency?: string;
  explanation: string;
  actions: string[];
  over_limit?: boolean;
}

export interface ExceptionCase {
  id: string;
  kind: "delay" | "vendor_confirmation" | "demand_spike";
  item_number: string;
  status: "queued" | "analyzing" | "open" | "decided" | "withdrawn" | "expired";
  version: string | null;
  error: string | null;
  choice: OptionKey | null;
  decided_by: string | null;
  facts: {
    unit: string;
    position: { units_short: string; first_short_date: string | null };
    policy_lessons?: { id: string; statement: string }[];
    order_priority?: { order_number: string; priority: "protect" | "can_wait"; reason: string }[];
    projection?: StockProjection;
  } | null;
  options: MitigationOption[] | null;
  analysis: {
    summary: string;
    source: "llm" | "rules";
    model: string | null;
    note: string;
    recommended: OptionKey | null;
    ranking: { rank: number; option: OptionKey; rationale: string; risks: string }[];
  } | null;
}

const TRIGGERS = {
  delay: "Late inbound shipment",
  vendor_confirmation: "Supplier confirmation differs",
  demand_spike: "Demand spike with anomaly",
};
const PENDING = ["queued", "analyzing"];

function lateness(option: MitigationOption, unit: string) {
  if (option.units_short_after === "0") return "none";
  const days = option.max_days_late === null ? "no covering date" : `${option.max_days_late} day(s)`;
  return `${option.units_short_after} ${unit}, ${days}`;
}

function Matrix({ entry, busy, onChoose }: {
  entry: ExceptionCase;
  busy: boolean;
  onChoose: (option: MitigationOption) => void;
}) {
  const { analysis, facts } = entry;
  const unit = facts?.unit ?? "";
  if (!analysis || !facts || !entry.options) return null;
  const options = new Map(entry.options.map((option) => [option.key, option]));

  return (
    <>
      <p>{analysis.summary}</p>
      <p className="muted">
        {analysis.source === "llm" ? `Ranked by the ${analysis.model} supervisor.` : "Ranked by fixed rules."}
        {analysis.note && ` ${analysis.note}`} Figures are calculated by the application; check the rationale against them.
      </p>
      {facts.policy_lessons && (
        <p className="muted">
          From past decisions: {facts.policy_lessons.map((lesson) => lesson.statement).join(" ")}
        </p>
      )}
      <Projection projection={facts.projection} unit={unit} />
      {facts.order_priority && facts.order_priority.length > 0 && (
        <div>
          <strong>Order priority from the agent</strong>
          <ul>{facts.order_priority.map((order) => (
            <li key={order.order_number}>
              {order.order_number}: {order.priority === "protect" ? "protect" : "can wait"}. {order.reason}
            </li>
          ))}</ul>
        </div>
      )}
      <div className="table-wrap">
      <table className="table-compact">
        <thead>
          <tr><th>Rank</th><th>Option</th><th>Still late</th><th>Added cost</th><th>Why</th><th /></tr>
        </thead>
        <tbody>
          {analysis.ranking.map((ranked) => {
            const option = options.get(ranked.option);
            if (!option) return null;
            return (
              <tr key={ranked.option}>
                <td>{ranked.rank}{analysis.recommended === ranked.option && " · recommended"}</td>
                <td>
                  <strong>{option.key}: {option.title}</strong>
                  <br />{option.explanation}
                  {option.over_limit && <><br />Above the value limit, so the app cannot send it.</>}
                  {option.actions.length > 0 && (
                    <details>
                      <summary>Steps</summary>
                      <ul>{option.actions.map((action) => <li key={action}>{action}</li>)}</ul>
                    </details>
                  )}
                </td>
                <td>{option.feasible ? lateness(option, unit) : "–"}</td>
                <td>{option.feasible && option.added_cost !== 0
                  ? `${option.currency ?? ""} ${option.added_cost.toFixed(2)}`.trim() : "–"}</td>
                <td>{ranked.rationale}{ranked.risks && <><br /><span className="muted">Risk: {ranked.risks}</span></>}</td>
                <td>
                  <button className="button button-small button-muted" disabled={busy || !option.feasible}
                    onClick={() => onChoose(option)}>
                    {option.feasible ? `Choose ${option.key}` : "Not possible"}
                  </button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      </div>
    </>
  );
}

export function ExceptionStrategies({ account, onProposal }: { account: AccountInfo | null; onProposal: () => void }) {
  const [cases, setCases] = useState<ExceptionCase[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    const result = await apiRequest<ExceptionCase[]>("/api/exceptions", account);
    setCases(Array.isArray(result) ? result : null);
  }, [account]);

  useEffect(() => {
    setCases(null);
    setError("");
    setNotice("");
    // Users without the approver role get an error; the section then stays hidden.
    void load().catch(() => undefined);
  }, [load]);

  const waiting = cases?.some((entry) => PENDING.includes(entry.status)) ?? false;
  useEffect(() => {
    if (!waiting) return;
    const timer = window.setInterval(() => void load().catch(() => undefined), 15000);
    return () => window.clearInterval(timer);
  }, [waiting, load]);

  async function choose(entry: ExceptionCase, option: MitigationOption) {
    if (option.key === "A" && !window.confirm(
      `${option.explanation}\n\nCreate this purchase proposal? It still needs approval before anything is sent.`,
    )) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await apiRequest(`/api/exceptions/${entry.id}/decision`, account, {
        method: "POST",
        body: JSON.stringify({ option: option.key, version: entry.version }),
      });
      setNotice(option.key === "A"
        ? "Proposal created. Approve it in the approval queue."
        : `Recorded option ${option.key}. Nothing was changed in Business Central; carry out any steps there.`);
      if (option.key === "A") onProposal();
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "The decision was not saved.");
    } finally {
      await load().catch(() => undefined);
      setBusy(false);
    }
  }

  if (cases === null) return null;
  const live = cases.filter((entry) => ["queued", "analyzing", "open"].includes(entry.status));
  const past = cases.filter((entry) => !live.includes(entry));

  return (
    <section className="card">
      <div className="section-heading">
        <div>
          <p className="eyebrow">EXCEPTION &amp; TRADE-OFF STRATEGIST</p>
          <h2>Ranked options for complex exceptions</h2>
        </div>
        <button className="button button-muted" disabled={busy}
          onClick={() => void load().catch(() => setError("Could not refresh the exceptions."))}>Refresh</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="notice" role="status">{notice}</p>}
      {live.length === 0 && <p className="muted">No open exceptions.</p>}
      {live.map((entry) => (
        <article key={`${entry.id}-${entry.version}`}>
          <h3>
            {TRIGGERS[entry.kind]}: {entry.item_number}
            {entry.facts?.position.first_short_date &&
              `, short ${entry.facts.position.units_short} ${entry.facts.unit} from ${entry.facts.position.first_short_date}`}
          </h3>
          {PENDING.includes(entry.status)
            ? <p className="muted">{entry.error ? `Waiting: ${entry.error}` : "The supervisor is weighing the options…"}</p>
            : <Matrix entry={entry} busy={busy} onChoose={(option) => void choose(entry, option)} />}
        </article>
      ))}
      {past.length > 0 && (
        <details>
          <summary>Earlier exceptions</summary>
          <ul>{past.map((entry) => (
            <li key={entry.id}>
              {TRIGGERS[entry.kind]}: {entry.item_number}: {entry.choice
                ? `option ${entry.choice} chosen by ${entry.decided_by}`
                : entry.status === "withdrawn" ? "withdrawn, the exception is gone" : "expired undecided"}
            </li>
          ))}</ul>
        </details>
      )}
    </section>
  );
}
