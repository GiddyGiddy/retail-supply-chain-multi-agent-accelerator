import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const proposal = {
  id: "a1", title: "Replenishment proposal: SKU-1000", summary: "Buy 80.", status: "pending",
  created_at: "2026-12-12T10:00:00Z", dispatch: null,
  payload: { policy_lessons: [{ statement: "Approver capped orders of SKU-1000 at 50 PCS (2 times)." }] },
};
const lesson = {
  id: "l1", statement: "Approver capped orders of SKU-1000 at 50 PCS (2 times).", status: "active",
  contrary: 0, evidence: [{}, {}], retracted_by: null,
};

test("a rejection can carry a reason and a lesson can be retracted", async ({ page }) => {
  const posts = [];
  let retracted = false;
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      posts.push({ path, body: request.postDataJSON() });
      retracted = path.startsWith("/api/policy-lessons");
      return route.fulfill({ status: 200, headers: cors, json: {} });
    }
    const others = {
      "/api/approvals": [proposal], "/api/agents": [],
      "/api/external-context": { status: "unavailable", sources: [] },
      "/api/sandbox/dispatch-target": { environment: "Sandbox", company_id: "c", policy_memory: true },
      "/api/policy-lessons": {
        lessons: [retracted ? { ...lesson, status: "retracted", retracted_by: "planner" } : lesson], observations: [],
      },
    };
    await route.fulfill({ status: 200, headers: cors, json: others[path] ?? {} });
  });

  const targetLoaded = page.waitForResponse(`${api}/sandbox/dispatch-target`);
  await page.goto("/approvals");
  await targetLoaded;
  await expect(page.getByText("From past decisions: Approver capped orders of SKU-1000 at 50 PCS")).toBeVisible();
  page.once("dialog", (dialog) => dialog.accept("Never more than 50"));
  await page.getByRole("button", { name: "Reject" }).click();
  await expect(page.getByText("Proposal rejected.")).toBeVisible();

  await page.goto("/");
  await page.getByRole("button", { name: "Retract" }).click();
  await expect(page.getByText("Retracted by planner:")).toBeVisible();
  expect(posts).toEqual([
    { path: "/api/approvals/a1/decision", body: { decision: "rejected", notes: "Never more than 50" } },
    { path: "/api/policy-lessons/l1/status", body: { status: "retracted" } },
  ]);
});
