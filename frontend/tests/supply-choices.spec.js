import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const choice = { strategy: "VENDOR_PO", quantity: 40, lead_time_days: 5 };
const approval = {
  id: "a3", title: "Replenishment proposal: SKU-1", summary: "Short stock.", status: "pending",
  created_at: "2026-12-24T10:00:00Z", dispatch: null,
  payload: {
    sku: "SKU-1", unit_of_measure: "PCS", cost_currency: "EUR",
    sourcing_analysis: {
      needed_by: "2027-01-03", as_of: "2026-12-24",
      ranking: [
        { ...choice, source_id: "FAST", total_cost: 220, arrives: "2026-12-29", days_late: 0, shipping_mode: "air" },
        { ...choice, source_id: "CHEAP", total_cost: 120, arrives: "2027-01-13", days_late: 10 },
      ],
    },
  },
};

test("an approval compares the supply choices with the date stock runs out", async ({ page }) => {
  await page.route(`${api}/**`, async (route) => {
    const path = new URL(route.request().url()).pathname;
    await route.fulfill({
      status: 200, headers: { "Access-Control-Allow-Origin": "*" },
      json: path === "/api/approvals" ? [approval] : {},
    });
  });

  await page.goto("/approvals");
  await expect(page.getByText("Supply choices: stock runs out on 2027-01-03")).toBeVisible();
  await expect(page.getByRole("listitem").filter({ hasText: "vendor FAST" }))
    .toHaveText("40 PCS from vendor FAST by air, EUR 220.00, arrives 2026-12-29, in time (proposed)");
  await expect(page.getByRole("listitem").filter({ hasText: "vendor CHEAP" }))
    .toHaveText("40 PCS from vendor CHEAP, EUR 120.00, arrives 2027-01-13, 10 day(s) too late");
});

test("approval waits for a supply choice and sends the split", async ({ page }) => {
  const fast = { ...choice, source_id: "AIR", quantity: 40, total_cost: 1000, days_late: 0 };
  const slow = { ...choice, source_id: "SEA", total_cost: 400, days_late: 7, late_orders: [{ order_number: "SO-1" }], late_value: 900 };
  const split = { first: { ...fast, quantity: 10, total_cost: 250 }, rest: { ...slow, quantity: 30, total_cost: 300 }, total_cost: 550, late_orders: [] };
  const guarded = {
    ...approval,
    payload: {
      ...approval.payload,
      sourcing_analysis: {
        needed_by: "2027-01-03", ranking: [slow, fast],
        cost_guard: { on_time: fast, limit: 2, split, advice: { recommended: "split", reason: "Keeps SO-1 on time." } },
      },
    },
  };
  let sent;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    const headers = { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "content-type" };
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
    if (request.method() === "POST") {
      sent = request.postDataJSON();
      return route.fulfill({ status: 200, headers, json: guarded });
    }
    const path = new URL(request.url()).pathname;
    await route.fulfill({ status: 200, headers, json: path === "/api/approvals" ? [guarded] : {} });
  });

  await page.goto("/approvals");
  await expect(page.getByText("late: SO-1 (EUR 900.00 of sales)").first()).toBeVisible();
  await expect(page.getByText("Agent recommends the split: Keeps SO-1 on time.")).toBeVisible();
  const approve = page.getByRole("button", { name: "Approve" });
  await expect(approve).toBeDisabled();
  await page.getByRole("radio", { name: /^Split, EUR 550\.00/ }).check();
  await approve.click();

  await expect.poll(() => sent).toEqual({ decision: "approved", supply_choice: "split" });
});

