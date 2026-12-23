import { useEffect, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";

export interface Draft {
  csv: string;
  document_number: string | null;
  warnings: string[];
}

async function asBase64(file: File): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  for (let start = 0; start < bytes.length; start += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(start, start + 0x8000));
  }
  return btoa(binary);
}

export function PackingList({ account, onDraft }: { account: AccountInfo | null; onDraft: (draft: Draft) => void }) {
  const [enabled, setEnabled] = useState(false);
  const [text, setText] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    let active = true;
    void apiRequest<{ enabled: boolean }>("/api/shipment-manifests/draft", account)
      .then((result) => { if (active) setEnabled(result.enabled === true); })
      .catch(() => undefined);
    return () => { active = false; };
  }, [account]);

  async function read() {
    setError("");
    setWarnings([]);
    if (file && file.size > 5_000_000) {
      setError("The PDF is larger than 5 MB.");
      return;
    }
    setLoading(true);
    try {
      const body = file ? { pdf_base64: await asBase64(file) } : { text };
      const draft = await apiRequest<Draft>("/api/shipment-manifests/draft", account, {
        method: "POST",
        body: JSON.stringify(body),
      });
      onDraft(draft);
      setWarnings(draft.warnings);
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "Could not read the document.");
    } finally {
      setLoading(false);
    }
  }

  if (!enabled) return null;

  return (
    <section className="card">
      <p className="eyebrow">FROM A SUPPLIER DOCUMENT</p>
      <h2>Draft rows from a packing list</h2>
      <p className="muted">
        The document is sent to the AI model, so remove names and other personal details where you can. The draft goes
        into the form below; nothing is stored until you submit it.
      </p>
      <div className="manifest-form">
        <label className="form-block">PDF file
          <input type="file" accept=".pdf,application/pdf"
            onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
        </label>
        {!file && (
          <label className="form-block">Or paste the text
            <textarea rows={5} maxLength={40000} value={text} onChange={(event) => setText(event.target.value)} />
          </label>
        )}
        {error && <p className="error" role="alert">{error}</p>}
        <button type="button" className="button" disabled={loading || (!file && text.trim().length < 20)}
          onClick={() => void read()}>
          {loading ? "Reading..." : "Draft manifest rows"}
        </button>
      </div>
      {warnings.length > 0 && (
        <div role="status">
          <p className="notice">Draft added to the form below. Check these points:</p>
          <ul>{warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>
        </div>
      )}
    </section>
  );
}
