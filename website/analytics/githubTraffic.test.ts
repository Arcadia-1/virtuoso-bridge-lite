import { describe, expect, it } from "vitest";
import {
  buildGithubTrafficSummary,
  sliceGithubTrafficDays,
} from "./githubTraffic";

describe("githubTraffic helpers", () => {
  it("merges daily views and clones with 7-day moving averages and cumulative totals", () => {
    const summary = buildGithubTrafficSummary(
      {
        "2026-12-02": { count: 200, uniques: 80 },
        "2026-12-01": { count: 100, uniques: 50 },
        invalid: { count: 999, uniques: 999 },
      },
      {
        "2026-12-01": { count: 30, uniques: 15 },
        "2026-12-03": { count: 60, uniques: 25 },
      },
    );

    expect(summary.totalViews).toBe(300);
    expect(summary.totalClones).toBe(90);
    expect(summary.days).toHaveLength(3);
    expect(summary.days[0]).toEqual({
      date: "2026-12-01",
      views: 100,
      viewUniques: 50,
      clones: 30,
      cloneUniques: 15,
      viewsMa7: 100,
      clonesMa7: 30,
      cumViews: 100,
      cumClones: 30,
    });
    expect(summary.days[1]?.viewsMa7).toBe(150);
    expect(summary.days[2]).toEqual({
      date: "2026-12-03",
      views: 0,
      viewUniques: 0,
      clones: 60,
      cloneUniques: 25,
      viewsMa7: 100,
      clonesMa7: 30,
      cumViews: 300,
      cumClones: 90,
    });
    expect(summary.latest?.date).toBe("2026-12-03");
  });

  it("handles empty inputs and range slicing cleanly", () => {
    const empty = buildGithubTrafficSummary({}, {});
    expect(empty.days).toEqual([]);
    expect(empty.latest).toBeNull();
    expect(empty.totalViews).toBe(0);

    const manyViews: Record<string, { count: number; uniques: number }> = {};
    for (let d = 1; d <= 40; d += 1) {
      const month = d <= 31 ? "01" : "02";
      const day = String(d <= 31 ? d : d - 31).padStart(2, "0");
      manyViews[`2026-${month}-${day}`] = { count: d * 10, uniques: d * 3 };
    }
    const summary = buildGithubTrafficSummary(manyViews, {});
    expect(sliceGithubTrafficDays(summary.days, "30")).toHaveLength(30);
    expect(sliceGithubTrafficDays(summary.days, "all")).toHaveLength(40);
    expect(sliceGithubTrafficDays(summary.days, "30")[0]?.date).toBe("2026-01-11");
  });
});
