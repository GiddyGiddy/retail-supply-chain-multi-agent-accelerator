import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const option = (key, title, extra) => ({
  key, title, over_limit: false, cost_change: 0, breaks: [],
  lines: [{ quantity: "300", unit_price: "5", expected_date: "2027-03-19" }],
  email: { subject: "Re: PO-7", body: `Draft ${key}` }, ...extra,
});
const reply = {
  id: "n1", round: 1, status: "awaiting_approval", po_number: "PO-7", sender: "sales@vendor.example",
  vendor_email: "orders@vendor.example", subject: "Re: PO-7", body: "We can ship 300 units on Tuesday.",
  error: null, version: "v1", offer: { questions: [] }, executed_option: null, executed_by: null, execution: null,
  simulation: { scenarios: [{ name: "Supplier's offer", breaks: [
    { order_number: "SO-2", line_no: 10000, units: "150", days_late: 5 },
  ] }] },
  options: [option("A", "Expedite only 150 units", { cost_change: 45 }), option("B", "Counter without a surcharge")],
  recommendation: { recommended: "A", rationale: "Keeps SO-2 on time.", questions: [], source: "llm" },
};

test("a supplier reply offers two counters and one click executes the edited one", async ({ page }) => {
  let done = false;
  let sent;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      sent = { path, body: request.postDataJSON() };
      done = true;
      return route.fulfill({ status: 200, headers: cors, json: { ...reply, execution: { email: "sent" } } });
    }
    const others = {
      "/api/approvals": [],
      "/api/negotiations": {
        enabled: true, send_enabled: true,
        cases: [done ? { ...reply, status: "executed", executed_option: "A", executed_by: "planner" } : reply],
      },
    };
    await route.fulfill({ status: 200, headers: cors, json: others[path] ?? {} });
  });

  await page.goto("/approvals");
  await expect(page.getByText("SO-2 line 10000: 150 units 5 day(s) late")).toBeVisible();
  await page.getByRole("textbox").first().fill("My wording");
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Update draft and send A" }).click();

  await expect(page.getByText("Draft updated and email sent.")).toBeVisible();
  expect(sent).toEqual({
    path: "/api/negotiations/n1/execute", body: { option: "A", version: "v1", email_body: "My wording" },
  });
});
