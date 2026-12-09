import { pct } from "@/lib/format";

/** The "vs previous" figure of a report: change in kWh per complete day against the same days of
 * the previous period, or the backend's reason when there is nothing to compare yet. Reports saved
 * before the per-day comparison have no `comparison_note` key: their figure is shown as stored. */
export function vsPrevious(g: { change_vs_previous_pct?: number | null; comparison_note?: string | null }): string {
  if (g.change_vs_previous_pct != null) {
    const shown = pct(g.change_vs_previous_pct, 1);
    return "comparison_note" in g ? `${shown} per day` : shown;
  }
  return g.comparison_note ?? "—";
}
