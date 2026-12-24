import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const approval = {
  id: "a1", title: "Replenishment proposal: SKU-1", summary: "Order check: SO-2.", status: "pending",
  created_at: "2026-12-24T10:00:00Z", dispatch: null,
  payload: {
    sku: "SKU-1", unit_of_measure: "PCS",
    brief: { text: "Open orders outrun stock.", source: "llm" },
    demand_check: {
      standard_quantity: 100, adjusted_quantity: 70, choice_required: true,
      flags: [{
        order_number: "SO-2", quantity: 30, same_as: "SO-1", source: "llm",
        label: "possible mistake or duplicate", reason: "Entered twice a minute apart.",
      }],
    },
  },
};

test("a flagged order has to be decided before the proposal can be approved", async ({ page }) => {
  let sent;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      sent = request.postDataJSON();
      return route.fulfill({ status: 200, headers: cors, json: approval });
    }
    const path = new URL(request.url()).pathname;
    await route.fulfill({ status: 200, headers: cors, json: path === "/api/approvals" ? [approval] : {} });
  });

  await page.goto("/approvals");
  await expect(page.getByText("Why: Open orders outrun stock. Worded by the agent", { exact: false })).toBeVisible();
  await expect(page.getByText("SO-2 (30 PCS): possible mistake or duplicate, per the agent.")).toBeVisible();
  const approve = page.getByRole("button", { name: "Approve" });
  await expect(approve).toBeDisabled();
  await page.getByRole("radio", { name: "Adjusted for these orders: 70 PCS" }).check();
  await approve.click();
  await expect.poll(() => sent).toEqual({ decision: "approved", quantity_choice: "adjusted" });
});
