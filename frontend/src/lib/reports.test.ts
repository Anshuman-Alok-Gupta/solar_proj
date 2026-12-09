import { describe, expect, it } from "vitest";

import { vsPrevious } from "./reports";

describe("report vs previous period", () => {
  it("shows the per-day change when there is one", () => {
    expect(vsPrevious({ change_vs_previous_pct: 12.5, comparison_note: null })).toBe("+12.5% per day");
    expect(vsPrevious({ change_vs_previous_pct: -3, comparison_note: null })).toBe("-3.0% per day");
  });

  it("shows the reason instead of a figure on day 1 of a period", () => {
    expect(vsPrevious({ change_vs_previous_pct: null, comparison_note: "not enough data yet" })).toBe(
      "not enough data yet",
    );
  });

  it("shows reports saved before the per-day comparison as stored", () => {
    expect(vsPrevious({ change_vs_previous_pct: -33.3 })).toBe("-33.3%");
    expect(vsPrevious({ change_vs_previous_pct: null })).toBe("—");
  });
});
