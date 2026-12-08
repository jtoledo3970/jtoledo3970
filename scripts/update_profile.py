#!/usr/bin/env python3
"""Update GitHub profile README with merged OSS contributions and latest blog posts.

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


def fetch_merged_prs(username: str, token: str | None) -> list[dict[str, Any]]:
    query = f"author:{username} type:pr is:merged -user:{username}"
    prs: list[dict[str, Any]] = []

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
        prs.extend(items)
        if len(items) < 100 or len(prs) >= data.get("total_count", 0):
            break

    return prs


def fetch_repo_metadata(repo_full_name: str, token: str | None) -> dict[str, Any]:
    url = f"https://api.github.com/repos/{repo_full_name}"
    try:
        return github_get_json(url, token)
    except urllib.error.HTTPError as exc:
        print(f"Warning: could not fetch metadata for {repo_full_name}: {exc}", file=sys.stderr)
        return {}


def build_oss_section(username: str, token: str | None) -> str:
    raw_prs = fetch_merged_prs(username, token)

    grouped: dict[str, list[dict[str, Any]]] = {}
    filtered_prs: list[dict[str, Any]] = []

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
        }
        grouped.setdefault(repo_name, []).append(pr_record)
        filtered_prs.append(pr_record)

    if not grouped:
        return "_No public merged pull requests found yet._"

    repo_rows: list[dict[str, Any]] = []
    for repo_name, pr_list in grouped.items():
        pr_list.sort(key=lambda p: p["merged_dt"], reverse=True)
        meta = fetch_repo_metadata(repo_name, token)
        repo_rows.append(
            {
                "repo": repo_name,
                "language": meta.get("language") or "—",
                "stars": meta.get("stargazers_count"),
                "count": len(pr_list),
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
        pr_query = urllib.parse.quote_plus(f"is:pr author:{username} is:merged")
        prs_link = f"[{row['count']}](https://github.com/{repo}/pulls?q={pr_query})"
        latest = row["latest_pr"]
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
