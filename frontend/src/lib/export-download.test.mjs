import assert from "node:assert/strict";
import test from "node:test";
import { exportErrorText, filenameFromDisposition } from "./export-download.ts";

test("each documented failure has its own clear message", () => {
  assert.match(exportErrorText(409, "release_mismatch", "x"), /could not be matched/);
  assert.match(exportErrorText(409, "no_release", "x"), /nothing to export/);
  assert.match(exportErrorText(413, null, "x"), /5 MB/);
  assert.match(exportErrorText(429, "export_rate_limited", "x"), /5 per hour/);
  assert.match(exportErrorText(429, null, "x"), /wait a minute/);
  assert.doesNotMatch(exportErrorText(429, null, "x"), /per hour/);
  assert.match(exportErrorText(503, null, "x"), /not available/);
  assert.match(exportErrorText(0, "network", "Offline."), /Offline\. Nothing was downloaded/);
});

test("filename comes from a safe Content-Disposition, else the fallback", () => {
  assert.equal(filenameFromDisposition('attachment; filename="tiffo-v3.zip"', "f.zip"), "tiffo-v3.zip");
  assert.equal(filenameFromDisposition('attachment; filename="../evil.zip"', "f.zip"), "f.zip");
  assert.equal(filenameFromDisposition(null, "f.zip"), "f.zip");
});
