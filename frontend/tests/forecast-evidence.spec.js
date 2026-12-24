import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const approval = {
  id: "a2", title: "Replenishment proposal: SKU-1", summary: "Forecast evidence.", status: "pending",
  created_at: "2026-12-24T10:00:00Z", dispatch: null,
  payload: {
    sku: "SKU-1", unit_of_measure: "PCS",
    scenario: {
      extra_units: 28, quantities: { standard: 208 }, only_scenario: true,
      adjustments: [{
        level: "high", percent: 20, from: "2026-12-26", to: "2027-01-02", quote: "heatwave promotion",
        evidence: "Retail bulletin: Stores expect a heatwave promotion.", rationale: "More demand.",
      }],
    },
  },
};

test("a forecast increase shows its quote and has to be ticked when nothing else needs ordering", async ({ page }) => {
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
  await expect(page.getByText("+20% from 2026-12-26 to 2027-01-02: “heatwave promotion”", { exact: false }))
    .toBeVisible();
  const approve = page.getByRole("button", { name: "Approve" });
  await expect(approve).toBeDisabled();
  await page.getByRole("checkbox", { name: "Include the forecast increase: order 208 PCS" }).check();
  await approve.click();
  await expect.poll(() => sent).toEqual({ decision: "approved", include_forecast_increase: true });
});
