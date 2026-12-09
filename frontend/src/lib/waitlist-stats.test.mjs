import assert from "node:assert/strict";
import test from "node:test";
import { statsView } from "./waitlist-stats.ts";

const counts = (t, a, b) => ({ total_signups: t, signups_last_7_days: a, signups_last_30_days: b });

test("loading until data or an error arrives", () => {
  assert.deepEqual(statsView(null, null), { kind: "loading" });
});

test("error wins and carries the message", () => {
  assert.deepEqual(statsView(null, "boom"), { kind: "error", message: "boom" });
  assert.equal(statsView(counts(1, 1, 1), "boom").kind, "error");
});

test("zero signups is an empty state that still reports zeros", () => {
  assert.deepEqual(statsView(counts(0, 0, 0), null), { kind: "empty", counts: counts(0, 0, 0) });
});

test("success passes the real counts through", () => {
  assert.deepEqual(statsView(counts(24, 8, 17), null), { kind: "ready", counts: counts(24, 8, 17) });
});

test("malformed numbers degrade to zero, never NaN", () => {
  const v = statsView({ total_signups: undefined, signups_last_7_days: NaN, signups_last_30_days: -3 }, null);
  assert.deepEqual(v, { kind: "empty", counts: counts(0, 0, 0) });
});
