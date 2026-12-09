// Types and helpers for the M4B site routes (docs/api.md "Site deployment"). Shapes mirror the
// Pydantic models SiteOut, SiteVersionOut, DeploymentsList and DeployRequested in
// backend/app/api/schemas.py. Nothing is inferred or defaulted here.

import { ApiError, request } from "./api";
import { filenameFromDisposition } from "./export-download";

// How far the deployment was verified. These are separate from `publicly_reachable`, and from
// the business reaching LIVE.
export type VerificationLevel = "simulated" | "local" | "public";

export interface SiteVersion {
  version: number;
  status: string; // draft, generating, deployed, failed, abandoned, ...
  content_hash: string | null;
  artifact_hash: string | null;
  parent_version: number | null;
  generation_attempt: number;
  error: string | null;
  deployed_at: string | null;
  created_at: string;
}

export interface Site {
  business_id: string;
  status: string;
  host: string | null;
  url: string | null; // only once a version is live
  live_version: number | null;
  verification_level: VerificationLevel | null;
  publicly_reachable: boolean; // true only for `public` verification
  versions: SiteVersion[];
}

export interface Deployment {
  id: string;
  version: number;
  attempt: number;
  host: string;
  provider: string;
  status: string; // started, activated, verified, failed
  verification_level: VerificationLevel | null;
  publicly_reachable: boolean;
  error: string | null;
  checks: Record<string, unknown>[]; // shape not specified by the API; not rendered
  started_at: string;
  finished_at: string | null;
}

export interface Deployments { business_id: string; deployments: Deployment[] }

// 202 when accepted; 200 with changed=false when already DEPLOYING or LIVE.
export interface DeployRequested {
  business_id: string;
  status: string;
  host: string | null;
  changed: boolean;
}

const base = (id: string) => `/businesses/${id}`;

// The contract says these arrays are always present; default them anyway so an incomplete
// response degrades to "no history" instead of crashing the page.
export const getSite = async (id: string): Promise<Site> => {
  const s = await request<Site>(`${base(id)}/site`);
  return { ...s, versions: s.versions ?? [] };
};
export const getDeployments = async (id: string): Promise<Deployments> => {
  const d = await request<Deployments>(`${base(id)}/deployments`);
  return { ...d, deployments: d.deployments ?? [] };
};

// A write: only ever called from an explicit user click, never retried automatically.
export const requestDeploy = (id: string) =>
  request<DeployRequested>(`${base(id)}/deploy`, { method: "POST" });

// Aggregate waitlist counts only (no emails). Windows are UTC. Mirrors WaitlistStats in
// backend/app/api/schemas.py.
export interface WaitlistStats {
  business_id: string;
  total_signups: number;
  signups_last_7_days: number;
  signups_last_30_days: number;
}

export const getWaitlistStats = (id: string) => request<WaitlistStats>(`${base(id)}/waitlist/stats`);

// Downloads the live release as a ZIP. A write-free GET triggered only by a click; `version` pins
// the export to the release the page shows (the server answers 409 if it is no longer live).
export async function exportSiteZip(id: string, version: number): Promise<{ blob: Blob; filename: string }> {
  let res: Response;
  try {
    res = await fetch(`/api${base(id)}/site/export.zip?version=${version}`, { cache: "no-store" });
  } catch {
    throw new ApiError("Could not reach the server. Check your connection and try again.", 0, "network");
  }
  if (!res.ok) {
    let message = `Export failed (${res.status}).`;
    let code: string | null = null;
    try {
      const d = (await res.json()).detail;
      if (d && typeof d === "object") {
        if (typeof d.message === "string") message = d.message;
        if (typeof d.code === "string") code = d.code;
      }
    } catch { /* keep the generic message */ }
    throw new ApiError(message, res.status, code);
  }
  return {
    blob: await res.blob(),
    filename: filenameFromDisposition(res.headers.get("content-disposition"), `website-v${version}.zip`),
  };
}
