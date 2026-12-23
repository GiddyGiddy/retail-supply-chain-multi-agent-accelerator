import { useState, type FormEvent } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";
import type { Approval, VendorConfirmationCheck } from "../types";

const VERDICTS = {
  differs: "The confirmation differs from the order",
  check: "Check these points by hand",
  matches: "Matches the draft order",
};

function Result({ check }: { check: VendorConfirmationCheck }) {
  const { verdict, order_number, findings } = check.result;
  return (
    <div role="status">
      <p className={verdict === "matches" ? "notice" : "error"}>
        {VERDICTS[verdict]} ({order_number})
      </p>
      <ul>
        {findings.map((finding, index) => (
          <li key={index}>
            {finding.level === "differs" ? <strong>{finding.message}</strong> : finding.message}
            {finding.ordered !== null && ` Order: ${finding.ordered}.`}
            {finding.confirmed !== null && ` Supplier: ${finding.confirmed}.`}
            {finding.quote && <span className="muted"> “{finding.quote}”</span>}
          </li>
        ))}
      </ul>
      <span className="muted">
        Checked {new Date(check.checked_at).toLocaleString()} against the order as it was then.
      </span>
    </div>
  );
}

export function VendorConfirmation({ approval, account, onChecked }: {
  approval: Approval;
  account: AccountInfo | null;
  onChecked: () => Promise<unknown>;
}) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError("");
    setLoading(true);
    try {
      await apiRequest(`/api/approvals/${approval.id}/vendor-confirmation`, account, {
        method: "POST",
        body: JSON.stringify({ text }),
      });
      setOpen(false);
      setText("");
      await onChecked();
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "Could not check the confirmation.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="table-summary">
      {approval.confirmation && <Result check={approval.confirmation} />}
      {!open ? (
        <button type="button" className="button button-small button-muted" onClick={() => setOpen(true)}>
          Check vendor confirmation
        </button>
      ) : (
        <form className="manifest-form" onSubmit={(event) => void submit(event)}>
          <label>
            Paste the supplier's order confirmation
            <textarea required minLength={20} maxLength={20000} rows={8} value={text}
              onChange={(event) => setText(event.target.value)} />
          </label>
          <span className="muted">
            The pasted text is sent to the AI model. Remove names and other personal details first.
          </span>
          {error && <p className="error" role="alert">{error}</p>}
          <div className="actions">
            <button type="submit" className="button button-small" disabled={loading}>
              {loading ? "Checking..." : "Compare with draft order"}
            </button>
            <button type="button" className="button button-small button-muted" disabled={loading}
              onClick={() => setOpen(false)}>Cancel</button>
          </div>
        </form>
      )}
    </div>
  );
}
