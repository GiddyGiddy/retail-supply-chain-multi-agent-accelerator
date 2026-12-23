import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const approval = {
  id: "live-1", title: "Replenishment proposal: 1928-S", summary: "For review", status: "approved",
  payload: { sku: "1928-S" }, created_at: "2026-12-01T12:00:00Z",
  dispatch: {
    reference: "IM-live-1", status: "created", approved_at: "2026-12-01T12:00:00Z",
    attempt: { started_at: "2026-12-01T12:00:00Z", outcome: "created", erp_order_id: "o1", erp_order_number: "PO-7" },
  },
};
const check = {
  id: "c1", checked_by: "approver", checked_at: "2026-12-02T12:00:00Z",
  result: {
    verdict: "differs", order_number: "PO-7", item_number: "1928-S",
    findings: [{
      field: "unit_price", level: "differs", message: "The price is higher by 4.9%.",
      ordered: "EUR 43.10", confirmed: "EUR 45.20", quote: "EUR 4,520.00 per 100",
    }],
  },
};

test("a pasted confirmation is checked and the differences stay with the proposal", async ({ page }) => {
  let saved = null;
  let sent;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      sent = { path, body: request.postDataJSON() };
      saved = check;
      return route.fulfill({ status: 201, headers: cors, json: check });
    }
    const json = path === "/api/sandbox/dispatch-target"
      ? { environment: "InventarMind_BC", company_id: "company-1", vendor_confirmation: true }
      : [{ ...approval, confirmation: saved }];
    await route.fulfill({ status: 200, headers: cors, json });
  });

  await page.goto("/approvals");
  await page.getByRole("button", { name: "Check vendor confirmation" }).click();
  await expect(page.getByText("sent to the AI model", { exact: false })).toBeVisible();
  await page.getByRole("textbox").fill("We confirm 96 pieces at EUR 4,520.00 per 100.");
  await page.getByRole("button", { name: "Compare with draft order" }).click();

  await expect(page.getByText("The confirmation differs from the order (PO-7)")).toBeVisible();
  await expect(page.getByText("Order: EUR 43.10. Supplier: EUR 45.20.", { exact: false })).toBeVisible();
  expect(sent).toEqual({
    path: "/api/approvals/live-1/vendor-confirmation",
    body: { text: "We confirm 96 pieces at EUR 4,520.00 per 100." },
  });
});
