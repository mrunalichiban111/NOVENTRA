// Pure view-state for the Waitlist Analytics section, kept apart from React so it can be tested.

export interface StatsCounts {
  total_signups: number;
  signups_last_7_days: number;
  signups_last_30_days: number;
}

export type StatsView =
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "empty"; counts: StatsCounts }
  | { kind: "ready"; counts: StatsCounts };

const num = (n: unknown): number => (typeof n === "number" && Number.isFinite(n) && n > 0 ? Math.floor(n) : 0);

export function statsView(stats: StatsCounts | null, error: string | null): StatsView {
  if (error) return { kind: "error", message: error };
  if (!stats) return { kind: "loading" };
  const counts = {
    total_signups: num(stats.total_signups),
    signups_last_7_days: num(stats.signups_last_7_days),
    signups_last_30_days: num(stats.signups_last_30_days),
  };
  return { kind: counts.total_signups === 0 ? "empty" : "ready", counts };
}
