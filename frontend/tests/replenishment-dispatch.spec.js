import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const approval = {
  id: "live-1", title: "Replenishment proposal: 1928-S", summary: "For review", status: "approved",
  payload: {
    planning_snapshot_id: "s1", sku: "1928-S", selected_vendor_id: "10000", reorder_quantity: 96,
    unit_cost: 43.1, total_estimated_cost: 4137.6, cost_currency: "EUR", unit_of_measure: "STÜCK",
  },
  created_at: "2026-12-01T12:00:00Z",
  dispatch: { reference: "IM-live-1", status: "held", approved_at: "2026-12-01T12:00:00Z", attempt: null },
};

for (const enabled of [true, false]) {
  test(`a replenishment proposal ${enabled ? "can" : "cannot"} be sent when sending is ${enabled ? "on" : "off"}`, async ({ page }) => {
    await page.route(`${api}/**`, async (route) => {
      const path = new URL(route.request().url()).pathname;
      const json = path === "/api/sandbox/dispatch-target"
        ? { environment: "InventarMind_BC", company_id: "company-1", replenishment_dispatch: enabled }
        : [approval];
      await route.fulfill({ status: 200, headers: cors, json });
    });
    await page.goto("/approvals");
    await expect(page.getByText("PO handoff: held", { exact: false })).toBeVisible();
    const button = page.getByRole("button", { name: "Send draft to Business Central sandbox" });
    await expect(button).toHaveCount(enabled ? 1 : 0);
    if (!enabled) return;

    page.once("dialog", async (dialog) => {
      expect(dialog.message()).toContain("InventarMind_BC, company ID: company-1");
      expect(dialog.message()).toContain("item 1928-S, 96 STÜCK at EUR 43.10 each (EUR 4137.60 before tax)");
      expect(dialog.message()).toContain("will not release or post");
      await dialog.dismiss();
    });
    await button.click();
  });
}
