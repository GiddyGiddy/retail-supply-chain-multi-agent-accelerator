import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};

test("a report can be added for vendors from the dashboard", async ({ page }) => {
  let sent;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      sent = request.postDataJSON();
      return route.fulfill({ status: 201, headers: cors, json: {} });
    }
    const path = new URL(request.url()).pathname;
    const others = {
      "/api/approvals": [], "/api/agents": [], "/api/external-context": { status: "unavailable", sources: [] },
    };
    await route.fulfill({ status: 200, headers: cors, json: others[path] ?? {} });
  });

  await page.goto("/");
  await page.getByText("Add a report").click();
  await page.getByLabel("Source").fill("Vendor mail");
  await page.getByLabel("Report text").fill("The plant closes next week.");
  await page.getByLabel("Valid until").fill("2027-01-31");
  await page.getByLabel("Vendor numbers").fill("10000, 20000");
  await page.getByLabel("Approved for use").check();
  await page.getByRole("button", { name: "Add report" }).click();

  await expect(page.getByText("Report added.")).toBeVisible();
  expect(sent).toMatchObject({
    source: "Vendor mail", text: "The plant closes next week.", expires_at: "2027-01-31T23:59:59Z",
    approved_and_sanitized: true, item_numbers: [], vendor_numbers: ["10000", "20000"],
  });
});
