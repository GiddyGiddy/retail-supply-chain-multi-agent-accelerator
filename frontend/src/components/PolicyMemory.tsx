import { useCallback, useEffect, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";

interface Lesson {
  id: string;
  statement: string;
  status: "active" | "retracted";
  contrary: number;
  evidence: unknown[];
  retracted_by: string | null;
}

interface Observation {
  id: string;
  status: "watching" | "queued" | "analyzing" | "learned";
  outcome: string;
  proposed: { sku: string; quantity: string | null; vendor_id: string | null };
  changes: { field: string; from: string; to: string }[] | null;
  notes: string | null;
  root_cause: string | null;
}

interface Memory {
  lessons: Lesson[];
  observations: Observation[];
}

const OUTCOMES: Record<string, string> = {
  pending: "draft not released yet",
  rejected: "rejected",
  edited: "edited before release",
  released_unchanged: "released unchanged",
  deleted: "draft deleted in Business Central",
  unknown: "draft gone; could not tell whether it was deleted",
};
const FIELDS: Record<string, string> = {
  quantity: "quantity", vendor: "vendor", unit_cost: "unit price", expected_date: "expected date",
};

export function PolicyMemory({ account }: { account: AccountInfo | null }) {
  const [memory, setMemory] = useState<Memory | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    const result = await apiRequest<Memory>("/api/policy-lessons", account);
    setMemory(Array.isArray(result?.lessons) ? result : null);
  }, [account]);

  useEffect(() => {
    setMemory(null);
    setError("");
    // Users without the approver role get an error; the section then stays hidden.
    void load().catch(() => undefined);
  }, [load]);

  async function setStatus(lesson: Lesson, status: Lesson["status"]) {
    setBusy(true);
    setError("");
    try {
      await apiRequest(`/api/policy-lessons/${lesson.id}/status`, account, {
        method: "POST",
        body: JSON.stringify({ status }),
      });
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "The lesson was not changed.");
    } finally {
      await load().catch(() => undefined);
      setBusy(false);
    }
  }

  if (memory === null || (memory.lessons.length === 0 && memory.observations.length === 0)) return null;

  return (
    <section className="card">
      <div className="section-heading">
        <div>
          <p className="eyebrow">POLICY MEMORY</p>
          <h2>Lessons from approver decisions</h2>
        </div>
        <button className="button button-muted" disabled={busy}
          onClick={() => void load().catch(() => setError("Could not refresh the lessons."))}>Refresh</button>
      </div>
      <p className="muted">Agents read active lessons as context. Lessons never change Business Central or planning data.</p>
      {error && <p className="error" role="alert">{error}</p>}
      {memory.lessons.length === 0 && <p className="muted">No lessons yet.</p>}
      <ul>
        {memory.lessons.map((lesson) => (
          <li key={lesson.id}>
            {lesson.status === "retracted" && <strong>Retracted by {lesson.retracted_by}: </strong>}
            {lesson.statement}
            {lesson.contrary > lesson.evidence.length && " Not used: more orders contradict it than support it."}{" "}
            <button className="button button-small button-muted" disabled={busy}
              onClick={() => void setStatus(lesson, lesson.status === "active" ? "retracted" : "active")}>
              {lesson.status === "active" ? "Retract" : "Restore"}
            </button>
          </li>
        ))}
      </ul>
      {memory.observations.length > 0 && (
        <details>
          <summary>Recent approver actions</summary>
          <ul>
            {memory.observations.map((observation) => (
              <li key={observation.id}>
                {observation.proposed.sku}: {OUTCOMES[observation.outcome] ?? observation.outcome}
                {observation.changes?.map((change) => `; ${FIELDS[change.field]} ${change.from} → ${change.to}`)}
                {observation.notes && `; note: “${observation.notes}”`}
                {observation.root_cause && <><br /><span className="muted">Likely cause: {observation.root_cause}</span></>}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}
