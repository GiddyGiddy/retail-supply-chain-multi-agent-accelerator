import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};

test("a supply risk question shows the risks with the facts they rest on", async ({ page }) => {
  let sent;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    const path = new URL(request.url()).pathname;
    if (path === "/api/agents/questions") {
      sent = request.postDataJSON();
      return route.fulfill({ status: 200, headers: cors, json: {
        status: "answered", message: "Vendor 10000 would deliver too late.", snapshot_fetched_at: null,
        risks: [{ level: "high", title: "Late delivery", detail: "Stock runs out first.", sources: ["timing"] }],
        facts: [{ id: "timing", text: "Vendor 10000 would deliver after stock is used up." }],
        not_checked: ["Weather at the vendor or your warehouse."],
      } });
    }
    const others = {
      "/api/approvals": [], "/api/agents": [], "/api/external-context": { status: "unavailable", sources: [] },
    };
    await route.fulfill({ status: 200, headers: cors, json: others[path] ?? {} });
  });

  await page.goto("/");
  await page.getByLabel(/what do you want to know/).fill("What are the risks in ordering 1936-S?");
  await page.getByRole("button", { name: "Ask a question" }).click();

  const answer = page.locator(".supervisor-answer");
  await expect(answer.getByText("Vendor 10000 would deliver too late.")).toBeVisible();
  await expect(answer.getByRole("listitem").first()).toContainText("Late delivery");
  await expect(answer.getByRole("listitem").first()).toContainText("after stock is used up");
  await expect(answer.getByText("Not checked: Weather")).toBeVisible();
  expect(sent).toEqual({ question: "What are the risks in ordering 1936-S?" });
});
