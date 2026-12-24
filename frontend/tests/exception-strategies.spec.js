import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const option = (key, title, extra) => ({
  key, title, feasible: true, units_short_after: "0", max_days_late: 0, added_cost: 0, actions: [],
  explanation: `Explanation ${key}`, ...extra,
});
const exception = {
  id: "e1", kind: "delay", item_number: "SKU-4401", status: "open", version: "v1", error: null,
  choice: null, decided_by: null,
  facts: {
    unit: "PCS", position: { units_short: "100", first_short_date: "2026-12-12" },
    order_priority: [{ order_number: "SO-INT", priority: "can_wait", reason: "Internal transfer." }],
  },
  options: [
    option("A", "Split expedited buy", { added_cost: 650, currency: "EUR" }),
    option("B", "Rebalance locations and partly backorder", { units_short_after: "100", max_days_late: 11 }),
    option("C", "Do nothing and absorb", { units_short_after: "100", max_days_late: 11 }),
  ],
  analysis: {
    summary: "Buy the bridge quantity.", source: "llm", model: "gpt-6-luna", note: "", recommended: "A",
    ranking: ["A", "B", "C"].map((key, index) => ({ rank: index + 1, option: key, rationale: `Why ${key}`, risks: "" })),
  },
};

test("an exception shows the ranked matrix and records the chosen option", async ({ page }) => {
  let decided = false;
  let sent;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      sent = { path, body: request.postDataJSON() };
      decided = true;
      return route.fulfill({ status: 200, headers: cors, json: exception });
    }
    const others = {
      "/api/approvals": [], "/api/agents": [], "/api/external-context": { status: "unavailable", sources: [] },
      "/api/exceptions": [decided ? { ...exception, status: "decided", choice: "B", decided_by: "planner" } : exception],
    };
    await route.fulfill({ status: 200, headers: cors, json: others[path] ?? {} });
  });

  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Late inbound shipment: SKU-4401, short 100 PCS from 2026-12-12" }))
    .toBeVisible();
  await expect(page.getByText("Ranked by the gpt-6-luna supervisor.", { exact: false })).toBeVisible();
  await expect(page.getByText("SO-INT: can wait. Internal transfer.")).toBeVisible();
  await expect(page.getByRole("row", { name: /1 · recommended A: Split expedited buy/ })).toContainText("EUR 650.00");
  await expect(page.getByRole("row", { name: /B: Rebalance/ })).toContainText("100 PCS, 11 day(s)");
  await page.getByRole("button", { name: "Choose B" }).click();

  await expect(page.getByText("Recorded option B.", { exact: false })).toBeVisible();
  expect(sent).toEqual({ path: "/api/exceptions/e1/decision", body: { option: "B", version: "v1" } });
});
