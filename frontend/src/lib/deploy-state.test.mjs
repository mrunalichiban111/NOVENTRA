import assert from "node:assert/strict";
import test from "node:test";
import { deployView, levelContradictsReachability } from "./deploy-state.ts";

const pipeline = (o = {}) => ({ in_progress: true, failed_stage: null, last_error: null, retryable: true, attempts: 1, max_attempts: 3, ...o });
const ver = (version, status) => ({ version, status, error: null });
const att = (version, attempt, status, o = {}) => ({
  id: `${version}-${attempt}`, version, attempt, status, verification_level: null, publicly_reachable: false,
  error: null, started_at: `2026-01-0${attempt}T00:00:00Z`, ...o,
});
const site = (o = {}) => ({
  status: "DEPLOYING", live_version: null, verification_level: null, publicly_reachable: false, versions: [], ...o,
});
const view = (status, p, s, d = [], loaded = true) =>
  deployView({ business: { status, pipeline: pipeline(p) }, site: s, deployments: d, loaded });

const verifiedV1 = att(1, 1, "verified", { verification_level: "public", publicly_reachable: true });
const liveSite = (o = {}) => site({ status: "LIVE", live_version: 1, verification_level: "public", publicly_reachable: true, versions: [ver(1, "deployed")], ...o });

test("queued: no worker holds the job", () => {
  const v = view("DEPLOYING", { in_progress: false }, site());
  assert.equal(v.phase, "queued");
  assert.equal(v.showSuccessBanner, false);
  assert.equal(v.banner, null);
});

test("generating: worker running, no release record yet / generating release", () => {
  assert.equal(view("DEPLOYING", {}, site()).phase, "generating");
  assert.equal(view("DEPLOYING", {}, site({ versions: [ver(1, "generating")] })).phase, "generating");
});

test("publishing: content built or attempt started", () => {
  assert.equal(view("DEPLOYING", {}, site({ versions: [ver(1, "built")] })).phase, "publishing");
  assert.equal(view("DEPLOYING", {}, site({ versions: [ver(1, "built")] }), [att(1, 1, "started")]).phase, "publishing");
});

test("verifying: attempt activated", () => {
  const v = view("DEPLOYING", {}, site({ versions: [ver(1, "built")] }), [att(1, 1, "activated")]);
  assert.equal(v.phase, "verifying");
  assert.equal(v.showSuccessBanner, false);
});

test("live: deployed and publicly verified for that exact version", () => {
  const v = view("LIVE", { in_progress: false }, liveSite(), [verifiedV1]);
  assert.equal(v.phase, "live");
  assert.equal(v.showSuccessBanner, true);
  assert.equal(v.currentVersion, 1);
  assert.equal(v.verification.kind, "current");
  assert.equal(v.verification.version, 1);
});

test("local or simulated verification is deployed but never a success banner", () => {
  for (const level of ["local", "simulated"]) {
    const v = view("LIVE", {}, liveSite({ verification_level: level, publicly_reachable: false }),
      [att(1, 1, "verified", { verification_level: level })]);
    assert.equal(v.phase, "deployed_unverified");
    assert.equal(v.showSuccessBanner, false);
    assert.notEqual(v.banner.tone, "success");
  }
});

test("failed: error shown, earlier release never presented as current", () => {
  const v = view("FAILED", { failed_stage: "DEPLOYING", last_error: "Health check failed." },
    liveSite({ status: "FAILED", versions: [ver(1, "deployed"), ver(2, "failed")] }),
    [verifiedV1, att(2, 1, "failed", { error: "x" })]);
  assert.equal(v.phase, "failed");
  assert.equal(v.banner.text, "Health check failed.");
  assert.equal(v.showSuccessBanner, false);
  assert.equal(v.verification.kind, "earlier");
  assert.equal(v.verification.version, 1);
  assert.equal(v.pendingVersion, 2);
});

test("failed with no earlier release: nothing verified, fallback error text", () => {
  const v = view("FAILED", { failed_stage: "DEPLOYING" }, site({ status: "FAILED", versions: [ver(1, "failed")] }), []);
  assert.equal(v.verification.kind, "none");
  assert.ok(v.banner.text.length > 0);
});

test("older verified release while a newer deployment is pending is not live", () => {
  for (const [versions, atts, phase] of [
    [[ver(1, "deployed")], [verifiedV1], "generating"],
    [[ver(1, "deployed"), ver(2, "generating")], [verifiedV1], "generating"],
    [[ver(1, "deployed"), ver(2, "built")], [verifiedV1, att(2, 1, "started")], "publishing"],
    [[ver(1, "deployed"), ver(2, "built")], [verifiedV1, att(2, 1, "activated")], "verifying"],
  ]) {
    const v = view("DEPLOYING", {}, liveSite({ status: "DEPLOYING", versions }), atts);
    assert.equal(v.phase, phase);
    assert.equal(v.showSuccessBanner, false);
    assert.equal(v.verification.kind, "earlier");
    assert.equal(v.verification.version, 1);
    assert.equal(v.currentVersion, null);
  }
  const q = view("DEPLOYING", { in_progress: false }, liveSite({ status: "DEPLOYING" }), [verifiedV1]);
  assert.equal(q.phase, "queued");
  assert.equal(q.verification.kind, "earlier");
});

test("missing, stale or contradictory data is unknown, never live", () => {
  const cases = [
    view("LIVE", {}, null, [], false), // not loaded
    view("LIVE", {}, null, [], true), // no site
    view("LIVE", {}, liveSite({ live_version: null, versions: [] }), []), // live without a release
    view("LIVE", {}, liveSite({ status: "DEPLOYING" }), [verifiedV1]), // site predates status
    view("LIVE", {}, liveSite({ publicly_reachable: false }), [verifiedV1]), // public but not reachable
    view("LIVE", {}, liveSite({ verification_level: "local", publicly_reachable: true }), [verifiedV1]),
    view("LIVE", {}, liveSite({ verification_level: null, publicly_reachable: false }), []), // no verification
    view("LIVE", {}, liveSite(), [att(1, 1, "verified", { verification_level: "local" })]), // attempt disagrees
    view("LIVE", {}, liveSite(), [att(1, 1, "failed")]), // no verified attempt for this version
    view("DEPLOYING", {}, null, [], false), // worker running, nothing loaded
  ];
  for (const v of cases) {
    assert.equal(v.phase, "unknown");
    assert.equal(v.showSuccessBanner, false);
  }
});

test("verification of another version does not vouch for the live one", () => {
  const v = view("LIVE", {}, liveSite({ live_version: 2, versions: [ver(1, "superseded"), ver(2, "deployed")] }),
    [verifiedV1, att(2, 1, "failed")]);
  assert.equal(v.phase, "unknown");
});

test("failure outside deployment and DOMAIN_PENDING are not deployment states", () => {
  assert.equal(view("FAILED", { failed_stage: "PREMORTEM" }, null, [], false).phase, "not_applicable");
  assert.equal(view("DOMAIN_PENDING", {}, null, [], false).phase, "ready");
});

test("invariant: a success banner exists only for phase live, and never alongside another banner", () => {
  const all = [
    view("DOMAIN_PENDING", {}, site()),
    view("DEPLOYING", { in_progress: false }, site()),
    view("DEPLOYING", {}, site()),
    view("DEPLOYING", {}, site({ versions: [ver(1, "built")] })),
    view("DEPLOYING", {}, site({ versions: [ver(1, "built")] }), [att(1, 1, "activated")]),
    view("LIVE", {}, liveSite(), [verifiedV1]),
    view("LIVE", {}, liveSite({ verification_level: "local", publicly_reachable: false }), [att(1, 1, "verified", { verification_level: "local" })]),
    view("FAILED", { failed_stage: "DEPLOYING" }, site({ status: "FAILED" })),
    view("LIVE", {}, null, [], false),
  ];
  for (const v of all) {
    assert.equal(v.showSuccessBanner, v.phase === "live");
    if (v.banner?.tone === "success") assert.equal(v.phase, "live");
    if (v.banner?.tone === "error") assert.equal(v.phase, "failed");
    if (["queued", "generating", "publishing", "verifying"].includes(v.phase)) assert.equal(v.banner, null);
  }
});

test("level/reachability contradiction helper", () => {
  assert.equal(levelContradictsReachability("public", false), true);
  assert.equal(levelContradictsReachability("local", true), true);
  assert.equal(levelContradictsReachability("public", true), false);
  assert.equal(levelContradictsReachability(null, false), false);
});
