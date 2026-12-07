// One place that turns the facts the API returns into ONE deployment state for the Website
// Launch page. No new backend states: every phase below is derived from fields that exist
// (business.status, business.pipeline, site.versions[].status, deployments[].status,
// site.live_version / verification_level). Missing, stale or contradictory data is `unknown`,
// never `live`.
//
// Four concepts stay separate and are never merged into one label:
//   1. business pipeline status   (business.status)
//   2. worker execution            (business.pipeline.in_progress)
//   3. release / attempt status    (site.versions[].status, deployments[].status)
//   4. public verification         (site.verification_level, belongs to site.live_version only)
//
// Pure TypeScript with type-only imports so `node --test` can run it.

import type { Business } from "./api";
import type { Deployment, Site } from "./sites-api";

export type DeployPhase =
  | "ready" // claimed, deployment not requested yet
  | "queued"
  | "generating"
  | "publishing"
  | "verifying"
  | "live" // deployed AND publicly verified
  | "deployed_unverified" // deployed, but verification is only local/simulated
  | "failed"
  | "unknown" // data missing, stale or contradictory
  | "not_applicable"; // business is not in a deployment-related state

export type Tone = "neutral" | "progress" | "success" | "warning" | "error";

export interface Banner { tone: "info" | "success" | "warn" | "error"; title: string; text: string }

// What verification says about which release. `current` only ever describes the release that
// is serving now; `earlier` is an older release that stays in place while a newer one is not
// (or not successfully) deployed. It is never shown as proof about the newer release.
export type VerificationKind = "current" | "earlier" | "none" | "inconsistent";

export interface VerificationView {
  kind: VerificationKind;
  version: number | null; // the exact release the level belongs to
  level: string | null;
  reachable: boolean;
  text: string; // one sentence for the Verification section
}

export interface DeployView {
  phase: DeployPhase;
  label: string;
  description: string;
  tone: Tone;
  banner: Banner | null; // the ONLY banner the page may show for deployment state
  showSuccessBanner: boolean;
  verification: VerificationView;
  currentVersion: number | null; // set only for live / deployed_unverified
  pendingVersion: number | null; // release being built/published/failed, when known
}

export interface DeployInput {
  business: Pick<Business, "status" | "pipeline">;
  site: Site | null;
  deployments: Deployment[];
  loaded: boolean;
}

const LIVE_LIKE = ["LIVE", "TESTING", "IMPROVING", "DONE"];

// Verification level and reachability must agree: reachable only for `public`.
export const levelContradictsReachability = (level: string | null, reachable: boolean): boolean =>
  (reachable && level !== "public") || (!reachable && level === "public");

const NONE: VerificationView = {
  kind: "none", version: null, level: null, reachable: false, text: "No release has been verified yet.",
};

const LEVEL_TEXT: Record<string, string> = {
  public: "the address resolved, and fetching it over HTTPS returned exactly this release",
  local: "the release files were checked on the server only; this says nothing about internet reachability",
  simulated: "a simulated check; nothing real was published",
};

function describeLevel(level: string | null): string {
  return (level && LEVEL_TEXT[level]) || (level ? `unrecognised level “${level}”` : "no recorded verification");
}

// The verification that belongs to the release the site calls live. Returns `inconsistent` when
// the API's own fields disagree, and checks the verified attempt matches that exact version.
function liveVerification(site: Site, deployments: Deployment[], asEarlier: boolean): VerificationView {
  const version = site.live_version;
  const level = site.verification_level;
  if (version === null) return NONE;
  if (levelContradictsReachability(level, site.publicly_reachable)) {
    return { kind: "inconsistent", version, level, reachable: site.publicly_reachable, text: `Version ${version}: the server's verification data is inconsistent, so it is not treated as verified.` };
  }
  if (level === null) {
    return { kind: "none", version, level, reachable: false, text: `Version ${version} has no recorded verification.` };
  }
  // The level must come from a verified attempt for THIS version when attempts are available.
  const forVersion = deployments.filter((d) => d.version === version);
  if (forVersion.length > 0 && !forVersion.some((d) => d.status === "verified" && d.verification_level === level)) {
    return { kind: "inconsistent", version, level, reachable: false, text: `Version ${version}: no verified deployment attempt matches the reported level, so it is not treated as verified.` };
  }
  const base = `Version ${version}: ${describeLevel(level)}.`;
  return {
    kind: asEarlier ? "earlier" : "current",
    version, level, reachable: site.publicly_reachable,
    text: asEarlier ? `Earlier release. ${base} It says nothing about the newer release.` : base,
  };
}

const newest = <T,>(xs: T[], key: (x: T) => number): T | undefined =>
  xs.reduce<T | undefined>((best, x) => (best === undefined || key(x) > key(best) ? x : best), undefined);

export function deployView({ business, site, deployments, loaded }: DeployInput): DeployView {
  const status = business.status;
  const make = (p: Omit<DeployView, "showSuccessBanner" | "currentVersion" | "pendingVersion" | "verification"> &
    Partial<Pick<DeployView, "currentVersion" | "pendingVersion" | "verification">>): DeployView => ({
    currentVersion: null, pendingVersion: null, verification: NONE, ...p,
    showSuccessBanner: p.phase === "live" && p.banner?.tone === "success",
  });

  const unknown = (text: string, verification: VerificationView = NONE): DeployView =>
    make({
      phase: "unknown", label: "Status unconfirmed", description: text, tone: "warning", verification,
      banner: { tone: "warn", title: "Deployment status can't be confirmed", text },
    });

  if (status === "DOMAIN_PENDING") {
    return make({ phase: "ready", label: "Not deployed yet", description: "Your name is claimed. Deployment has not been requested.", tone: "neutral", banner: null });
  }

  // Earlier release context for any state where a newer release is pending or failed.
  const earlier = (): VerificationView =>
    site && site.live_version !== null ? liveVerification(site, deployments, true) : NONE;

  if (status === "DEPLOYING") {
    const p = business.pipeline;
    if (!p.in_progress) {
      return make({
        phase: "queued", label: "Queued", tone: "progress", banner: null, verification: earlier(),
        description: "Request accepted. Waiting for a worker to start. Nothing is live yet.",
      });
    }
    if (!loaded || site === null) {
      return unknown("A worker is running your deployment, but the release details are still loading.");
    }
    // Releases that already finished (or were replaced) are not the one being deployed now.
    const inFlight = site.versions.filter((v) => !["deployed", "superseded", "rolled_back"].includes(v.status));
    const latestVersion = newest(inFlight, (v) => v.version);
    const floor = site.live_version ?? 0;
    const latestAttempt = newest(
      deployments.filter((d) => (latestVersion ? d.version === latestVersion.version : d.version > floor)),
      (d) => d.attempt,
    );
    const pending = latestVersion?.version ?? latestAttempt?.version ?? null;
    const verification = earlier();
    const base = { tone: "progress" as const, banner: null, verification, pendingVersion: pending };
    if (latestAttempt && (latestAttempt.status === "activated" || latestAttempt.status === "verified")) {
      return make({ ...base, phase: "verifying", label: "Verifying", description: "The release is active. Public reachability and release identity are being checked. Nothing is confirmed yet." });
    }
    if (latestAttempt?.status === "started" || (latestVersion && ["draft", "built", "failed"].includes(latestVersion.status))) {
      return make({ ...base, phase: "publishing", label: "Publishing", description: "The release is being prepared and activated at your address. Nothing is live yet." });
    }
    return make({ ...base, phase: "generating", label: "Generating", description: "Your website content and release are being generated. Nothing is live yet." });
  }

  if (status === "FAILED") {
    if (business.pipeline.failed_stage !== "DEPLOYING") {
      return make({ phase: "not_applicable", label: "Not deployed", description: "The business failed before or outside website deployment.", tone: "neutral", banner: null });
    }
    const failedAttempt = newest(deployments.filter((d) => d.error), (d) => Date.parse(d.started_at) || 0);
    const error = business.pipeline.last_error ?? failedAttempt?.error ?? null;
    const failedVersion = site ? newest(site.versions.filter((v) => v.status === "failed"), (v) => v.version)?.version ?? failedAttempt?.version ?? null : failedAttempt?.version ?? null;
    return make({
      phase: "failed", label: "Failed", tone: "error", verification: earlier(), pendingVersion: failedVersion,
      description: "The deployment did not finish. The release that failed is not live.",
      banner: { tone: "error", title: "Deployment failed", text: error ?? "The deployment failed, and the server gave no further detail." },
    });
  }

  if (LIVE_LIKE.includes(status)) {
    if (!loaded || site === null) return unknown("The business is marked live, but the release details are still loading.");
    // site.status is a copy of the business status taken when /site was read. A mismatch means
    // the site data predates this status, so it cannot vouch for the current release.
    if (site.status !== status) return unknown("Refreshing release details. Nothing is confirmed until they load.");
    if (site.live_version === null) return unknown("The business is marked live, but the server reports no deployed release.");
    const v = liveVerification(site, deployments, false);
    if (v.kind === "inconsistent") return unknown(v.text, v);
    if (v.kind === "none") return unknown(v.text, v);
    if (v.level === "public") {
      return make({
        phase: "live", label: "Live", tone: "success", verification: v, currentVersion: v.version,
        description: `Version ${v.version} is deployed and verified as publicly reachable.`,
        banner: { tone: "success", title: "Your website is live", text: `Version ${v.version} is deployed and verified as publicly reachable.` },
      });
    }
    const simulated = v.level === "simulated";
    const text = simulated
      ? `Version ${v.version} was deployed by a simulated check. Nothing real was published.`
      : `Version ${v.version} was verified locally only. It has not been confirmed reachable from the internet.`;
    return make({
      phase: "deployed_unverified", label: simulated ? "Simulated deployment" : "Deployed, not publicly verified",
      tone: "warning", verification: v, currentVersion: v.version, description: text,
      banner: { tone: "info", title: simulated ? "Simulated deployment" : "Deployed, not publicly verified", text },
    });
  }

  return make({ phase: "not_applicable", label: "Not deployed", description: "No website deployment applies to this business yet.", tone: "neutral", banner: null });
}
