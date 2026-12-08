#!/usr/bin/env python3
"""Pull GitHub repo traffic stats (clones + views) and append to history.

GitHub's traffic API only surfaces the last 14 days, so the only way to keep
a long-term record is to poll periodically and merge into a checked-in
history file. Run this locally at least once every 14 days with the user token
returned by ``gh auth token``; the default GitHub Actions token cannot access
repository traffic for this project.

Inputs (env vars):
    GH_TOKEN   GitHub user token with read access to the repo's traffic;
               ``gh auth token`` supplies the expected value.
    OWNER      Repo owner, e.g. "Arcadia-1"
    REPO       Repo name,  e.g. "virtuoso-bridge-lite"

Outputs (written under stats/):
    clones.json       {"<YYYY-MM-DD>": {"count": N, "uniques": K}, ...}
    views.json        same shape
    clones-chart.svg  full-history daily clones + 7-day average + uniques SVG
    views-chart.svg   full-history daily views + 7-day average + uniques SVG
    README.md         human-readable summary with charts and last-30-days tables
"""

from __future__ import annotations

import html
import json
import math
import os
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

API_BASE = "https://api.github.com"
STATS_DIR = Path(__file__).resolve().parent.parent / "stats"


def _get(url: str, token: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "vb-traffic-tracker",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _load_history(path: Path) -> dict[str, dict[str, int]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in traffic history {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(
            f"Invalid traffic history {path}: expected JSON object, got {type(data).__name__}"
        )
    return data


def _save_history(path: Path, history: dict[str, dict[str, int]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Sort by date for readable diffs in PRs
    sorted_history = dict(sorted(history.items()))
    path.write_text(
        json.dumps(sorted_history, indent=2) + "\n",
        encoding="utf-8",
    )


def _merge(history: dict, payload: dict) -> dict:
    """Merge GitHub's 14-day window into long-term history.

    Each entry in payload['clones'] / payload['views'] looks like:
        {"timestamp": "2026-04-29T00:00:00Z", "count": 5, "uniques": 3}

    For a date already present in history, GitHub's number wins (it's the
    authoritative same-day total; our previous poll may have caught a
    partial day).  Older days that have already aged out of the 14-day
    window remain untouched.
    """
    series = payload.get("clones") or payload.get("views") or []
    for entry in series:
        ts = entry.get("timestamp", "")[:10]
        if not ts:
            continue
        history[ts] = {
            "count": int(entry.get("count", 0)),
            "uniques": int(entry.get("uniques", 0)),
        }
    return history


def _nice_ceiling(value: float) -> float:
    """Round a positive chart maximum up to a clean axis ceiling."""
    if value <= 0:
        return 1.0
    power = 10.0 ** math.floor(math.log10(value))
    norm = value / power
    for mult in (1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0):
        if norm <= mult:
            return mult * power
    return 10.0 * power


def _format_axis_tick(value: float) -> str:
    if value >= 1000:
        scaled = value / 1000.0
        return f"{scaled:.0f}k" if abs(scaled - round(scaled)) < 1e-6 else f"{scaled:.1f}k"
    return str(int(round(value)))


def _svg_polyline(points: list[tuple[float, float]]) -> str:
    return " ".join(
        f"{'M' if idx == 0 else 'L'}{x:.1f},{y:.1f}"
        for idx, (x, y) in enumerate(points)
    )


def _render_chart_svg(
    series: dict[str, dict[str, int]],
    *,
    title: str,
    count_label: str,
    unique_label: str,
    accent_light: str,
    accent_dark: str,
) -> str:
    """Render a self-contained light/dark SVG curve for a daily traffic series."""
    width = 860
    height = 290
    pad_l = 54
    pad_r = 22
    pad_t = 52
    pad_b = 46
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    rows = sorted(series.items())
    total_count = sum(v["count"] for _, v in rows)

    if rows:
        span = f"{rows[0][0]} to {rows[-1][0]}"
        subtitle = f"{total_count:,} total · {len(rows)} day(s) · {span}"
    else:
        subtitle = "No data yet"

    styles = f"""
    <style>
      .bg {{ fill: #ffffff; stroke: #e3e8ef; }}
      .ink {{ fill: #131c28; }}
      .muted {{ fill: #68738a; }}
      .grid {{ stroke: #e3e8ef; }}
      .axis {{ stroke: #cbd3dd; }}
      .line-daily {{ stroke: {accent_light}; }}
      .area-daily {{ fill: {accent_light}; }}
      .line-ma {{ stroke: #0f766e; }}
      .line-unique {{ stroke: #b45309; }}
      @media (prefers-color-scheme: dark) {{
        .bg {{ fill: #0d1117; stroke: #30363d; }}
        .ink {{ fill: #f0f6fc; }}
        .muted {{ fill: #8b949e; }}
        .grid {{ stroke: #21262d; }}
        .axis {{ stroke: #30363d; }}
        .line-daily {{ stroke: {accent_dark}; }}
        .area-daily {{ fill: {accent_dark}; }}
        .line-ma {{ stroke: #2dd4bf; }}
        .line-unique {{ stroke: #f59e0b; }}
      }}
      text {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; }}
      .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }}
    </style>"""

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="{html.escape(title)}">',
        styles,
        f'  <rect class="bg" x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="10" />',
        f'  <text class="ink" x="{pad_l}" y="24" font-size="14" font-weight="600">{html.escape(title)}</text>',
        f'  <text class="muted mono" x="{width - pad_r}" y="24" text-anchor="end" font-size="11">{html.escape(subtitle)}</text>',
    ]

    if not rows:
        parts.append(
            f'  <text class="muted" x="{width / 2:.1f}" y="{pad_t + plot_h / 2:.1f}" text-anchor="middle" font-size="13">No traffic data recorded yet</text>'
        )
        parts.append("</svg>\n")
        return "\n".join(parts)

    counts = [v["count"] for _, v in rows]
    uniques = [v["uniques"] for _, v in rows]
    ma7 = [
        sum(counts[max(0, i - 6) : i + 1]) / (i - max(0, i - 6) + 1)
        for i in range(len(counts))
    ]
    max_y = _nice_ceiling(max(1, max(counts), max(uniques)))

    def x_for(idx: int) -> float:
        if len(rows) == 1:
            return pad_l + plot_w / 2.0
        return pad_l + (idx / (len(rows) - 1)) * plot_w

    def y_for(val: float) -> float:
        return pad_t + plot_h - (val / max_y) * plot_h

    # Horizontal gridlines and Y ticks
    ticks = 4
    for t in range(ticks + 1):
        val = (max_y / ticks) * t
        y = y_for(val)
        cls = "axis" if t == 0 else "grid"
        dash = "" if t == 0 else ' stroke-dasharray="3 3"'
        parts.append(
            f'  <line class="{cls}" x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}"{dash} />'
        )
        parts.append(
            f'  <text class="muted mono" x="{pad_l - 8}" y="{y + 4:.1f}" text-anchor="end" font-size="11">{_format_axis_tick(val)}</text>'
        )

    # X axis date ticks
    tick_count = min(6, len(rows))
    seen_indices: list[int] = []
    for k in range(tick_count):
        idx = round((k / max(1, tick_count - 1)) * (len(rows) - 1)) if tick_count > 1 else 0
        if idx not in seen_indices:
            seen_indices.append(idx)
    for k, idx in enumerate(seen_indices):
        x = x_for(idx)
        if len(seen_indices) == 1:
            anchor = "middle"
        elif k == 0:
            anchor = "start"
        elif k == len(seen_indices) - 1:
            anchor = "end"
        else:
            anchor = "middle"
        parts.append(
            f'  <text class="muted mono" x="{x:.1f}" y="{pad_t + plot_h + 17:.1f}" text-anchor="{anchor}" font-size="11">{html.escape(rows[idx][0])}</text>'
        )

    daily_pts = [(x_for(i), y_for(v)) for i, v in enumerate(counts)]
    ma_pts = [(x_for(i), y_for(v)) for i, v in enumerate(ma7)]
    uniq_pts = [(x_for(i), y_for(v)) for i, v in enumerate(uniques)]

    if len(rows) == 1:
        x0, y_c = daily_pts[0]
        _, y_u = uniq_pts[0]
        parts.append(f'  <circle class="area-daily" cx="{x0:.1f}" cy="{y_c:.1f}" r="4" />')
        parts.append(f'  <circle class="line-unique" cx="{x0:.1f}" cy="{y_u:.1f}" r="3.5" fill="none" stroke-width="2" />')
    else:
        daily_path = _svg_polyline(daily_pts)
        area_path = (
            f"{daily_path} L{daily_pts[-1][0]:.1f},{pad_t + plot_h:.1f} "
            f"L{daily_pts[0][0]:.1f},{pad_t + plot_h:.1f} Z"
        )
        parts.append(f'  <path class="area-daily" d="{area_path}" fill-opacity="0.14" />')
        parts.append(
            f'  <path class="line-daily" d="{daily_path}" fill="none" stroke-width="1.4" stroke-opacity="0.6" stroke-linejoin="round" stroke-linecap="round" />'
        )
        parts.append(
            f'  <path class="line-unique" d="{_svg_polyline(uniq_pts)}" fill="none" stroke-width="1.6" stroke-opacity="0.9" stroke-linejoin="round" stroke-linecap="round" />'
        )
        parts.append(
            f'  <path class="line-ma" d="{_svg_polyline(ma_pts)}" fill="none" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round" />'
        )

    # Bottom legend
    leg_y = height - 10
    parts.append(
        f'  <line class="line-daily" x1="{pad_l}" y1="{leg_y - 4}" x2="{pad_l + 14}" y2="{leg_y - 4}" stroke-width="2" />'
    )
    parts.append(
        f'  <text class="muted" x="{pad_l + 20}" y="{leg_y}" font-size="11">{html.escape(count_label)}</text>'
    )
    parts.append(
        f'  <line class="line-ma" x1="{pad_l + 130}" y1="{leg_y - 4}" x2="{pad_l + 144}" y2="{leg_y - 4}" stroke-width="2.2" />'
    )
    parts.append(
        f'  <text class="muted" x="{pad_l + 150}" y="{leg_y}" font-size="11">7-day moving avg</text>'
    )
    parts.append(
        f'  <line class="line-unique" x1="{pad_l + 275}" y1="{leg_y - 4}" x2="{pad_l + 289}" y2="{leg_y - 4}" stroke-width="1.8" />'
    )
    parts.append(
        f'  <text class="muted" x="{pad_l + 295}" y="{leg_y}" font-size="11">{html.escape(unique_label)} (daily, not summed)</text>'
    )

    parts.append("</svg>\n")
    return "\n".join(parts)


def _render_readme(
    clones: dict[str, dict[str, int]],
    views: dict[str, dict[str, int]],
    owner: str,
    repo: str,
) -> str:
    """Render a markdown summary of the last 30 calendar days."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    last30_clones = sorted(clones.items())[-30:]
    last30_views = sorted(views.items())[-30:]

    def _table(rows: list[tuple[str, dict[str, int]]], title: str) -> str:
        # Daily ``unique`` column kept because each entry is GitHub's
        # authoritative single-day distinct-cloner count.  We do NOT sum
        # this column anywhere -- summing across days double-counts
        # cloners who returned, which over-estimates the rolling-window
        # set-unique that GitHub itself reports.
        lines = [
            f"### {title}",
            "",
            "| Date | Total | Unique that day |",
            "|---|---:|---:|",
        ]
        if not rows:
            lines.append("| (no data yet) | | |")
        for date, v in rows:
            lines.append(f"| {date} | {v['count']} | {v['uniques']} |")
        return "\n".join(lines)

    clones_total = sum(v["count"] for v in clones.values())
    views_total  = sum(v["count"] for v in views.values())

    return "\n".join([
        f"# `{owner}/{repo}` Traffic",
        "",
        f"_Auto-generated by `scripts/track_traffic.py` on {now}._",
        "",
        f"GitHub's Traffic API only exposes the last 14 days; this directory",
        f"keeps a long-term archive updated by periodic local polling.",
        "",
        "## Lifetime totals (in tracked window)",
        "",
        f"- **Clones:** {clones_total}",
        f"- **Views:**  {views_total}",
        "",
        "_Only `count` totals are reported.  Per-day unique cloners /",
        "viewers are kept in the daily tables but **not summed** -- a",
        "cloner who returns on N different days would be counted N",
        "times, over-stating the real distinct-cloner population that",
        "GitHub itself reports as a 14-day rolling set._",
        "",
        "## History curves",
        "",
        "![Daily GitHub views](./views-chart.svg)",
        "",
        "![Daily GitHub clones](./clones-chart.svg)",
        "",
        _table(last30_clones, "Last 30 days — Clones"),
        "",
        _table(last30_views, "Last 30 days — Views"),
        "",
    ])


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    owner = os.environ.get("OWNER")
    repo = os.environ.get("REPO")
    if not (token and owner and repo):
        print("missing env: GH_TOKEN / OWNER / REPO", file=sys.stderr)
        return 2

    clones_path = STATS_DIR / "clones.json"
    views_path = STATS_DIR / "views.json"

    try:
        clones = _load_history(clones_path)
        views = _load_history(views_path)
    except (ValueError, OSError) as exc:
        print(f"Refusing to overwrite traffic archive: {exc}", file=sys.stderr)
        return 1

    STATS_DIR.mkdir(parents=True, exist_ok=True)

    try:
        clones = _merge(
            clones,
            _get(f"{API_BASE}/repos/{owner}/{repo}/traffic/clones", token),
        )
        views = _merge(
            views,
            _get(f"{API_BASE}/repos/{owner}/{repo}/traffic/views", token),
        )
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        print(f"GitHub API error {exc.code}: {body}", file=sys.stderr)
        # Traffic endpoints need push/admin access. The default Actions
        # GITHUB_TOKEN is insufficient; use the user token from `gh auth token`.
        return 1

    _save_history(clones_path, clones)
    _save_history(views_path, views)

    (STATS_DIR / "views-chart.svg").write_text(
        _render_chart_svg(
            views,
            title=f"{owner}/{repo} — Daily Views",
            count_label="Daily views (PV)",
            unique_label="Unique visitors",
            accent_light="#1d4fd7",
            accent_dark="#7aa2ff",
        ),
        encoding="utf-8",
    )
    (STATS_DIR / "clones-chart.svg").write_text(
        _render_chart_svg(
            clones,
            title=f"{owner}/{repo} — Daily Clones",
            count_label="Daily clones",
            unique_label="Unique cloners",
            accent_light="#4f46e5",
            accent_dark="#a5b4fc",
        ),
        encoding="utf-8",
    )

    (STATS_DIR / "README.md").write_text(
        _render_readme(clones, views, owner, repo),
        encoding="utf-8",
    )

    # Shields.io endpoint badges -- consumed by README.md via
    # https://img.shields.io/endpoint?url=<raw URL>.  Schema:
    # https://shields.io/endpoint
    #
    # Only the ``count`` totals are surfaced.  Daily-unique sums are
    # deliberately omitted because cross-day sums double-count cloners
    # who return on multiple days, over-stating the real distinct
    # population (GitHub reports that as a 14-day rolling SET, not
    # something we can reconstruct from daily numbers post-hoc).
    def _badge(label: str, total: int, color: str) -> dict:
        return {
            "schemaVersion": 1,
            "label": label,
            "message": str(total),
            "color": color,
            # 5-minute cache: short enough that schema/format edits to
            # this script propagate to the user-visible badge within
            # the next page load, long enough not to thrash shields.io
            # for a metric updated only by periodic local polling.
            "cacheSeconds": 300,
        }

    clones_total = sum(v["count"] for v in clones.values())
    views_total  = sum(v["count"] for v in views.values())

    (STATS_DIR / "clones-badge.json").write_text(
        json.dumps(_badge("clones", clones_total, "blue")) + "\n",
        encoding="utf-8",
    )
    (STATS_DIR / "views-badge.json").write_text(
        json.dumps(_badge("views",  views_total,  "green")) + "\n",
        encoding="utf-8",
    )

    print(f"clones tracked: {len(clones)} day(s)")
    print(f"views  tracked: {len(views)} day(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
