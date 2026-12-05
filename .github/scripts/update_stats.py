"""Fetch live GitHub stats and update profile SVGs idempotently."""

from __future__ import annotations

import html
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

OWNER = os.environ.get("GITHUB_ACTOR", "jeromeprince777")
ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "assets"

GRAPHQL_QUERY = """
query($login: String!) {
  user(login: $login) {
    repositories(privacy: PUBLIC) { totalCount }
    pullRequests { totalCount }
    contributionsCollection {
      totalCommitContributions
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
  }
}
"""


def gh_request(url: str, method: str = "GET", body: dict | None = None, accept: str = "application/vnd.github+json") -> dict:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("Missing GITHUB_TOKEN or GH_TOKEN environment variable.")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "User-Agent": f"{OWNER}-profile-updater",
    }
    data = json.dumps(body).encode("utf-8") if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def compute_streaks(days: list[dict]) -> tuple[int, int]:
    best = 0
    run = 0
    for day in days:
        if day["contributionCount"] > 0:
            run += 1
            best = max(best, run)
        else:
            run = 0

    tail = list(days)
    if tail and tail[-1]["contributionCount"] == 0:
        tail.pop()
    current = 0
    for day in reversed(tail):
        if day["contributionCount"] > 0:
            current += 1
        else:
            break
    return current, best


def replace_id_text(svg: str, element_id: str, new_text: str) -> str:
    pattern = rf'(<(?:text|tspan)\b[^>]*\bid="{re.escape(element_id)}"[^>]*>)(.*?)(</(?:text|tspan)>)'
    replaced, count = re.subn(
        pattern,
        lambda m: f"{m.group(1)}{html.escape(new_text)}{m.group(3)}",
        svg,
        count=1,
        flags=re.DOTALL,
    )
    if count == 0:
        raise RuntimeError(f"Could not locate id={element_id!r} in SVG")
    return replaced


def replace_marker_block(svg: str, start_marker: str, end_marker: str, inner: str) -> str:
    pattern = rf"({re.escape(start_marker)})(.*?)({re.escape(end_marker)})"
    replaced, count = re.subn(
        pattern,
        lambda m: f"{m.group(1)}\n{inner}\n    {m.group(3)}",
        svg,
        count=1,
        flags=re.DOTALL,
    )
    if count == 0:
        raise RuntimeError(f"Could not locate markers {start_marker}..{end_marker}")
    return replaced


def build_heatmap_cells(days: list[dict]) -> str:
    cols, rows = 36, 6
    recent = days[-(cols * rows) :]
    while len(recent) < cols * rows:
        recent.insert(0, {"date": "", "contributionCount": 0})

    max_count = max((d["contributionCount"] for d in recent), default=1) or 1
    buckets: dict[str, list[tuple[int, int]]] = {
        "#161b22": [],
        "#0e4429": [],
        "#006d32": [],
        "#26a641": [],
        "#39d353": [],
    }
    for idx, day in enumerate(recent):
        col = idx // rows
        row = idx % rows
        x = 28 + col * 15
        y = 354 + row * 14
        cnt = day["contributionCount"]
        if cnt == 0:
            color = "#161b22"
        elif cnt <= max(1, max_count * 0.15):
            color = "#0e4429"
        elif cnt <= max(2, max_count * 0.35):
            color = "#006d32"
        elif cnt <= max(4, max_count * 0.65):
            color = "#26a641"
        else:
            color = "#39d353"
        buckets[color].append((x, y))

    lines = []
    for color, cls in (
        ("#161b22", ""),
        ("#0e4429", ""),
        ("#006d32", ' class="hot-cell"'),
        ("#26a641", ' class="hot-cell-2"'),
        ("#39d353", ' class="hot-cell"'),
    ):
        rects = "".join(
            f'<rect x="{x}" y="{y}" width="11" height="11" rx="2"/>'
            for x, y in buckets[color]
        )
        lines.append(f'    <g fill="{color}"{cls}>{rects}</g>')
    return "\n".join(lines)


def build_terminal_lines(commits: list[dict], repo_count: int) -> str:
    rows = ['    <g class="terminal-lines mono" font-size="10.5">', '      <text x="314" y="152" fill="#3fb950">$ git log --oneline -n 6</text>']
    y_start = 166
    for i, item in enumerate(commits[:6]):
        sha = (item.get("sha") or "")[:7]
        repo_full = (item.get("repository") or {}).get("name") or OWNER
        msg = ((item.get("commit") or {}).get("message") or "update").splitlines()[0].strip()
        label = f"{repo_full}: {msg}"
        if len(label) > 34:
            label = label[:31] + "..."
        y = y_start + i * 14
        rows.append(
            f'      <text x="314" y="{y}" fill="#79c0ff">{html.escape(sha)} <tspan fill="#e6edf3">{html.escape(label)}</tspan></text>'
        )
    rows.append('      <text x="314" y="250" fill="#3fb950">$ hopvorn --version <tspan fill="#a5d6ff">[v1.0.0]</tspan></text>')
    rows.append(f'      <text x="314" y="264" fill="#e6edf3">listening: {repo_count} repos · Tamil Nadu</text>')
    rows.append('      <text x="314" y="278" fill="#3fb950">$ _</text>')
    rows.append("    </g>")
    return "\n".join(rows)


def main() -> int:
    gql = gh_request(
        "https://api.github.com/graphql",
        method="POST",
        body={"query": GRAPHQL_QUERY, "variables": {"login": OWNER}},
    )
    user = gql["data"]["user"]
    public_repos = int(user["repositories"]["totalCount"])
    total_prs = int(user["pullRequests"]["totalCount"])
    contrib_coll = user["contributionsCollection"]
    cal = contrib_coll["contributionCalendar"]
    total_contributions = int(cal["totalContributions"])
    days = [d for w in cal["weeks"] for d in w["contributionDays"]]
    cur_streak, best_streak = compute_streaks(days)

    q_commits = urllib.parse.urlencode(
        {"q": f"author:{OWNER}", "sort": "author-date", "order": "desc", "per_page": "6"}
    )
    commit_search = gh_request(
        f"https://api.github.com/search/commits?{q_commits}",
        accept="application/vnd.github+json",
    )
    total_commits = max(
        int(commit_search.get("total_count", 0)),
        int(contrib_coll.get("totalCommitContributions", 0)),
    )
    recent_commits = commit_search.get("items", [])

    # 1. about-stats-card.svg
    about_path = ASSETS / "about-stats-card.svg"
    about_svg = about_path.read_text(encoding="utf-8")
    about_svg = replace_id_text(about_svg, "meta-repos", str(public_repos))
    about_svg = replace_id_text(about_svg, "stat-commits", str(total_commits))
    about_svg = replace_id_text(about_svg, "stat-prs", str(total_prs))
    about_svg = replace_id_text(about_svg, "stat-repos", str(public_repos))
    about_svg = replace_id_text(about_svg, "stat-streak", f"{best_streak}D")
    ET.fromstring(about_svg)
    about_path.write_text(about_svg, encoding="utf-8")

    # 2. projects-activity-showcase.svg
    act_path = ASSETS / "projects-activity-showcase.svg"
    act_svg = act_path.read_text(encoding="utf-8")
    cur_label = f"{cur_streak} day" if cur_streak == 1 else f"{cur_streak} days"
    best_label = f"{best_streak} day" if best_streak == 1 else f"{best_streak} days"
    act_svg = replace_id_text(act_svg, "act-cur-streak", cur_label)
    act_svg = replace_id_text(act_svg, "act-best-streak", best_label)
    act_svg = replace_id_text(act_svg, "act-this-year", str(total_contributions))
    act_svg = replace_id_text(act_svg, "act-repos", str(public_repos))
    act_svg = replace_marker_block(
        act_svg,
        "<!-- LIVE_HEATMAP_START -->",
        "<!-- LIVE_HEATMAP_END -->",
        build_heatmap_cells(days),
    )
    ET.fromstring(act_svg)
    act_path.write_text(act_svg, encoding="utf-8")

    # 3. pixel-room-hero.svg
    hero_path = ASSETS / "pixel-room-hero.svg"
    hero_svg = hero_path.read_text(encoding="utf-8")
    if recent_commits:
        hero_svg = replace_marker_block(
            hero_svg,
            "<!-- LIVE_TERMINAL_START -->",
            "<!-- LIVE_TERMINAL_END -->",
            build_terminal_lines(recent_commits, public_repos),
        )
    ET.fromstring(hero_svg)
    hero_path.write_text(hero_svg, encoding="utf-8")

    print(
        f"Updated stats: commits={total_commits}, prs={total_prs}, "
        f"repos={public_repos}, contributions={total_contributions}, "
        f"streak={cur_streak}d (best {best_streak}d)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
