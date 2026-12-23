import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const card = {
  id: "c1", item_number: "SKU-4401", status: "open", version: "v1", expires_at: "2026-12-12T18:00:00Z",
  choice: null, decided_by: null,
  content: {
    unit: "PCS", short_quantity: "100", first_short_date: "2026-12-12", company_wide: true,
    affected_orders: ["SO-1001"], wait: { covered_on: "2026-12-23", days_short: 11 }, transfers: [],
    buy: {
      available: true, vendor_id: "10000", quantity: 250, total: 1000, currency: "EUR",
      arrives: "2026-12-09", in_time: true, helps: true, over_limit: false,
    },
  },
};

test("a decision card shows the options and records an expedite choice", async ({ page }) => {
  let decided = false;
  let sent;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      sent = { path, body: request.postDataJSON() };
      decided = true;
      return route.fulfill({ status: 200, headers: cors, json: card });
    }
    const others = {
      "/api/approvals": [], "/api/agents": [], "/api/external-context": { status: "unavailable", sources: [] },
      "/api/decision-cards": [decided ? { ...card, status: "decided", choice: "expedite", decided_by: "planner" } : card],
    };
    await route.fulfill({ status: 200, headers: cors, json: others[path] ?? {} });
  });

  await page.goto("/");
  await expect(page.getByRole("heading", { name: "SKU-4401: short 100 PCS from 2026-12-12" })).toBeVisible();
  await expect(page.getByText("covered again 2026-12-23, 11 day(s) short")).toBeVisible();
  await expect(page.getByText("250 PCS from vendor 10000, EUR 1000.00, arrives 2026-12-09")).toBeVisible();
  await page.getByLabel("cost").fill("850");
  await page.getByLabel("new arrival").fill("2026-12-11");
  await page.getByRole("button", { name: "Choose expedite" }).click();

  await expect(page.getByText("Recorded: expedite.", { exact: false })).toBeVisible();
  expect(sent).toEqual({
    path: "/api/decision-cards/c1/decision",
    body: { choice: "expedite", version: "v1", expedite_cost: "850", expedite_arrival: "2026-12-11" },
  });
});
