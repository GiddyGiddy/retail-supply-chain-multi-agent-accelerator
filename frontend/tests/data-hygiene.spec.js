import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const finding = {
  id: "h1", title: "Manifest M-1: SKU-9912 is in CTN but ordered in PCS", status: "open", severity: 1,
  evidence: { claimed: "5" }, choice: "convert_as_BOX", explanation: "BOX holds 12, matching the open 60.",
  source: "llm", closed_by: null,
  candidates: [
    { id: "convert_as_BOX", title: "Correct the manifest: read CTN as BOX (12 PCS)", csv: "allocation_id,uom\nA1,PCS" },
    { id: "ask_supplier", title: "Ask the supplier which unit the quantity is in" },
  ],
};

test("a hygiene finding shows the proposed fix and submits the correction", async ({ page }) => {
  let done = false;
  let sent;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      sent = { path, body: request.postDataJSON() };
      done = true;
      return route.fulfill({ status: 200, headers: cors, json: finding });
    }
    const others = {
      "/api/approvals": [], "/api/agents": [], "/api/external-context": { status: "unavailable", sources: [] },
      "/api/hygiene": {
        enabled: true, interval_hours: 24, last_run: null,
        findings: [done ? { ...finding, status: "resolved", closed_by: "planner" } : finding],
      },
    };
    await route.fulfill({ status: 200, headers: cors, json: others[path] ?? {} });
  });

  await page.goto("/");
  await expect(page.getByText("Proposed by the agent: Correct the manifest: read CTN as BOX")).toBeVisible();
  await expect(page.getByText("BOX holds 12, matching the open 60.")).toBeVisible();
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Submit as next revision" }).click();

  await expect(page.getByText("Revision submitted, resolved and validated.")).toBeVisible();
  expect(sent).toEqual({ path: "/api/hygiene/h1/apply", body: { candidate_id: "convert_as_BOX" } });
});
