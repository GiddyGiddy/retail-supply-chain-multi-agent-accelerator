import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};

test("replenishment shows what was proposed and why an item was skipped", async ({ page }) => {
  const others = {
    "/api/approvals": [], "/api/agents": [], "/api/external-context": { status: "unavailable", sources: [] },
    "/api/replenishment/status": { scheduled: true, interval_hours: 6, last_run: null },
    "/api/replenishment/evaluate": {
      status: "ok", reason: null, results: [
        { sku: "1000", outcome: "proposed", quantity: 40, message: "Recommend ordering 40 units." },
        { sku: "2000", outcome: "skipped", quantity: null, message: "The item is blocked in Business Central." },
      ],
    },
  };
  await page.route(`${api}/**`, async (route) => {
    const path = new URL(route.request().url()).pathname;
    await route.fulfill({ status: 200, headers: cors, json: others[path] ?? {} });
  });
  await page.goto("/");
  await expect(page.getByText("Scheduled every 6 hour(s).")).toBeVisible();
  await page.getByRole("button", { name: "Evaluate replenishment" }).click();

  await expect(page.getByText("1000: proposed")).toBeVisible();
  await expect(page.getByText("The item is blocked in Business Central.")).toBeVisible();
});
