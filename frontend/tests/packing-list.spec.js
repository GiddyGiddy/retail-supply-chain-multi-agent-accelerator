import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const csv = "allocation_id,po_number,po_line_no\nA-1,106032,20000\n";

test("a packing list PDF fills the manifest form without storing anything", async ({ page }) => {
  const posts = [];
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      posts.push({ path, body: request.postDataJSON() });
      return route.fulfill({ status: 200, headers: cors, json: {
        csv, document_number: "PL-7", warnings: ["Row 1: fill in master_bol_or_tracking."],
      } });
    }
    const json = path === "/api/shipment-manifests/draft" ? { enabled: true } : [];
    await route.fulfill({ status: 200, headers: cors, json });
  });

  await page.goto("/manifests");
  await page.getByLabel("PDF file").setInputFiles({
    name: "list.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-test"),
  });
  await page.getByRole("button", { name: "Draft manifest rows" }).click();

  await expect(page.getByLabel("Content")).toHaveValue(csv);
  await expect(page.getByLabel("Manifest ID")).toHaveValue("PL-7");
  await expect(page.getByText("Row 1: fill in master_bol_or_tracking.")).toBeVisible();
  expect(posts).toEqual([{
    path: "/api/shipment-manifests/draft",
    body: { pdf_base64: Buffer.from("%PDF-test").toString("base64") },
  }]);
});
