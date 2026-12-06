"""Fetch live GitHub stats and update profile SVGs idempotently."""

from __future__ import annotations

import html
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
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


def gh_request(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    accept: str = "application/vnd.github+json",
) -> dict | list:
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


def replace_markdown_block(text: str, start_marker: str, end_marker: str, inner: str) -> str:
    pattern = rf"({re.escape(start_marker)})(.*?)({re.escape(end_marker)})"
    replaced, count = re.subn(
        pattern,
        lambda m: f"{m.group(1)}\n{inner}\n{m.group(3)}",
        text,
        count=1,
        flags=re.DOTALL,
    )
    if count == 0:
        raise RuntimeError(f"Could not locate markers {start_marker}..{end_marker}")
    return replaced


def _md_escape(value: str) -> str:
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _to_utc_key_and_label(raw_ts: str) -> tuple[str, str]:
    if not raw_ts:
        return "", ""
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return raw_ts, raw_ts[:16].replace("T", " ")


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_live_activity_markdown(
    events: list[dict],
    commits: list[dict],
    stats: dict[str, int],
) -> str:
    summary = (
        f"**{stats['commits']}** commits · "
        f"**{stats['prs']}** PRs · "
        f"**{stats['repos']}** public repos · "
        f"**{stats['contributions']}** contributions this year · "
        f"**{stats['cur_streak']}d** active streak"
    )
    items: list[tuple[str, str, str, str, str]] = []

    for ev in events:
        ev_type = ev.get("type", "")
        repo_full = (ev.get("repo") or {}).get("name") or f"{OWNER}/{OWNER}"
        repo_short = repo_full.split("/")[-1]
        repo_url = f"https://github.com/{repo_full}"
        sort_ts, ts = _to_utc_key_and_label(ev.get("created_at") or "")
        payload = ev.get("payload") or {}

        if ev_type == "ReleaseEvent" and payload.get("action") == "published":
            rel = payload.get("release") or {}
            tag = rel.get("tag_name") or "release"
            rel_url = rel.get("html_url") or f"{repo_url}/releases/tag/{tag}"
            items.append(
                (sort_ts, ts, "Release", f"Published [`{tag}`]({rel_url})", f"[`{repo_short}`]({repo_url})")
            )
        elif ev_type == "PullRequestEvent":
            pr = payload.get("pull_request") or {}
            num = pr.get("number")
            if not num:
                continue
            raw_title = _md_escape(pr.get("title") or "")
            pr_url = pr.get("html_url") or f"{repo_url}/pull/{num}"
            merged = pr.get("merged", False)
            action = (
                "Merged"
                if (payload.get("action") == "closed" and merged)
                else (payload.get("action") or "updated").capitalize()
            )
            if action not in {"Merged", "Opened"}:
                continue
            detail = (
                f"[#{num} {_truncate(raw_title, 54)}]({pr_url})"
                if raw_title
                else f"[Pull Request #{num}]({pr_url})"
            )
            items.append((sort_ts, ts, f"PR {action}", detail, f"[`{repo_short}`]({repo_url})"))
        elif ev_type == "CreateEvent":
            ref_type = payload.get("ref_type") or "ref"
            ref = payload.get("ref") or ""
            if ref_type == "tag":
                items.append(
                    (sort_ts, ts, "Tag", f"Tagged [`{ref}`]({repo_url}/releases/tag/{ref})", f"[`{repo_short}`]({repo_url})")
                )
            elif ref_type == "repository":
                items.append((sort_ts, ts, "Repo", f"Created [`{repo_short}`]({repo_url})", f"[`{repo_short}`]({repo_url})"))

    for item in commits[:10]:
        sha = (item.get("sha") or "")[:7]
        repo_full = (item.get("repository") or {}).get("full_name") or f"{OWNER}/{OWNER}"
        repo_short = repo_full.split("/")[-1]
        repo_url = f"https://github.com/{repo_full}"
        msg = _md_escape(((item.get("commit") or {}).get("message") or "update").splitlines()[0])
        if msg.startswith("Merge pull request #"):
            continue
        sort_ts, ts = _to_utc_key_and_label(((item.get("commit") or {}).get("author") or {}).get("date") or "")
        html_url = item.get("html_url") or repo_url
        if sort_ts and sha:
            items.append(
                (sort_ts, ts, "Commit", f"[`{sha}`]({html_url}) {_truncate(msg, 56)}", f"[`{repo_short}`]({repo_url})")
            )

    items.sort(key=lambda row: row[0], reverse=True)

    rows: list[str] = [
        summary,
        "",
        "| Date (UTC) | Event | Details | Repository |",
        "| :--- | :--- | :--- | :--- |",
    ]
    seen_keys: set[tuple[str, str, str]] = set()
    for _, ts, kind, detail, repo_link in items:
        key = (kind, detail, repo_link)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        rows.append(f"| `{ts}` | `{kind}` | {detail} | {repo_link} |")
        if len(seen_keys) >= 8:
            break

    return "\n".join(rows)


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
    rows.append('      <text x="314" y="250" fill="#3fb950">$ retrivellum --version <tspan fill="#a5d6ff">[v0.1.0]</tspan></text>')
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
    assert isinstance(gql, dict)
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
    assert isinstance(commit_search, dict)
    total_commits = max(
        int(commit_search.get("total_count", 0)),
        int(contrib_coll.get("totalCommitContributions", 0)),
    )
    recent_commits = commit_search.get("items", [])

    events_raw = gh_request(
        f"https://api.github.com/users/{OWNER}/events/public?per_page=30",
        accept="application/vnd.github+json",
    )
    events = events_raw if isinstance(events_raw, list) else []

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

    # 4. README.md live activity section
    readme_path = ROOT / "README.md"
    readme_md = readme_path.read_text(encoding="utf-8")
    if "<!-- LIVE_ACTIVITY_START -->" in readme_md:
        readme_md = replace_markdown_block(
            readme_md,
            "<!-- LIVE_ACTIVITY_START -->",
            "<!-- LIVE_ACTIVITY_END -->",
            build_live_activity_markdown(
                events,
                recent_commits,
                {
                    "commits": total_commits,
                    "prs": total_prs,
                    "repos": public_repos,
                    "contributions": total_contributions,
                    "cur_streak": cur_streak,
                },
            ),
        )
        readme_path.write_text(readme_md, encoding="utf-8")

    print(
        f"Updated stats: commits={total_commits}, prs={total_prs}, "
        f"repos={public_repos}, contributions={total_contributions}, "
        f"streak={cur_streak}d (best {best_streak}d)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
