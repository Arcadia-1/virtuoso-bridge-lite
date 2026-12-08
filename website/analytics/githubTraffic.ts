export type GithubTrafficEntry = {
  count: number;
  uniques: number;
};

export type GithubTrafficMap = Record<string, GithubTrafficEntry>;

export type GithubTrafficDay = {
  date: string;
  views: number;
  viewUniques: number;
  clones: number;
  cloneUniques: number;
  viewsMa7: number;
  clonesMa7: number;
  cumViews: number;
  cumClones: number;
};

export type GithubTrafficSummary = {
  days: GithubTrafficDay[];
  totalViews: number;
  totalClones: number;
  latest: GithubTrafficDay | null;
};

export type GithubRangeOption = "30" | "90" | "all";

const ISO_DAY_RE = /^\d{4}-\d{2}-\d{2}$/;

function safeNonNegativeInt(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) {
    return 0;
  }
  return Math.round(value);
}

/**
 * Merge daily GitHub traffic maps (views.json and clones.json) into a sorted
 * time series with 7-day moving averages and cumulative counts.
 *
 * Daily uniques are intentionally never summed across days because GitHub
 * reports distinct visitors/cloners per UTC day, not as an additive series.
 */
export function buildGithubTrafficSummary(
  viewsMap: GithubTrafficMap,
  clonesMap: GithubTrafficMap,
): GithubTrafficSummary {
  const dateSet = new Set<string>();
  for (const key of Object.keys(viewsMap)) {
    if (ISO_DAY_RE.test(key)) dateSet.add(key);
  }
  for (const key of Object.keys(clonesMap)) {
    if (ISO_DAY_RE.test(key)) dateSet.add(key);
  }
  const dates = Array.from(dateSet).sort();

  const rawViews: number[] = [];
  const rawClones: number[] = [];
  const days: GithubTrafficDay[] = [];
  let cumViews = 0;
  let cumClones = 0;

  for (let i = 0; i < dates.length; i += 1) {
    const date = dates[i]!;
    const vEntry = viewsMap[date];
    const cEntry = clonesMap[date];
    const views = safeNonNegativeInt(vEntry?.count);
    const viewUniques = safeNonNegativeInt(vEntry?.uniques);
    const clones = safeNonNegativeInt(cEntry?.count);
    const cloneUniques = safeNonNegativeInt(cEntry?.uniques);

    rawViews.push(views);
    rawClones.push(clones);
    cumViews += views;
    cumClones += clones;

    const winStart = Math.max(0, i - 6);
    const winLen = i - winStart + 1;
    let sumV = 0;
    let sumC = 0;
    for (let j = winStart; j <= i; j += 1) {
      sumV += rawViews[j]!;
      sumC += rawClones[j]!;
    }

    days.push({
      date,
      views,
      viewUniques,
      clones,
      cloneUniques,
      viewsMa7: sumV / winLen,
      clonesMa7: sumC / winLen,
      cumViews,
      cumClones,
    });
  }

  return {
    days,
    totalViews: cumViews,
    totalClones: cumClones,
    latest: days.length > 0 ? days[days.length - 1]! : null,
  };
}

export function sliceGithubTrafficDays(
  days: GithubTrafficDay[],
  range: GithubRangeOption,
): GithubTrafficDay[] {
  if (range === "all") return days;
  const count = Number(range);
  if (!Number.isFinite(count) || count <= 0) return days;
  return days.slice(-count);
}
