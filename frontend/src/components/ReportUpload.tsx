import { useState, type FormEvent } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";

const list = (value: string) => value.split(",").map((part) => part.trim()).filter(Boolean);
const EMPTY = { source: "", text: "", until: "", items: "", vendors: "", mode: "" };

export function ReportUpload({ account, onSaved }: { account: AccountInfo | null; onSaved: () => void }) {
  const [form, setForm] = useState(EMPTY);
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const field = (name: keyof typeof EMPTY) => ({
    value: form[name],
    onChange: (event: { target: { value: string } }) => setForm((current) => ({ ...current, [name]: event.target.value })),
  });

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setNotice("");
    try {
      await apiRequest("/api/external-context/reports", account, {
        method: "POST",
        body: JSON.stringify({
          source: form.source, text: form.text, observed_at: new Date().toISOString(),
          expires_at: `${form.until}T23:59:59Z`, approved_and_sanitized: true,
          item_numbers: list(form.items), vendor_numbers: list(form.vendors),
          ...(form.mode.trim() && { shipping_mode: form.mode.trim() }),
        }),
      });
      setForm(EMPTY);
      setChecked(false);
      setNotice("Report added.");
      onSaved();
    } catch (reason) {
      setNotice(reason instanceof Error ? reason.message : "The report could not be added.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <details>
      <summary>Add a report</summary>
      <form className="report-form" onSubmit={(event) => void submit(event)}>
        <label>Source <input required maxLength={200} {...field("source")} /></label>
        <label>Report text <textarea required maxLength={10000} rows={4} {...field("text")} /></label>
        <label>Valid until <input required type="date" {...field("until")} /></label>
        <label>Item numbers (raises forecasts) <input {...field("items")} /></label>
        <label>Vendor numbers (adds delivery risk) <input {...field("vendors")} /></label>
        <label>Only this shipping mode <input maxLength={20} {...field("mode")} /></label>
        <label>
          <input type="checkbox" required checked={checked} onChange={(event) => setChecked(event.target.checked)} />
          Approved for use, with no personal or sensitive information; it is sent to the model service
        </label>
        <button className="button button-small" disabled={busy}>{busy ? "Adding..." : "Add report"}</button>
        {notice && <p role="status">{notice}</p>}
      </form>
    </details>
  );
}
