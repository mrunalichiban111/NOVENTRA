"use client";

import { useEffect, useState } from "react";
import { getWaitlistStats, type WaitlistStats } from "@/lib/sites-api";
import { statsView } from "@/lib/waitlist-stats";
import ui from "../ui.module.css";
import styles from "./website.module.css";

// Fetched once per mount (so revisiting Website Launch Studio refreshes it) and on "Try again".
// No polling. Counts only: this section never receives or shows email addresses.
export default function WaitlistAnalytics({ id }: { id: string }) {
  const [stats, setStats] = useState<WaitlistStats | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    getWaitlistStats(id).then(
      (s) => { if (!cancelled) { setStats(s); setError(null); } },
      (e) => { if (!cancelled) setError(e instanceof Error ? e.message : "Could not load waitlist analytics."); },
    );
    return () => { cancelled = true; };
  }, [id, attempt]);

  const view = statsView(stats, error);

  return (
    <section className={styles.section} aria-labelledby="waitlist-h">
      <h2 id="waitlist-h" className={ui.h2}>Waitlist Analytics</h2>
      {view.kind === "loading" && <p className={ui.muted} role="status">Loading waitlist analytics…</p>}
      {view.kind === "error" && (
        <div className={ui.error} role="alert">
          {view.message}{" "}
          <button className={`${ui.button} ${ui.ghost}`} onClick={() => { setError(null); setAttempt((t) => t + 1); }}>Try again</button>
        </div>
      )}
      {(view.kind === "ready" || view.kind === "empty") && (
        <>
          <dl className={styles.stats}>
            <div className={styles.stat}><dt>Total signups</dt><dd>{view.counts.total_signups}</dd></div>
            <div className={styles.stat}><dt>Last 7 days</dt><dd>{view.counts.signups_last_7_days}</dd></div>
            <div className={styles.stat}><dt>Last 30 days</dt><dd>{view.counts.signups_last_30_days}</dd></div>
          </dl>
          {view.kind === "empty" && <p className={ui.muted} style={{ marginTop: 10 }}>No signups yet. Visitors who join your website&rsquo;s waitlist will be counted here.</p>}
          <p className={ui.small + " " + ui.muted} style={{ marginTop: 10, maxWidth: 620 }}>
            Counts of unique email signups through your website&rsquo;s form, measured in UTC. Email addresses are not shown.
          </p>
        </>
      )}
    </section>
  );
}
