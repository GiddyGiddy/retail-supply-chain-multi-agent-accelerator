import { useEffect, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";
import { AgentStatus } from "../components/AgentStatus";
import { DataHygiene } from "../components/DataHygiene";
import { DecisionCards } from "../components/DecisionCards";
import { DelayImpacts } from "../components/DelayImpacts";
import { ExceptionStrategies } from "../components/ExceptionStrategies";
import { PolicyMemory } from "../components/PolicyMemory";
import { Replenishment } from "../components/Replenishment";
import { ReportUpload } from "../components/ReportUpload";
import { SandboxPurchaseOrders } from "../components/SandboxPurchaseOrders";
import { SupervisorAnswer, useSupervisorQuestion } from "../components/SupervisorAnswer";
import { useApprovals } from "../hooks/useApprovals";

interface DashboardProps {
  account: AccountInfo | null;
}

interface ExternalContext {
  status: string;
  reason?: string;
  collection_day?: string | null;
  live_collection_slot?: string | null;
  mapping_warning?: string;
  sources: {
    source: string; status: string; reason?: string;
    observations: {
      kind: string; status: string; location_id?: string; forecast_for?: string;
      temperature_c?: number; conditions?: string[]; keyword?: string; value?: number | null;
      observed_at?: string; shipment_provider?: string; shipment_reference?: string; event_type?: string; mapping_reason?: string;
      delay_hours?: number | null; delay_status?: string; partial?: boolean;
    }[];
  }[];
  reports?: {
    id: string; source: string; status: string; summary: string; vendor_numbers?: string[];
    candidates: { fact: string; evidence_quote: string }[];
  }[];
}

export function Dashboard({ account }: DashboardProps) {
  const { approvals, error, loading, refresh } = useApprovals(account);
  const question = useSupervisorQuestion(account);
  const [apiOnline, setApiOnline] = useState<boolean | null>(null);
  const [notice, setNotice] = useState("");
  const [sandboxEnabled, setSandboxEnabled] = useState(false);
  const [sandboxBusy, setSandboxBusy] = useState(false);
  const [context, setContext] = useState<ExternalContext | null>(null);
  const [contextError, setContextError] = useState("");
  const [reportsAdded, setReportsAdded] = useState(0);
  const [command, setCommand] = useState(
    "Prioritize replenishment for the demo inventory before winter disruptions.",
  );

  useEffect(() => {
    let active = true;
    void apiRequest<ExternalContext>("/api/external-context", account)
      .then((result) => { if (active) setContext(result); })
      .catch((reason: unknown) => {
        if (active) setContextError(reason instanceof Error ? reason.message : "Could not load external context.");
      });
    return () => { active = false; };
  }, [account, reportsAdded]);

  useEffect(() => {
    void fetch(`${import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000"}/api/health`)
      .then((response) => setApiOnline(response.ok))
      .catch(() => setApiOnline(false));
  }, []);

  useEffect(() => {
    let active = true;
    setSandboxEnabled(false);
    void apiRequest<{ enabled: boolean }>("/api/sandbox/proposals/status", account)
      .then((result) => { if (active) setSandboxEnabled(result.enabled); })
      .catch((reason: unknown) => {
        if (active) setNotice(reason instanceof Error ? reason.message : "Could not check sandbox proposal availability.");
      });
    return () => { active = false; };
  }, [account]);

  async function startAgentRun() {
    setNotice("");
    try {
      const result = await apiRequest<{ created: boolean; message: string }>("/api/agents/runs", account, {
        method: "POST",
        body: JSON.stringify({ command }),
      });
      setNotice(result.created ? "Agent proposal created and added to the approval queue." : result.message);
      await refresh();
    } catch (reason) {
      setNotice(reason instanceof Error ? reason.message : "Agent run failed.");
    }
  }

  async function createSandboxProposal() {
    setSandboxBusy(true);
    setNotice("");
    try {
      await apiRequest("/api/sandbox/proposals", account, { method: "POST" });
      setNotice("Sandbox test proposal added to the approval queue. Dispatch requires separate enablement and target verification.");
      await refresh();
    } catch (reason) {
      setNotice(reason instanceof Error ? reason.message : "Sandbox proposal could not be created.");
    } finally {
      setSandboxBusy(false);
    }
  }

  return (
    <main className="page">
      <div className="page-heading">
        <div>
          <p className="eyebrow">SUPPLY CHAIN CONTROL TOWER</p>
          <h1>Good decisions, in motion.</h1>
          <p className="muted">Monitor agent health and review replenishment recommendations before they reach your operation.</p>
        </div>
      </div>
      <AgentStatus apiOnline={apiOnline} account={account} />
      <SandboxPurchaseOrders account={account} />
      <DelayImpacts account={account} />
      <ExceptionStrategies account={account} onProposal={() => void refresh()} />
      <DecisionCards account={account} onProposal={() => void refresh()} />
      <Replenishment account={account} onEvaluated={() => void refresh()} />
      <PolicyMemory account={account} />
      <DataHygiene account={account} />
      <section className="card">
        <p className="eyebrow">EXTERNAL CONTEXT · ADVISORY ONLY</p>
        <h2>Weather, trends and shipments</h2>
        {contextError && <p className="error" role="status">{contextError}</p>}
        {!context && !contextError && <p className="muted">Loading external context…</p>}
        {context && (
          <>
            <p>Status: {context.status}{context.live_collection_slot ? ` · weather and shipments collected ${context.live_collection_slot}h UTC` : ""}{context.collection_day ? ` · trends collected ${context.collection_day} UTC` : ""}</p>
            {context.reason && <p className="muted">{context.reason}</p>}
            <p className="muted">{context.mapping_warning ?? "No shipment-to-PO impact is established."}</p>
            <ul>
              {context.sources.map((source, index) => (
                <li key={`${source.source}-${index}`}>
                  {source.source}: {source.status} · {source.observations.length} observations
                  {source.reason ? ` · ${source.reason}` : ""}
                  <ul>
                    {(source.source === "openweathermap" ? source.observations.slice(0, 3) : source.observations.slice(-3)).map((observation, itemIndex) => (
                      <li key={itemIndex}>
                        {observation.kind === "weather_forecast" &&
                          `${observation.location_id}: ${observation.conditions?.join(", ")}; ${observation.temperature_c} °C at ${observation.forecast_for}`}
                        {observation.kind === "search_interest" &&
                          `${observation.keyword}: ${observation.value ?? "no data"}/100 on ${observation.observed_at}${observation.partial ? " (partial period, may be understated)" : ""}`}
                        {observation.kind === "shipment_event" &&
                          `${observation.shipment_provider} ${observation.shipment_reference}: ${observation.event_type ?? "unknown event"}; estimated delay ${observation.delay_hours ?? "unknown"} hours (${observation.delay_status}); ${observation.mapping_reason}`}
                        {` · ${observation.status}`}
                      </li>
                    ))}
                  </ul>
                </li>
              ))}
            </ul>
            {context.reports?.map((report) => (
              <article key={report.id}>
                <strong>{report.source} · {report.status}</strong>
                {report.vendor_numbers?.length ? <span className="muted"> · vendors {report.vendor_numbers.join(", ")}</span> : null}
                <p>{report.summary}</p>
                <ul>{report.candidates.map((candidate, index) => (
                  <li key={index}>{candidate.fact} (unverified; evidence: “{candidate.evidence_quote}”)</li>
                ))}</ul>
              </article>
            ))}
          </>
        )}
        <ReportUpload account={account} onSaved={() => setReportsAdded((count) => count + 1)} />
      </section>
      <section className="card command-card">
        <label htmlFor="agent-command">
          <span className="eyebrow">SUPERVISOR OBJECTIVE</span>
          <span className="command-label">What should the agents work on, or what do you want to know?</span>
        </label>
        <textarea
          id="agent-command"
          maxLength={2000}
          value={command}
          onChange={(event) => setCommand(event.target.value)}
          rows={3}
        />
        <p className="muted">
          A question about supply risk is answered from your saved Business Central data, tagged reports and past
          lessons, and changes nothing. The workflow run uses demo inventory data.
        </p>
        <div className="actions">
          <button className="button" disabled={question.asking || command.trim().length < 3}
            onClick={() => void question.ask(command.trim().slice(0, 1000))}>
            {question.asking ? "Looking..." : "Ask a question"}
          </button>
          <button className="button button-muted" disabled={!command.trim()} onClick={() => void startAgentRun()}>
            Run supervisor workflow
          </button>
        </div>
        <SupervisorAnswer answer={question.answer} error={question.error} />
      </section>
      {sandboxEnabled && (
        <section className="card">
          <p className="eyebrow">SANDBOX TEST ONLY</p>
          <h2>Prepare a test proposal</h2>
          <p>Vendor V00010, item 1000: 10 units at EUR 5.00 each (EUR 50.00 before tax).</p>
          <p className="muted">The price is a test assumption, not a vendor quote. Dispatch requires separate enablement and sandbox target verification.</p>
          <button className="button button-muted" disabled={sandboxBusy} onClick={() => void createSandboxProposal()}>
            {sandboxBusy ? "Creating..." : "Create sandbox test proposal"}
          </button>
        </section>
      )}
      <section className="metric-grid" aria-label="Supply chain metrics">
        <article className="card metric-card">
          <p className="eyebrow">PENDING REVIEW</p>
          <strong>{loading ? "—" : approvals.filter((item) => item.status === "pending").length}</strong>
          <span>proposals awaiting a decision</span>
        </article>
        <article className="card metric-card">
          <p className="eyebrow">TOTAL PROPOSALS</p>
          <strong>{loading ? "—" : approvals.length}</strong>
          <span>agent recommendations recorded</span>
        </article>
        <article className="card metric-card">
          <p className="eyebrow">OPERATING MODE</p>
          <strong>Human-led</strong>
          <span>no purchase orders are sent automatically</span>
        </article>
      </section>
      {(notice || error) && <p className={error ? "error" : "notice"} role="status">{error || notice}</p>}
      <section className="card">
        <div className="section-heading">
          <div>
            <p className="eyebrow">NEXT STEP</p>
            <h2>Review agent recommendations</h2>
          </div>
          <a className="button" href="/approvals">Open approval queue</a>
        </div>
        <p className="muted">Each replenishment suggestion is saved for review. Approve or reject it in the approval queue.</p>
        <button className="link-button link-dark" onClick={() => void refresh()}>Refresh metrics</button>
      </section>
    </main>
  );
}
