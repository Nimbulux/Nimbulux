#!/usr/bin/env python3
"""Snapshot the profile owner's public repositories and pinned repos.

Writes data/repos.json with:

  owner, generated_at, summary, repos (public + forks), pinned

Fields that change on every push (pushed_at / updated_at / size) are left
out on purpose: the scheduled job only commits when the stored data really
changed, and those fields would make it commit on every run.

GH_TOKEN is optional for the public repo list (it just raises the rate
limit) but required for the GraphQL query that exposes pinned
repositories -- there is no REST endpoint for pinned items.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://api.github.com"
GRAPHQL = f"{API}/graphql"
OUT = Path("data/repos.json")

OWNER = os.environ.get("REPO_OWNER") or "Nimbulux"
TOKEN = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")

PINNED_QUERY = """
query PinnedRepos($login: String!) {
  user(login: $login) {
    pinnedItems(first: 6, types: [REPOSITORY]) {
      nodes {
        ... on Repository {
          name
          nameWithOwner
          description
          url
          homepageUrl
          stargazerCount
          forkCount
          isFork
          isArchived
          createdAt
          primaryLanguage { name }
          repositoryTopics(first: 20) { nodes { topic { name } } }
        }
      }
    }
  }
}
"""


def _request(url: str, *, method: str = "GET", payload: dict | None = None) -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Nimbulux-profile-data",
    }
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"

    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"GitHub API {exc.code} for {url}: {body}") from exc


def fetch_public_repos(owner: str) -> list[dict]:
    repos: list[dict] = []
    page = 1
    while True:
        batch = _request(
            f"{API}/users/{owner}/repos?per_page=100&type=owner&page={page}"
        )
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    # The list endpoint omits `parent` for forks; fetch those few details
    # individually so the JSON can record where each fork came from.
    for repo in repos:
        if repo.get("fork") and not repo.get("parent"):
            try:
                repo["parent"] = _request(
                    f"{API}/repos/{repo['full_name']}"
                ).get("parent")
            except Exception as exc:  # noqa: BLE001 - keep the rest of the data
                print(
                    f"warning: no fork parent for {repo['full_name']}: {exc}",
                    file=sys.stderr,
                )
    return repos


def trim_repo(repo: dict) -> dict:
    license_info = repo.get("license") or {}
    parent = repo.get("parent") or {}
    return {
        "name": repo["name"],
        "full_name": repo["full_name"],
        "description": repo.get("description") or "",
        "url": repo["html_url"],
        "homepage": repo.get("homepage") or None,
        "language": repo.get("language"),
        "topics": sorted(repo.get("topics") or []),
        "stars": repo.get("stargazers_count", 0),
        "forks": repo.get("forks_count", 0),
        "license": license_info.get("spdx_id")
        if license_info.get("spdx_id") not in (None, "NOASSERTION")
        else None,
        "fork": bool(repo.get("fork")),
        "fork_of": parent.get("full_name"),
        "fork_of_url": parent.get("html_url"),
        "archived": bool(repo.get("archived")),
        "template": bool(repo.get("is_template")),
        "created_at": repo.get("created_at"),
    }


def fetch_pinned(owner: str) -> list[dict]:
    data = _request(
        GRAPHQL,
        method="POST",
        payload={"query": PINNED_QUERY, "variables": {"login": owner}},
    )
    if data.get("errors"):
        message = "; ".join(error.get("message", "?") for error in data["errors"])
        raise RuntimeError(f"GraphQL error: {message}")

    user = (data.get("data") or {}).get("user") or {}
    nodes = (user.get("pinnedItems") or {}).get("nodes") or []
    return [trim_pinned(node) for node in nodes if node]


def trim_pinned(node: dict) -> dict:
    topics = [
        entry["topic"]["name"]
        for entry in (node.get("repositoryTopics") or {}).get("nodes") or []
        if entry and entry.get("topic")
    ]
    return {
        "name": node["name"],
        "full_name": node.get("nameWithOwner"),
        "description": node.get("description") or "",
        "url": node.get("url"),
        "homepage": node.get("homepageUrl") or None,
        "language": (node.get("primaryLanguage") or {}).get("name"),
        "topics": sorted(topics),
        "stars": node.get("stargazerCount", 0),
        "forks": node.get("forkCount", 0),
        "fork": bool(node.get("isFork")),
        "archived": bool(node.get("isArchived")),
        "created_at": node.get("createdAt"),
    }


def read_previous() -> dict:
    if not OUT.exists():
        return {}
    try:
        return json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def build_document(owner: str, previous: dict) -> dict:
    repos = [trim_repo(repo) for repo in fetch_public_repos(owner)]
    repos.sort(key=lambda repo: repo["full_name"].lower())

    languages: dict[str, int] = {}
    for repo in repos:
        if repo["language"]:
            languages[repo["language"]] = languages.get(repo["language"], 0) + 1

    summary = {
        "repos": len(repos),
        "originals": sum(1 for repo in repos if not repo["fork"]),
        "forks": sum(1 for repo in repos if repo["fork"]),
        "stars": sum(repo["stars"] for repo in repos),
        "forks_total": sum(repo["forks"] for repo in repos),
        "languages": dict(sorted(languages.items(), key=lambda item: (-item[1], item[0]))),
    }

    try:
        pinned = fetch_pinned(owner)
    except Exception as exc:  # noqa: BLE001 - degrade instead of losing data
        print(f"warning: cannot fetch pinned repos ({exc})", file=sys.stderr)
        pinned = previous.get("pinned", [])

    return {
        "owner": owner,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": summary,
        "repos": repos,
        "pinned": pinned,
    }


def main() -> int:
    document = build_document(OWNER, read_previous())
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    summary = document["summary"]
    print(
        f"wrote {OUT}: {summary['repos']} repos "
        f"({summary['originals']} originals, {summary['forks']} forks), "
        f"{len(document['pinned'])} pinned"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
