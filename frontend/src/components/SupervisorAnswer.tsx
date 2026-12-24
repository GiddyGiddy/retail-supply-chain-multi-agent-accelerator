import { useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";

interface Answer {
  status: "answered" | "clarify" | "unavailable";
  message: string;
  snapshot_fetched_at: string | null;
  risks: { level: "low" | "medium" | "high"; title: string; detail: string; sources: string[] }[];
  facts: { id: string; text: string }[];
  not_checked: string[];
}

export function useSupervisorQuestion(account: AccountInfo | null) {
  const [answer, setAnswer] = useState<Answer | null>(null);
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState("");

  async function ask(question: string) {
    setAsking(true);
    setAnswer(null);
    setError("");
    try {
      setAnswer(await apiRequest<Answer>("/api/agents/questions", account, {
        method: "POST",
        body: JSON.stringify({ question }),
      }));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The question could not be answered.");
    } finally {
      setAsking(false);
    }
  }

  return { answer, asking, error, ask };
}

export function SupervisorAnswer({ answer, error }: { answer: Answer | null; error: string }) {
  if (error) return <p className="error" role="status">{error}</p>;
  if (!answer) return null;
  const text = (id: string) => answer.facts.find((fact) => fact.id === id)?.text;
  return (
    <div className="supervisor-answer" role="status">
      <p><strong>{answer.message}</strong></p>
      {answer.risks.length > 0 && (
        <ol>
          {answer.risks.map((risk, index) => (
            <li key={index}>
              <span className={`risk-level ${risk.level}`}>{risk.level}</span> <strong>{risk.title}</strong>
              {risk.detail && <p>{risk.detail}</p>}
              <ul className="muted">{risk.sources.map((id) => <li key={id}>{text(id)}</li>)}</ul>
            </li>
          ))}
        </ol>
      )}
      {answer.facts.length > 0 && (
        <details>
          <summary>All facts read ({answer.facts.length})</summary>
          <ul>{answer.facts.map((fact) => <li key={fact.id}>{fact.text}</li>)}</ul>
        </details>
      )}
      {answer.not_checked.length > 0 && <p className="muted">Not checked: {answer.not_checked.join(" ")}</p>}
      {answer.snapshot_fetched_at && (
        <p className="muted">Business Central data read {new Date(answer.snapshot_fetched_at).toLocaleString()}.</p>
      )}
    </div>
  );
}
