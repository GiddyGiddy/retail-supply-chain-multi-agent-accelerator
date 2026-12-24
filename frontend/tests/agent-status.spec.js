import { expect, test } from "@playwright/test";

test("each agent is listed once with the state of every job", async ({ page }) => {
  await page.route("http://127.0.0.1:19876/api/**", (route) => {
    const responses = {
      "/api/health": { status: "ok" },
      "/api/agents": [{
        id: "procurement_vendor", name: "Procurement & Vendor", responsibility: "Prepares orders.",
        functions: [{ name: "Vendor confirmation check", mode: "llm" }, { name: "Supplier negotiation", mode: "off" }],
      }],
      "/api/approvals": [], "/api/external-context": { status: "unavailable", sources: [] },
    };
    return route.fulfill({
      headers: { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "content-type" },
      json: responses[new URL(route.request().url()).pathname] ?? {},
    });
  });
  await page.goto("/");

  const jobs = page.getByRole("list", { name: "Procurement & Vendor jobs" }).getByRole("listitem");
  await expect(jobs).toHaveText(["Vendor confirmation checkLLM active", "Supplier negotiationOff"]);
});
