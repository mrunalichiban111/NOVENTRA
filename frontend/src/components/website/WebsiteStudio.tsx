"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { ApiError, retryBusiness } from "@/lib/api";
import { getNames } from "@/lib/names-api";
import { exportSiteZip, getDeployments, getSite, requestDeploy, type Deployment, type Site } from "@/lib/sites-api";
import { deployView } from "@/lib/deploy-state";
import { exportErrorText } from "@/lib/export-download";
import { websiteMode } from "@/lib/stages";
import { Notice, PageHeader } from "../Page";
import ui from "../ui.module.css";
import { useWorkspace } from "../workspace/WorkspaceProvider";
import DeployProgress from "./DeployProgress";
import ReleaseHistory from "./ReleaseHistory";
import SitePreview from "./SitePreview";
import WaitlistAnalytics from "./WaitlistAnalytics";
import VerificationBadge, { reachabilityText, verificationText } from "./VerificationBadge";
import styles from "./website.module.css";

// The business PIPELINE stage only. It says nothing about whether the latest release is live or
// verified: that comes from deployView (lib/deploy-state).
const STATUS_LABEL: Record<string, string> = {
  DOMAIN_PENDING: "Name claimed",
  DEPLOYING: "Deploying",
  LIVE: "Launch stage complete",
  TESTING: "Testing with simulated customers",
  IMPROVING: "Improving",
  DONE: "Done",
  FAILED: "Failed",
};

// Request errors only. A notice belongs to the business status it was raised in and disappears
// when the status moves on, so it can never sit beside a different deployment state.
type Notice = { tone: "error"; title: string; text: string; namesLink?: boolean; forStatus: string | null };
type Availability = "unconfirmed" | "not_enabled";

// Turns a failed deploy request into honest copy. Nothing here retries: the founder must press
// the button again.
function describeDeployError(e: unknown, forStatus: string | null): { notice: Notice; notEnabled: boolean } {
  const message = e instanceof Error ? e.message : "The request failed.";
  const code = e instanceof ApiError ? e.code : null;
  const status = e instanceof ApiError ? e.status : null;
  const err = (title: string, text: string, namesLink = false): Notice => ({ tone: "error", title, text, namesLink, forStatus });
  if (code === "deploy_not_configured") {
    return {
      notEnabled: true,
      notice: err(
        "Deployment is not enabled in this environment",
        "The server refused this request because no deployment provider is configured. Nothing was generated, published or verified, and your claimed address is unchanged.",
      ),
    };
  }
  if (code === "deploy_misconfigured") {
    return { notEnabled: false, notice: err("Deployment is misconfigured", "The server's deployment settings are unsafe or invalid, so nothing was started. The operator needs to check the server logs.") };
  }
  if (code === "no_claim") return { notEnabled: false, notice: err("No name is claimed yet", message, true) };
  if (code === "not_eligible") {
    return { notEnabled: false, notice: err("This business can't be deployed right now", `${message} Deployment needs a claimed name and a business that is waiting to deploy.`) };
  }
  if (status === 404) return { notEnabled: false, notice: err("Business not found", "The server has no business with this address.") };
  if (status === 429) return { notEnabled: false, notice: err("Too many requests", message) };
  return {
    notEnabled: false,
    notice: err("The request did not go through", `${message} Nothing is retried automatically. Check your connection and press the button to try again.`),
  };
}

// A FAILED business whose failure was not at DEPLOYING is retried from the stage that failed,
// not from here. The retry endpoint is shared by all stages, so the Website Studio only
// offers it for DEPLOYING failures and points everything else to the right workspace.
function failedElsewhere(stage: string | null): string {
  if (stage === "INTAKE" || stage === "PREMORTEM") {
    return "Your assessment failed before a website could be planned. Retry it from the Assessment page.";
  }
  if (stage === "DOMAIN_PENDING") {
    return "Your launch failed while a name was being claimed. Review it in the Naming Studio.";
  }
  return "This business failed outside website deployment. Review it on the Assessment page.";
}

export default function WebsiteStudio() {
  const { id, business, tick, refresh, update } = useWorkspace();
  const mode = business ? websiteMode(business) : "blocked";
  const status = business?.status ?? null;

  const [site, setSite] = useState<Site | null>(null);
  const [deployments, setDeployments] = useState<Deployment[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const [claimedName, setClaimedName] = useState<string | null>(null);
  const [busy, setBusy] = useState<"deploy" | "retry" | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [availability, setAvailability] = useState<Availability>("unconfirmed");
  // The deploy/retry button disappears once the business moves to DEPLOYING; park focus on the
  // Launch heading so keyboard and screen-reader users stay oriented.
  const launchRef = useRef<HTMLHeadingElement>(null);
  const [exporting, setExporting] = useState(false);
  const [exportMsg, setExportMsg] = useState<{ ok: boolean; text: string } | null>(null);

  // Site and deployment data follow the workspace's single poll: while DEPLOYING they refetch
  // whenever the provider's tick changes; otherwise only when the status changes. No timers here.
  const followTick = status === "DEPLOYING" ? tick : 0;
  useEffect(() => {
    if (mode !== "ready") return;
    let cancelled = false;
    Promise.all([getSite(id), getDeployments(id)]).then(
      ([s, d]) => {
        if (cancelled) return;
        setSite(s);
        setDeployments(d.deployments);
        setLoadError(null);
        setLoaded(true);
      },
      (e) => { if (!cancelled) setLoadError(e instanceof Error ? e.message : "Could not load the site."); },
    );
    return () => { cancelled = true; };
  }, [id, mode, status, followTick, reloadTick]);

  // The business has no name field; the claimed name is the selected naming candidate.
  useEffect(() => {
    if (mode !== "ready") return;
    let cancelled = false;
    getNames(id).then(
      (l) => { if (!cancelled) setClaimedName(l.candidates.find((c) => c.selected)?.name ?? null); },
      () => { /* the host alone is enough to identify the site */ },
    );
    return () => { cancelled = true; };
  }, [id, mode]);

  async function deploy() {
    setBusy("deploy");
    setNotice(null);
    try {
      // Acceptance is not a state to display: the refreshed business status drives the page
      // (Queued, Generating, ...), so there is no "accepted" message to contradict it.
      await requestDeploy(id);
      setAvailability("unconfirmed");
      await refresh();
      launchRef.current?.focus();
    } catch (e) {
      const d = describeDeployError(e, status);
      if (d.notEnabled) setAvailability("not_enabled");
      setNotice(d.notice);
      if (e instanceof ApiError && e.code === "not_eligible") void refresh();
    } finally {
      setBusy(null);
    }
  }

  async function retry() {
    setBusy("retry");
    setNotice(null);
    try {
      update(await retryBusiness(id));
      launchRef.current?.focus();
    } catch (e) {
      setNotice({ tone: "error", title: "Retry was not accepted", text: e instanceof Error ? e.message : "Retry failed.", forStatus: status });
    } finally {
      setBusy(null);
    }
  }

  async function exportZip(version: number) {
    setExporting(true);
    setExportMsg(null);
    try {
      const { blob, filename } = await exportSiteZip(id, version);
      const href = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = href;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(href), 10_000);
      setExportMsg({ ok: true, text: `Downloaded ${filename} (version ${version}, the live release).` });
    } catch (e) {
      const status = e instanceof ApiError ? e.status : null;
      const code = e instanceof ApiError ? e.code : null;
      setExportMsg({ ok: false, text: exportErrorText(status, code, e instanceof Error ? e.message : "Export failed.") });
    } finally {
      setExporting(false);
    }
  }

  if (!business) return null;

  // Past the naming stage but the API returned no claimed address: an incomplete response, not a
  // normal state. Say so instead of showing the generic "claim a name" text.
  const claimExpected =
    ["DOMAIN_PENDING", "DEPLOYING", "LIVE", "TESTING", "IMPROVING", "DONE"].includes(business.status) && !business.domain;

  if (mode !== "ready") {
    return (
      <div>
        <PageHeader eyebrow="Stage 3" title="Website Launch" />
        {mode === "no_claim" ? (
          <>
            <p className={ui.muted} role="status">You have not claimed a name yet. Your website is published at the NOVENTRA address you claim in the Naming Studio.</p>
            <div className={ui.actions}><Link href={`/b/${id}/names`} className={ui.button}>Go to Naming Studio</Link></div>
          </>
        ) : (
          <>
            <p className={ui.muted} role="status">
              {business.status === "FAILED" ? failedElsewhere(business.pipeline.failed_stage)
                : claimExpected ? "The server reports no claimed address for this business, so there is nothing to launch yet. Check your name in the Naming Studio."
                : business.status === "REJECTED" ? "This idea was refused for safety reasons, so no website can be created."
                : business.verdict === "rethink" ? "A Rethink verdict does not unlock a website."
                : "A website becomes available after the assessment passes and you claim a name."}
            </p>
            <div className={ui.actions}>
              {claimExpected && business.status !== "FAILED"
                ? <Link href={`/b/${id}/names`} className={ui.button}>Go to Naming Studio</Link>
                : <Link href={`/b/${id}`} className={`${ui.button} ${ui.ghost}`}>Back to assessment</Link>}
            </div>
          </>
        )}
      </div>
    );
  }

  const host = business.domain;
  const failed = status === "FAILED";
  // Everything below reads this one derived state, so the header, banner, verification and
  // version information cannot disagree.
  const view = deployView({ business, site, deployments, loaded });
  const v = view.verification;
  // site.status is a copy of the business status taken when /site was read. If they differ the
  // site data predates the latest poll and will be refetched, so say so instead of mixing them.
  const stale = site !== null && site.status !== business.status;
  const remaining = Math.max(0, business.pipeline.max_attempts - business.pipeline.attempts);
  const shownNotice = notice && notice.forStatus === status ? notice : null;
  const deploymentFact =
    view.phase === "ready" && availability === "not_enabled" ? "Not enabled in this environment" : view.label;
  const hasVerification = v.kind === "current" || v.kind === "earlier";
  const progressing = ["queued", "generating", "publishing", "verifying"].includes(view.phase);

  return (
    <div>
      <header className={styles.identity}>
        <p className={styles.eyebrow}>Your website</p>
        <h1 className={styles.siteName}>{claimedName ?? host}</h1>
        {claimedName && <p className={styles.siteHost}>{host}</p>}
        <dl className={styles.facts}>
          <div><dt>Business status</dt><dd>{STATUS_LABEL[business.status] ?? business.status}</dd></div>
          <div><dt>Deployment</dt><dd>{deploymentFact}</dd></div>
          <div>
            <dt>{v.kind === "earlier" ? "Earlier release" : "Verification"}</dt>
            <dd>
              {hasVerification
                ? <><VerificationBadge level={v.level} />{v.kind === "earlier" && <span className={ui.muted}> Version {v.version}</span>}</>
                : view.phase === "unknown" || v.kind === "inconsistent" ? "Unconfirmed" : "Not verified yet"}
            </dd>
          </div>
        </dl>
      </header>

      {loadError && (
        <div className={ui.error} role="alert">
          {loadError}{" "}
          <button className={`${ui.button} ${ui.ghost}`} onClick={() => setReloadTick((t) => t + 1)}>Try again</button>
        </div>
      )}

      <section className={styles.section} aria-labelledby="launch-h">
        <h2 id="launch-h" ref={launchRef} tabIndex={-1} className={ui.h2}>Launch</h2>

        {status === "DOMAIN_PENDING" && (
          <>
            <p className={ui.muted} style={{ maxWidth: 620 }}>
              NOVENTRA will write your site&rsquo;s content, publish it at <strong>{host}</strong> and verify it.
              No domain is purchased. Whether deployment is switched on is only known once you start it.
            </p>
            <div className={ui.actions}>
              <button className={ui.button} onClick={deploy} disabled={busy !== null}>
                {busy === "deploy" ? "Requesting…" : "Generate and deploy website"}
              </button>
            </div>
          </>
        )}

        {status === "DEPLOYING" && <DeployProgress business={business} view={view} site={site} deployments={deployments} />}

        {/* The single deployment banner. Progress phases show the DeployProgress panel instead. */}
        {view.banner && view.phase !== "failed" && (
          <Notice tone={view.banner.tone} title={view.banner.title}><span className={styles.liveLine}>{view.banner.text}</span></Notice>
        )}

        {failed && business.pipeline.failed_stage !== "DEPLOYING" && (
          <>
            <p className={ui.muted} role="status">{failedElsewhere(business.pipeline.failed_stage)}</p>
            <div className={ui.actions}>
              <Link
                href={business.pipeline.failed_stage === "DOMAIN_PENDING" ? `/b/${id}/names` : `/b/${id}`}
                className={`${ui.button} ${ui.ghost}`}
              >
                {business.pipeline.failed_stage === "DOMAIN_PENDING" ? "Go to Naming Studio" : "Go to assessment"}
              </Link>
            </div>
          </>
        )}

        {failed && business.pipeline.failed_stage === "DEPLOYING" && (
          <>
            {view.banner && <Notice tone={view.banner.tone} title={view.banner.title}>{view.banner.text}</Notice>}
            <p className={ui.muted} style={{ marginTop: 8 }}>
              {v.kind === "earlier"
                ? `Version ${v.version}, the earlier release, stays in place. It is not a result of this failed deployment. Your claimed name is unchanged.`
                : "No release went live, and your claimed name is unchanged."}
            </p>
            <p className={ui.small + " " + ui.muted} style={{ marginTop: 8, maxWidth: 620 }}>
              {remaining === 0
                ? "No retries remain. "
                : `${remaining} ${remaining === 1 ? "retry remains" : "retries remain"}. `}
              This allowance is shared across all pipeline stages, so earlier failures in your assessment count
              against it too. It is not reserved for deployments.
            </p>
            {business.pipeline.retryable === true ? (
              <>
                <p className={ui.small + " " + ui.muted} style={{ marginTop: 8, maxWidth: 620 }}>
                  Retrying resumes deployment from where it stopped. If your website content needs to be
                  generated again, this may trigger another paid AI request.
                </p>
                <div className={ui.actions}>
                  <button className={ui.button} onClick={retry} disabled={busy !== null}>
                    {busy === "retry" ? "Retrying…" : "Retry website deployment"}
                  </button>
                </div>
              </>
            ) : (
              <p className={ui.muted} style={{ marginTop: 8 }}>The retry limit has been reached.</p>
            )}
          </>
        )}

        {shownNotice && (
          <div className={styles.noticeError} role="alert">
            <p className={styles.noticeTitle}>{shownNotice.title}</p>
            <p>{shownNotice.text}</p>
            {shownNotice.namesLink && <p><Link href={`/b/${id}/names`} className={styles.inlineLink}>Go to Naming Studio</Link></p>}
          </div>
        )}
      </section>

      <section className={styles.section} aria-labelledby="verification-h">
        <h2 id="verification-h" className={ui.h2}>Verification</h2>
        {stale && <p className={ui.small + " " + ui.muted} role="status">Refreshing release details…</p>}
        <dl className={styles.verify}>
          <div>
            <dt>{v.kind === "earlier" ? "Earlier release verification" : "Verification level"}</dt>
            <dd>
              <VerificationBadge level={hasVerification ? v.level : null} />
              <span className={ui.muted}> {hasVerification && v.kind === "current" ? verificationText(v.level) : v.text}</span>
            </dd>
          </div>
          <div>
            <dt>Publicly reachable</dt>
            <dd>
              {v.kind === "current" ? reachabilityText(v.level, v.reachable)
                : v.kind === "earlier" ? `Only the earlier release (version ${v.version}) was checked. ${reachabilityText(v.level, v.reachable)}`
                : "Not confirmed."}
            </dd>
          </div>
          <div>
            <dt>{view.currentVersion !== null ? "Live version" : "Serving version"}</dt>
            <dd>
              {view.currentVersion !== null ? `Version ${view.currentVersion}`
                : v.kind === "earlier" ? `Version ${v.version}`
                : "None"}
              {v.kind === "earlier" && view.phase === "failed" && <span className={ui.muted}> (earlier release still in place; the latest deployment failed{view.pendingVersion !== null ? `: version ${view.pendingVersion}` : ""})</span>}
              {v.kind === "earlier" && progressing && <span className={ui.muted}> (earlier release still in place; {view.pendingVersion !== null ? `version ${view.pendingVersion} is` : "a newer release is"} not live yet)</span>}
            </dd>
          </div>
        </dl>
      </section>

      <section className={styles.section} aria-labelledby="preview-h">
        <h2 id="preview-h" className={ui.h2}>Preview</h2>
        <SitePreview site={site} host={host} phase={view.phase} notEnabled={availability === "not_enabled"} />
      </section>

      <section className={styles.section} aria-labelledby="export-h">
        <h2 id="export-h" className={ui.h2}>Export</h2>
        <p className={ui.muted} style={{ maxWidth: 620 }}>
          Download the website files of the live release as a ZIP, with a README, a record and a SHA-256 manifest.
          The signup form only works on NOVENTRA-hosted sites; the README explains what other hosting needs.
        </p>
        <div className={ui.actions}>
          <button
            className={ui.button}
            onClick={() => view.currentVersion !== null && exportZip(view.currentVersion)}
            disabled={view.currentVersion === null || exporting}
            aria-describedby={view.currentVersion === null ? "export-hint" : undefined}
          >
            {exporting ? "Preparing download…" : view.currentVersion !== null ? `Export Website ZIP (version ${view.currentVersion})` : "Export Website ZIP"}
          </button>
        </div>
        {view.currentVersion === null && <p id="export-hint" className={ui.small + " " + ui.muted} style={{ marginTop: 8 }}>Available once a release is live.</p>}
        {exportMsg && (
          exportMsg.ok
            ? <p className={ui.small} role="status" style={{ marginTop: 8 }}>{exportMsg.text}</p>
            : <div className={ui.error} role="alert" style={{ marginTop: 8 }}>{exportMsg.text}</div>
        )}
      </section>

      <WaitlistAnalytics id={id} />

      <section className={styles.section} aria-labelledby="history-h">
        <h2 id="history-h" className={ui.h2}>Release history</h2>
        {!loaded && !loadError ? <p className={ui.muted}>Loading releases…</p> : <ReleaseHistory site={site} deployments={deployments} />}
      </section>
    </div>
  );
}
