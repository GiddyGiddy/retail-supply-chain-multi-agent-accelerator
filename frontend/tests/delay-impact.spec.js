import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};

test("delay impact shows affected orders and says what was not assessed", async ({ page }) => {
  await page.route(`${api}/**`, async (route) => {
    const path = new URL(route.request().url()).pathname;
    const others = {
      "/api/approvals": [], "/api/agents": [], "/api/external-context": { status: "unavailable", sources: [] },
    };
    const json = path !== "/api/delay-impacts" ? others[path] ?? {} : {
      status: "ok", reason: null, snapshot_fetched_at: "2026-12-01T08:00:00Z", inbound_buffer_days: 3,
      items: [{
        item_number: "SKU-4401", unit: "PCS", on_hand: "100", at_risk: true, first_short_date: "2026-12-12",
        delay_short_quantity: "130", already_short_quantity: "30", covered_again_on: "2026-12-23",
        late_lines: [{
          po_number: "PO-2026-1042", po_line_no: 10000, quantity: "300", expected_date: "2026-12-10",
          revised_date: "2026-12-23", carrier_eta: "2026-12-20", shipment_provider: "terminal49",
          shipment_reference: "02b1bd6f", source_name: "VEND", manifest_id: "M-1", revision: 1,
        }],
        affected_sales: [{ order_number: "SO-1001", line_no: 10000, due_date: "2026-12-12", short_quantity: "130" }],
        local_shortages: [{
          location_code: "HAUPT", short_quantity: "90", first_short_date: "2026-12-12", uncovered_quantity: "10",
          suggestions: [{ from_location: "OST", quantity: "80", transit_days: 3, arrives: "2026-12-05", in_time: true }],
        }],
        warnings: [],
        projection: {
          horizon_days: 14, weekly_forecast: "20", safety_stock: "50", below_safety_from: "2026-12-10",
          stockout_from: "2026-12-12", recovers_on: "2026-12-23", bridge_quantity: "180",
          trajectory: "temporary_bridge_gap",
          weeks: [{ start: "2026-12-03", receipts: "0", orders: "130", forecast: "0", lowest: "-30", end: "-30" }],
        },
      }],
      skipped: [{ po_number: "PO-2026-1045", po_line_no: 10000, item_number: "SKU-9912", reason: "no_current_eta" }],
      caveats: ["Stock is company-wide."],
    };
    await route.fulfill({ status: 200, headers: cors, json });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Check delay impact" }).click();

  await expect(page.getByRole("heading", { name: "SKU-4401: short 130 PCS from 2026-12-12" })).toBeVisible();
  await expect(page.getByText("SO-1001 line 10000, due 2026-12-12: 130 PCS short")).toBeVisible();
  await expect(page.getByText("1 manifest line(s) could not be assessed.")).toBeVisible();
  await expect(page.getByText("Consider a transfer of 80 PCS from OST: 3 day(s), arrives 2026-12-05")).toBeVisible();
  await expect(page.getByText("10 PCS cannot be covered from spare stock at another location.")).toBeVisible();
  await expect(page.getByText(
    "below safety stock from 2026-12-10, out of stock from 2026-12-12; short by up to 180 PCS. "
    + "A temporary gap: it recovers on 2026-12-23",
  )).toBeVisible();
  await page.getByText("By week, over 14 days").click();
  await expect(page.getByRole("row", { name: "2026-12-03 0 130 0 -30 -30" })).toBeVisible();
  if (process.env.SCREENSHOT_PATH) {
    await page.getByRole("button", { name: "Check delay impact" }).locator("xpath=ancestor::section")
      .screenshot({ path: process.env.SCREENSHOT_PATH });
  }
});
