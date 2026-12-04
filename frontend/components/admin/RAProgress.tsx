"use client";

import type { Progress } from "@/lib/api/ra";

const short = (iso: string) => new Date(`${iso}T00:00:00`).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
const weekday = (iso: string) => new Date(`${iso}T00:00:00`).toLocaleDateString("en-GB", { weekday: "short", day: "numeric" });

/**
 * Weekly and daily targets against what was done (PI, 4 Dec 2026; backend apps/ra/payments.py). The team's week counts
 * organisations whose questionnaire passed QA; each RA's day counts the passed questionnaires credited to them. Both
 * targets are settings (QUAN_WEEKLY_TARGET, RA_DAILY_TARGET), not numbers in this page.
 */
export function RAProgress({ progress, team = true }: { progress: Progress; team?: boolean }) {
  const hit = (n: number, target: number) => (n >= target ? "text-success font-semibold" : n > 0 ? "" : "text-text-muted");
  return (
    <div className="space-y-3">
      {team && (
        <div className="overflow-x-auto rounded-lg border border-border bg-surface">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-border text-left text-xs text-text-muted">
                <th className="px-3 py-2">Week</th>
                <th className="px-3 py-2 text-right">Questionnaires completed<span className="block font-normal">organisations passed QA</span></th>
                <th className="px-3 py-2 text-right">Target</th>
                <th className="px-3 py-2">Achieved</th>
              </tr>
            </thead>
            <tbody>
              {progress.weeks.map((w) => {
                const pct = Math.round((w.completed / w.target) * 100);
                return (
                  <tr key={w.start} className="border-b border-border last:border-0">
                    <td className="px-3 py-2 whitespace-nowrap">{short(w.start)} – {short(w.end)}{w.current && <span className="ml-1 text-xs text-text-muted">(this week)</span>}</td>
                    <td className={`px-3 py-2 text-right tabular-nums ${hit(w.completed, w.target)}`}>{w.completed}</td>
                    <td className="px-3 py-2 text-right tabular-nums">{w.target}</td>
                    <td className="px-3 py-2">
                      <div className="flex items-center gap-2">
                        <div className="h-2 w-32 rounded-full bg-bg"><div className={`h-2 rounded-full ${pct >= 100 ? "bg-success" : "bg-header"}`} style={{ width: `${Math.min(pct, 100)}%` }} /></div>
                        <span className="tabular-nums text-xs">{pct}%</span>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <div className="overflow-x-auto rounded-lg border border-border bg-surface">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-border text-left text-xs text-text-muted">
              <th className="px-3 py-2">Research assistant</th>
              {progress.days.map((d) => <th key={d} className="px-2 py-2 text-right whitespace-nowrap">{weekday(d)}</th>)}
              <th className="px-3 py-2 text-right whitespace-nowrap">This week</th>
              {progress.weeks.slice(0, -1).reverse().slice(0, 3).map((w) => <th key={w.start} className="px-2 py-2 text-right whitespace-nowrap">wk {short(w.start)}</th>)}
            </tr>
          </thead>
          <tbody>
            {progress.ras.length === 0 && (
              <tr><td colSpan={progress.days.length + 5} className="px-3 py-3 text-text-muted">No passed questionnaires in these weeks yet.</td></tr>
            )}
            {progress.ras.map((r) => (
              <tr key={r.ra_id} className="border-b border-border last:border-0">
                <td className="px-3 py-2 font-medium">{r.name}</td>
                {r.days.map((n, i) => <td key={i} className={`px-2 py-2 text-right tabular-nums ${hit(n, progress.daily_target)}`}>{n}</td>)}
                <td className="px-3 py-2 text-right tabular-nums font-semibold">{r.weeks[r.weeks.length - 1]}</td>
                {r.weeks.slice(0, -1).reverse().slice(0, 3).map((n, i) => <td key={i} className="px-2 py-2 text-right tabular-nums text-text-muted">{n}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-xs text-text-muted">
        Daily target per research assistant: {progress.daily_target} passed questionnaires (green when reached). Weekly target for the
        team: {progress.weekly_target}. A questionnaire counts on the day it was submitted, once it passes QA.
      </p>
    </div>
  );
}
