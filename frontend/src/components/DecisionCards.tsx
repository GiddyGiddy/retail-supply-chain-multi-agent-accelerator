import { useCallback, useEffect, useState } from "react";
import type { AccountInfo } from "@azure/msal-browser";
import { apiRequest } from "../api";
import type { StockoutBrief, StockProjection } from "../types";
import { Brief } from "./Brief";
import { Projection } from "./Projection";

type Choice = "wait" | "transfer" | "buy" | "expedite";

interface DecisionCard {
  id: string;
  item_number: string;
  status: "open" | "decided" | "withdrawn" | "expired" | "closed";
  version: string;
  expires_at: string;
  choice: Choice | null;
  decided_by: string | null;
  content: {
    unit: string;
    short_quantity: string;
    first_short_date: string;
    company_wide: boolean;
    affected_orders: string[];
    wait: { covered_on: string | null; days_short: number | null };
    transfers: { to_location: string; from_location: string; quantity: string; arrives: string | null; in_time: boolean | null }[];
    buy: {
      available: boolean; reason?: string; vendor_id?: string; quantity?: number; total?: number; currency?: string;
      delivery_cost?: number; shipping_mode?: string | null;
      arrives?: string; in_time?: boolean; helps?: boolean; over_limit?: boolean;
    };
    brief?: StockoutBrief;
    projection?: StockProjection;
  };
}

function Card({ card, busy, onDecide }: {
  card: DecisionCard;
  busy: boolean;
  onDecide: (choice: Choice, extra?: { expedite_cost: string; expedite_arrival: string }) => void;
}) {
  const [cost, setCost] = useState("");
  const [arrival, setArrival] = useState("");
  const { content } = card;
  const { wait, buy, transfers, unit } = content;
  const choose = (choice: Choice, label: string, blocked = false) => (
    <button className="button button-small button-muted" disabled={busy || blocked} onClick={() => onDecide(choice)}>
      {label}
    </button>
  );

  return (
    <article>
      <h3>
        {card.item_number}: short {content.short_quantity} {unit} from {content.first_short_date}
        {!content.company_wide && " at a location"}
      </h3>
      <Brief brief={content.brief} />
      <Projection projection={content.projection} unit={unit} />
      <p className="muted">
        {content.affected_orders.length > 0 && `Affects ${content.affected_orders.join(", ")}. `}
        Valid until {new Date(card.expires_at).toLocaleString()}.
      </p>
      <ul>
        <li>
          <strong>Wait: </strong>
          {wait.covered_on
            ? `covered again ${wait.covered_on}${wait.days_short ? `, ${wait.days_short} day(s) short` : ""}`
            : "no open receipt covers it"}{" "}
          {choose("wait", "Choose wait")}
        </li>
        <li>
          <strong>Transfer: </strong>
          {transfers.length === 0 ? "no spare stock at another location" : transfers.map((transfer) =>
            `${transfer.quantity} ${unit} from ${transfer.from_location} to ${transfer.to_location}` +
            (transfer.arrives ? `, arrives ${transfer.arrives}${transfer.in_time ? "" : " (too late)"}` : ", transit time unknown"),
          ).join("; ")}{" "}
          {transfers.length > 0 && choose("transfer", "Choose transfer")}
        </li>
        <li>
          <strong>Buy: </strong>
          {!buy.available ? buy.reason : (
            `${buy.quantity} ${unit} from vendor ${buy.vendor_id}` +
            (buy.shipping_mode ? ` by ${buy.shipping_mode}` : "") + `, ${buy.currency} ${buy.total?.toFixed(2)}` +
            (buy.delivery_cost ? ` including delivery ${buy.delivery_cost.toFixed(2)}` : "") + ", " +
            `arrives ${buy.arrives}${buy.in_time ? "" : " (after the first order is due)"}` +
            (buy.helps ? "" : ". No benefit: the late shipment arrives no later") +
            (buy.over_limit ? ". Above the value limit, so the app cannot send it" : "") +
            (content.company_wide ? "" : ". The company has enough stock; a transfer may be better") + "."
          )}{" "}
          {buy.available && choose("buy", "Create purchase proposal")}
        </li>
        <li>
          <strong>Expedite: </strong>
          ask your forwarder, then enter
          <label> cost <input type="number" min={0} step="0.01" value={cost}
            onChange={(event) => setCost(event.target.value)} /></label>
          <label> new arrival <input type="date" value={arrival}
            onChange={(event) => setArrival(event.target.value)} /></label>{" "}
          <button className="button button-small button-muted" disabled={busy || !cost || !arrival}
            onClick={() => onDecide("expedite", { expedite_cost: cost, expedite_arrival: arrival })}>
            Choose expedite
          </button>
          {arrival && arrival > content.first_short_date && " That is after the first order is due."}
        </li>
      </ul>
    </article>
  );
}

export function DecisionCards({ account, onProposal }: { account: AccountInfo | null; onProposal: () => void }) {
  const [cards, setCards] = useState<DecisionCard[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    const result = await apiRequest<DecisionCard[]>("/api/decision-cards", account);
    setCards(Array.isArray(result) ? result : null);
  }, [account]);

  useEffect(() => {
    setCards(null);
    setError("");
    setNotice("");
    // Users without the approver role get an error; the section then stays hidden.
    void load().catch(() => undefined);
  }, [load]);

  async function decide(card: DecisionCard, choice: Choice, extra?: object) {
    if (choice === "buy" && !window.confirm(
      `Create a proposal to buy ${card.content.buy.quantity} ${card.content.unit} of ${card.item_number}? ` +
      "It still needs approval before anything is sent.",
    )) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await apiRequest(`/api/decision-cards/${card.id}/decision`, account, {
        method: "POST",
        body: JSON.stringify({ choice, version: card.version, ...extra }),
      });
      setNotice(choice === "buy"
        ? "Proposal created. Approve it in the approval queue."
        : `Recorded: ${choice}. Nothing was changed in Business Central.`);
      if (choice === "buy") onProposal();
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "The decision was not saved.");
    } finally {
      await load().catch(() => undefined);
      setBusy(false);
    }
  }

  if (cards === null) return null;
  const open = cards.filter((card) => card.status === "open");
  const past = cards.filter((card) => card.status !== "open");

  return (
    <section className="card">
      <div className="section-heading">
        <div>
          <p className="eyebrow">DELAY DECISIONS</p>
          <h2>What to do about late shipments</h2>
        </div>
        <button className="button button-muted" disabled={busy}
          onClick={() => void load().catch(() => setError("Could not refresh the cards."))}>Refresh</button>
      </div>
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="notice" role="status">{notice}</p>}
      {open.length === 0 && <p className="muted">No open decisions. A card appears when a delay causes a shortage.</p>}
      {open.map((card) => (
        <Card key={`${card.id}-${card.version}`} card={card} busy={busy}
          onDecide={(choice, extra) => void decide(card, choice, extra)} />
      ))}
      {past.length > 0 && (
        <details>
          <summary>Earlier cards</summary>
          <ul>{past.map((card) => (
            <li key={card.id}>
              {card.item_number}, short {card.content.short_quantity} {card.content.unit} from{" "}
              {card.content.first_short_date}: {card.choice
                ? `${card.choice} chosen by ${card.decided_by}${card.status === "closed" ? ", shortage gone since" : ""}`
                : card.status === "withdrawn" ? "withdrawn, the shortage is gone" : "expired undecided"}
            </li>
          ))}</ul>
        </details>
      )}
    </section>
  );
}
