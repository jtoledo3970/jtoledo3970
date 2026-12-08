#!/usr/bin/env python3
"""Update GitHub profile README with merged OSS contributions and latest blog posts.

Automatically captures:
1. Direct merged PRs authored by USERNAME on external public repos.
2. Carried-over / cherry-picked commits: when a PR authored by USERNAME is closed
   unmerged and a maintainer carries the commit into another merged PR in the same
   repo (detected via PR timeline cross-references / comments and verified against
   the merged PR's commit authors or Co-authored-by trailers).
3. Any manually specified PRs in EXTRA_PRS (escape hatch when a maintainer copies a
   fix onto a release branch without preserving GitHub commit authorship).

Uses only the Python standard library so GitHub Actions requires zero pip installs.
"""

from __future__ import annotations

import email.utils
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# --- Configuration -----------------------------------------------------------

USERNAME = os.environ.get("GITHUB_USERNAME", "jtoledo3970")
README_PATH = Path(os.environ.get("README_PATH", "README.md"))
BLOG_RSS_URL = os.environ.get("BLOG_RSS_URL", "https://enigmatracer.com/rss.xml")

MAX_REPOS_IN_TABLE = 15
MAX_RECENT_PRS = 10
MAX_BLOG_POSTS = 5

# Optional: exclude legacy tutorial/quiz repos or noise from the showcase table.
# Use lowercase "owner/repo". Edit freely!
EXCLUDE_REPOS: set[str] = {
    "aniket965/hello-world",
    "appcoda/print2pdf",
    "ebazhanov/linkedin-skill-assessments-quizzes",
    "freecodecamp/guide",
    "mwgg/airports",
}

# Optional manual escape hatch for contributions that GitHub APIs can't auto-link
# (e.g. a maintainer copied your patch directly without keeping commit authorship).
# Format: "owner/repo#123"
EXTRA_PRS: list[str] = []

OSS_START = "<!-- OSS-CONTRIBUTIONS:START -->"
OSS_END = "<!-- OSS-CONTRIBUTIONS:END -->"
BLOG_START = "<!-- BLOG-POSTS:START -->"
BLOG_END = "<!-- BLOG-POSTS:END -->"

# --- HTTP helpers ------------------------------------------------------------


def github_get_json(url: str, token: str | None) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"{USERNAME}-profile-updater",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_url_text(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"{USERNAME}-profile-updater"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


# --- Formatting helpers ------------------------------------------------------


def format_stars(count: int | None) -> str:
    if count is None:
        return "—"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def parse_iso_date(value: str | None) -> datetime:
    if not value:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def format_month_year(dt: datetime) -> str:
    return dt.strftime("%b %Y")


def escape_md_link_text(text: str) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    return (
        clean.replace("\\", "\\\\")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("|", "\\|")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def replace_section(content: str, start_marker: str, end_marker: str, body: str) -> str:
    pattern = re.compile(
        rf"({re.escape(start_marker)})(.*?)({re.escape(end_marker)})",
        flags=re.DOTALL,
    )
    if not pattern.search(content):
        raise ValueError(f"Markers {start_marker} / {end_marker} not found in README")
    replacement = f"{start_marker}\n{body.strip()}\n{end_marker}"
    return pattern.sub(lambda _: replacement, content, count=1)


# --- GitHub contributions ----------------------------------------------------


def search_issues(query: str, token: str | None) -> list[dict[str, Any]]:
    items_all: list[dict[str, Any]] = []

    # GitHub Search API caps at 1,000 results (10 pages of 100).
    for page in range(1, 11):
        params = urllib.parse.urlencode(
            {
                "q": query,
                "sort": "updated",
                "order": "desc",
                "per_page": 100,
                "page": page,
            }
        )
        url = f"https://api.github.com/search/issues?{params}"
        data = github_get_json(url, token)
        items = data.get("items", [])
        if not items:
            break
        items_all.extend(items)
        if len(items) < 100 or len(items_all) >= data.get("total_count", 0):
            break

    return items_all


def fetch_repo_metadata(repo_full_name: str, token: str | None) -> dict[str, Any]:
    url = f"https://api.github.com/repos/{repo_full_name}"
    try:
        return github_get_json(url, token)
    except urllib.error.HTTPError as exc:
        print(f"Warning: could not fetch metadata for {repo_full_name}: {exc}", file=sys.stderr)
        return {}


def pr_contains_user_commit(
    repo_name: str,
    pr_number: int,
    username: str,
    token: str | None,
) -> bool:
    """Return True if any commit in the PR is authored or co-authored by username."""
    uname_lower = username.lower()
    coauthor_re = re.compile(
        rf"^co-authored-by:.*\b{re.escape(uname_lower)}\b",
        flags=re.IGNORECASE | re.MULTILINE,
    )
    for page in range(1, 4):
        url = f"https://api.github.com/repos/{repo_name}/pulls/{pr_number}/commits?per_page=100&page={page}"
        try:
            commits = github_get_json(url, token)
        except urllib.error.HTTPError as exc:
            print(
                f"Warning: could not fetch commits for {repo_name}#{pr_number}: {exc}",
                file=sys.stderr,
            )
            return False
        if not commits:
            break
        for c in commits:
            author_login = ((c.get("author") or {}).get("login") or "").lower()
            if author_login == uname_lower:
                return True
            author_email = ((c.get("commit", {}).get("author") or {}).get("email") or "").lower()
            if author_email.startswith(f"{uname_lower}@") or author_email.endswith(
                f"+{uname_lower}@users.noreply.github.com"
            ):
                return True
            msg = c.get("commit", {}).get("message") or ""
            if coauthor_re.search(msg):
                return True
        if len(commits) < 100:
            break
    return False


def fetch_carried_over_prs(
    username: str,
    already_seen: set[tuple[str, int]],
    token: str | None,
) -> list[dict[str, Any]]:
    """Find closed-unmerged PRs whose commits were carried into a merged same-repo PR."""
    closed_unmerged = search_issues(
        f"author:{username} type:pr is:closed is:unmerged -user:{username}",
        token,
    )

    candidates: dict[tuple[str, int], dict[str, Any] | None] = {}

    for item in closed_unmerged:
        repo_name = item.get("repository_url", "").removeprefix("https://api.github.com/repos/")
        if not repo_name or repo_name.lower().startswith(f"{username.lower()}/"):
            continue
        if repo_name.lower() in EXCLUDE_REPOS:
            continue

        timeline_url = (
            f"https://api.github.com/repos/{repo_name}/issues/{item['number']}/timeline?per_page=100"
        )
        try:
            events = github_get_json(timeline_url, token)
        except urllib.error.HTTPError as exc:
            print(
                f"Warning: could not fetch timeline for {repo_name}#{item['number']}: {exc}",
                file=sys.stderr,
            )
            continue

        pr_link_re = re.compile(
            rf"https://github\.com/{re.escape(repo_name)}/pull/(\d+)",
            flags=re.IGNORECASE,
        )

        for ev in events:
            ev_type = ev.get("event")
            if ev_type == "cross-referenced":
                src = (ev.get("source") or {}).get("issue") or {}
                src_pr = src.get("pull_request") or {}
                src_repo = src.get("repository_url", "").removeprefix(
                    "https://api.github.com/repos/"
                )
                src_num = src.get("number")
                if (
                    src_repo.lower() == repo_name.lower()
                    and src_num
                    and src_pr.get("merged_at")
                    and (repo_name.lower(), int(src_num)) not in already_seen
                ):
                    candidates[(repo_name, int(src_num))] = {
                        "repo": repo_name,
                        "number": int(src_num),
                        "title": src["title"],
                        "url": src["html_url"],
                        "merged_dt": parse_iso_date(src_pr["merged_at"]),
                        "direct": False,
                    }
            elif ev_type == "commented":
                body = ev.get("body") or ""
                for match in pr_link_re.finditer(body):
                    ref_num = int(match.group(1))
                    if ref_num == item["number"]:
                        continue
                    if (repo_name.lower(), ref_num) in already_seen:
                        continue
                    candidates.setdefault((repo_name, ref_num), None)

    verified: list[dict[str, Any]] = []
    for (repo_name, pr_num), prefilled in candidates.items():
        record = prefilled
        if record is None:
            try:
                pr_data = github_get_json(
                    f"https://api.github.com/repos/{repo_name}/pulls/{pr_num}", token
                )
            except urllib.error.HTTPError:
                continue
            if not pr_data.get("merged_at"):
                continue
            record = {
                "repo": repo_name,
                "number": pr_num,
                "title": pr_data["title"],
                "url": pr_data["html_url"],
                "merged_dt": parse_iso_date(pr_data["merged_at"]),
                "direct": False,
            }

        if pr_contains_user_commit(repo_name, pr_num, username, token):
            verified.append(record)
            already_seen.add((repo_name.lower(), pr_num))

    return verified


def fetch_extra_prs(
    already_seen: set[tuple[str, int]],
    token: str | None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for spec in EXTRA_PRS:
        if "#" not in spec:
            continue
        repo_name, num_str = spec.rsplit("#", 1)
        try:
            pr_num = int(num_str)
        except ValueError:
            continue
        if (repo_name.lower(), pr_num) in already_seen:
            continue
        try:
            pr_data = github_get_json(
                f"https://api.github.com/repos/{repo_name}/pulls/{pr_num}", token
            )
        except urllib.error.HTTPError as exc:
            print(f"Warning: could not fetch EXTRA_PRS entry {spec}: {exc}", file=sys.stderr)
            continue
        merged_at = pr_data.get("merged_at") or pr_data.get("closed_at") or pr_data.get("updated_at")
        results.append(
            {
                "repo": repo_name,
                "number": pr_num,
                "title": pr_data["title"],
                "url": pr_data["html_url"],
                "merged_dt": parse_iso_date(merged_at),
                "direct": False,
            }
        )
        already_seen.add((repo_name.lower(), pr_num))
    return results


def build_oss_section(username: str, token: str | None) -> str:
    raw_prs = search_issues(
        f"author:{username} type:pr is:merged -user:{username}",
        token,
    )

    grouped: dict[str, list[dict[str, Any]]] = {}
    filtered_prs: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    for item in raw_prs:
        repo_url = item.get("repository_url", "")
        repo_name = repo_url.removeprefix("https://api.github.com/repos/")
        if not repo_name or repo_name.lower().startswith(f"{username.lower()}/"):
            continue
        if repo_name.lower() in EXCLUDE_REPOS:
            continue

        merged_at = (
            item.get("pull_request", {}).get("merged_at")
            or item.get("closed_at")
            or item.get("updated_at")
        )
        pr_record = {
            "repo": repo_name,
            "number": item["number"],
            "title": item["title"],
            "url": item["html_url"],
            "merged_dt": parse_iso_date(merged_at),
            "direct": True,
        }
        grouped.setdefault(repo_name, []).append(pr_record)
        filtered_prs.append(pr_record)
        seen.add((repo_name.lower(), item["number"]))

    # Also detect carried-over / cherry-picked commits and manual EXTRA_PRS.
    for extra in fetch_carried_over_prs(username, seen, token) + fetch_extra_prs(seen, token):
        repo_name = extra["repo"]
        if repo_name.lower() in EXCLUDE_REPOS:
            continue
        grouped.setdefault(repo_name, []).append(extra)
        filtered_prs.append(extra)

    if not grouped:
        return "_No public merged pull requests found yet._"

    repo_rows: list[dict[str, Any]] = []
    for repo_name, pr_list in grouped.items():
        pr_list.sort(key=lambda p: p["merged_dt"], reverse=True)
        meta = fetch_repo_metadata(repo_name, token)
        direct_count = sum(1 for p in pr_list if p.get("direct", True))
        repo_rows.append(
            {
                "repo": repo_name,
                "language": meta.get("language") or "—",
                "stars": meta.get("stargazers_count"),
                "count": len(pr_list),
                "direct_count": direct_count,
                "latest_pr": pr_list[0],
            }
        )

    # Sort primarily by most recent merged contribution, then merged PR count, then stars.
    repo_rows.sort(
        key=lambda r: (
            r["latest_pr"]["merged_dt"],
            r["count"],
            r["stars"] or 0,
        ),
        reverse=True,
    )

    total_prs = len(filtered_prs)
    total_repos = len(grouped)
    pr_word = "PR" if total_prs == 1 else "PRs"
    repo_word = "project" if total_repos == 1 else "projects"

    lines = [
        f"_Auto-updated daily · **{total_prs} merged {pr_word}** across **{total_repos} open-source {repo_word}**_",
        "",
        "| Project | Language | Stars | Merged PRs | Latest |",
        "| :--- | :--- | ---: | :---: | :--- |",
    ]

    for row in repo_rows[:MAX_REPOS_IN_TABLE]:
        repo = row["repo"]
        repo_link = f"[{repo}](https://github.com/{repo})"
        latest = row["latest_pr"]
        if row["direct_count"] > 0:
            pr_query = urllib.parse.quote_plus(f"is:pr author:{username} is:merged")
            prs_link = f"[{row['count']}](https://github.com/{repo}/pulls?q={pr_query})"
        else:
            # Carried-over / cherry-picked PR(s) where maintainer opened the release PR.
            prs_link = f"[{row['count']}]({latest['url']})"
        latest_link = f"[{format_month_year(latest['merged_dt'])}]({latest['url']})"
        lines.append(
            f"| {repo_link} | {row['language']} | {format_stars(row['stars'])} | {prs_link} | {latest_link} |"
        )

    if total_repos > MAX_REPOS_IN_TABLE:
        all_prs_query = urllib.parse.quote_plus(f"is:pr author:{username} is:merged -user:{username}")
        lines.append("")
        lines.append(
            f"[View all {total_prs} merged PRs →](https://github.com/pulls?q={all_prs_query})"
        )

    # Collapsible recent merged PR feed
    filtered_prs.sort(key=lambda p: p["merged_dt"], reverse=True)
    recent = filtered_prs[:MAX_RECENT_PRS]
    if recent:
        lines.extend(
            [
                "",
                "<details>",
                f"<summary>Recent merged pull requests (latest {len(recent)})</summary>",
                "",
            ]
        )
        for pr in recent:
            title = escape_md_link_text(pr["title"])
            date_str = pr["merged_dt"].strftime("%Y-%m-%d")
            lines.append(f"- `{pr['repo']}` — [{title}]({pr['url']}) ({date_str})")
        lines.extend(["", "</details>"])

    return "\n".join(lines)


# --- Blog RSS feed -----------------------------------------------------------


def build_blog_section(rss_url: str) -> str | None:
    if not rss_url:
        return None
    try:
        xml_text = fetch_url_text(rss_url)
        root = ET.fromstring(xml_text)
    except Exception as exc:
        print(f"Warning: skipping blog update ({exc})", file=sys.stderr)
        return None

    items = root.findall(".//item")[:MAX_BLOG_POSTS]
    if not items:
        return None

    lines = []
    for item in items:
        title = escape_md_link_text(item.findtext("title") or "Untitled")
        link = (item.findtext("link") or "").strip()
        pub_raw = (item.findtext("pubDate") or "").strip()
        date_suffix = ""
        if pub_raw:
            try:
                dt = email.utils.parsedate_to_datetime(pub_raw)
                date_suffix = f" — *{dt.strftime('%b %Y')}*"
            except (TypeError, ValueError):
                pass
        if link:
            lines.append(f"- [{title}]({link}){date_suffix}")

    return "\n".join(lines) if lines else None


# --- Entrypoint --------------------------------------------------------------


def main() -> int:
    readme_path = Path(sys.argv[1]) if len(sys.argv) > 1 else README_PATH
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    content = readme_path.read_text(encoding="utf-8")

    oss_md = build_oss_section(USERNAME, token)
    content = replace_section(content, OSS_START, OSS_END, oss_md)

    if BLOG_START in content and BLOG_END in content:
        blog_md = build_blog_section(BLOG_RSS_URL)
        if blog_md is not None:
            content = replace_section(content, BLOG_START, BLOG_END, blog_md)

    readme_path.write_text(content, encoding="utf-8")
    print(f"Updated {readme_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
