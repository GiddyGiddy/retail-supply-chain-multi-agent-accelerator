import { expect, test } from "@playwright/test";

const api = "http://127.0.0.1:19876/api";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "content-type",
};
const manifest = {
  id: "pk-1", source_type: "supplier_asn", source_name: "VEND", manifest_id: "M-1", revision: 1,
  status: "active", line_count: 1, received_at: "2026-12-01T08:00:00Z",
};
const line = {
  id: "l1", source_allocation_id: "A-1", po_number: "106001", po_line_no: 10000, item_sku: "1000",
  allocated_qty: "300.000000000000", uom: "PCS", master_bol: "MAEU1", tracking_number: null,
  container_number: "MSKU1", sscc: null, tracker_provider: "terminal49", status: "unverified",
  shipment_reference: null, resolution_status: "unresolved", resolution_reason: "not_found",
  validation_reasons: ["shipment_unresolved"],
};

async function mock(page, onPost) {
  const posts = [];
  let stored = [];
  await page.route(`${api}/**`, async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers: cors });
    if (request.method() === "POST") {
      posts.push({ path, body: request.postData() && JSON.parse(request.postData()) });
      const reply = onPost?.(path) ?? {
        json: path.endsWith("/validate")
          ? { snapshot_id: "s", lines: 1, by_status: { unverified: 1 } }
          : path.endsWith("/resolve") ? {} : manifest,
      };
      if (path === "/api/shipment-manifests" && !reply.status) stored = [manifest];
      return route.fulfill({ status: reply.status ?? 200, headers: cors, json: reply.json });
    }
    return route.fulfill({ status: 200, headers: cors, json: path.endsWith("/lines") ? [line] : stored });
  });
  await page.goto("/manifests");
  return posts;
}

test("a CSV manifest is submitted, resolved and validated with readable reasons", async ({ page }) => {
  const posts = await mock(page);
  await page.getByLabel("Source name").fill("VEND");
  await page.getByLabel("Manifest ID").fill("M-1");
  await page.getByLabel("CSV or JSON file").setInputFiles({
    name: "m.csv", mimeType: "text/csv", buffer: Buffer.from("allocation_id,po_number\nA-1,106001\n"),
  });
  await expect(page.getByLabel("Content")).toHaveValue(/allocation_id/);
  await page.getByRole("button", { name: "Submit manifest" }).click();
  await page.getByRole("button", { name: "Resolve and validate", exact: true }).click();

  await expect(page.getByText("0 of 1 current line(s) verified.")).toBeVisible();
  await expect(page.getByText("no tracked shipment found yet")).toBeVisible();
  await expect(page.getByText("300 PCS")).toBeVisible();
  expect(posts.map((post) => post.path)).toEqual([
    "/api/shipment-manifests", "/api/shipment-manifests/pk-1/resolve", "/api/shipment-manifests/validate",
  ]);
  expect(posts[0].body).toMatchObject({
    source_type: "supplier_asn", source_name: "VEND", manifest_id: "M-1", revision: 1,
    csv: "allocation_id,po_number\nA-1,106001\n",
  });

  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByText("Cancelled M-1.")).toBeVisible();
  expect(posts.at(-1).body).toMatchObject({ manifest_id: "M-1", revision: 2, status: "cancelled" });
});

test("a JSON document is sent as a manifest and validation errors are readable", async ({ page }) => {
  const posts = await mock(page, () => ({
    status: 422, json: { detail: [{ loc: ["body", "source_name"], msg: "String is too long" }] },
  }));
  await page.getByLabel("Source name").fill("VEND");
  await page.getByLabel("Content").fill('{"manifest_id": "M-9"}');
  await page.getByRole("button", { name: "Submit manifest" }).click();

  await expect(page.getByRole("alert")).toHaveText("source_name: String is too long");
  expect(posts[0].body.manifest).toEqual({ manifest_id: "M-9" });
  expect(posts[0].body.csv).toBeUndefined();
});
