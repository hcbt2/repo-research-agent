from collections import defaultdict
from dataclasses import dataclass
import os
import re
from urllib.parse import quote

import httpx

from .contracts import Repository


SEARCH_RESULTS_PER_QUERY = 10


class GitHubError(Exception):
    pass


def github_client(transport=None):
    token = os.environ.get("GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.AsyncClient(base_url="https://api.github.com", headers=headers, timeout=15,
                             follow_redirects=False, transport=transport)


def linked_identity(value):
    if not isinstance(value, dict):
        return None
    try:
        return Repository.normalize_identity(value.get("full_name"))
    except ValueError:
        return None


@dataclass(frozen=True)
class GitHubRepository:
    identity: str
    branch: str | None
    public: bool
    archived: bool | None
    language: str | None
    license: str | None
    size: int | None
    source: str | None
    parent: str | None
    stars: int
    pushed_at: str
    topics: tuple[str, ...]

    @classmethod
    def parse(cls, data):
        identity = linked_identity(data)
        if identity is None:
            raise GitHubError("GitHub repository identity is invalid")
        size = data.get("size")
        stars = data.get("stargazers_count")
        topics = data.get("topics")
        license_info = data.get("license")
        return cls(
            identity, data.get("default_branch"),
            data.get("private") is not True and data.get("visibility") in {None, "public"}
            and data.get("disabled") is not True,
            data.get("archived"), data.get("language"),
            license_info.get("spdx_id") if isinstance(license_info, dict) else None,
            size if type(size) is int and size >= 0 else None,
            linked_identity(data.get("source")), linked_identity(data.get("parent")),
            stars if type(stars) is int and stars >= 0 else 0,
            data.get("pushed_at") if isinstance(data.get("pushed_at"), str) else "",
            tuple(sorted({topic.casefold() for topic in topics if isinstance(topic, str) and topic}))
            if isinstance(topics, list) else (),
        )

    def filter_reasons(self, constraints):
        reasons = []
        if not self.public:
            reasons.append("not_public")
        for field, actual, reason in (
            ("license_allowlist", self.license, "license"), ("languages", self.language, "language"),
        ):
            allowed = {value.strip().casefold() for value in constraints[field]}
            if allowed and (not isinstance(actual, str) or actual.casefold() not in allowed
                            or (field == "license_allowlist" and actual.upper() == "NOASSERTION")):
                reasons.append(reason)
        if not constraints["allow_archived"] and self.archived is not False:
            reasons.append("archived")
        limit = constraints["max_size_kb"]
        if limit is not None and (self.size is None or self.size > limit):
            reasons.append("size")
        return reasons


class GitHubDiscovery:
    def __init__(self, client):
        self.client = client

    async def get(self, path, **params):
        try:
            response = await self.client.get(path, params=params)
            response.raise_for_status()
            value = response.json()
        except httpx.HTTPStatusError as exc:
            raise GitHubError(f"GitHub REST returned HTTP {exc.response.status_code}") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise GitHubError("GitHub REST request failed") from exc
        if not isinstance(value, dict):
            raise GitHubError("GitHub REST response has an unexpected shape")
        return value

    async def repository(self, identity):
        return GitHubRepository.parse(await self.get(f"/repos/{identity}"))

    async def resolve_commit(self, repo, ref=None):
        try:
            branch = Repository.validate_ref(ref if ref is not None else repo.branch)
        except ValueError as exc:
            raise GitHubError("GitHub repository has no valid branch") from exc
        if ref is not None and re.fullmatch(r"[0-9a-f]{40}", branch):
            return branch
        data = await self.get(f"/repos/{repo.identity}/branches/{quote(branch, safe='')}")
        commit = data.get("commit")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            raise GitHubError("GitHub branch did not resolve to a 40-digit commit SHA")
        return sha.lower()

    async def discover(self, queries, constraints, anchor=None):
        failures = []
        identities = {}
        repeated = []
        for query in dict.fromkeys(queries):
            try:
                results = await self.get("/search/repositories", q=f"{query} fork:true",
                                         per_page=SEARCH_RESULTS_PER_QUERY)
                items = results.get("items")
                if not isinstance(items, list):
                    raise GitHubError("GitHub repository search has no result list")
                for item in items[:SEARCH_RESULTS_PER_QUERY]:
                    identity = linked_identity(item)
                    if identity is None:
                        failures.append({"query": query, "reason": "invalid search result identity"})
                    elif identity in identities:
                        repeated.append(identity)
                    else:
                        identities[identity] = None
            except GitHubError as exc:
                failures.append({"query": query, "reason": str(exc)})

        details = {anchor.identity: anchor} if anchor else {}
        canonical = {}
        for identity in identities:
            try:
                repo = details.get(identity) or await self.repository(identity)
                details[repo.identity] = repo
                canonical[identity] = repo.identity
            except GitHubError as exc:
                failures.append({"repo_identity": identity, "reason": str(exc)})

        filtered = []
        eligible = {}
        for identity in canonical.values():
            if identity in eligible:
                repeated.append(identity)
                continue
            repo = details[identity]
            reasons = repo.filter_reasons(constraints)
            if reasons:
                if not any(row["repo_identity"] == identity for row in filtered):
                    filtered.append({"repo_identity": identity, "reasons": reasons})
            else:
                eligible[identity] = repo
        deduplicated = [
            {"repo_identity": canonical.get(identity, identity),
             "kept_repo_identity": canonical.get(identity, identity), "reason": "same_identity"}
            for identity in dict.fromkeys(repeated)
            if canonical.get(identity, identity) in eligible
        ]

        lineages = defaultdict(list)
        for identity, repo in eligible.items():
            lineages[lineage_root(identity, details, canonical)].append(repo)
        anchor_root = lineage_root(anchor.identity, details, canonical) if anchor else None
        survivors = []
        for root, family in lineages.items():
            if root == anchor_root:
                deduplicated.extend(
                    {"repo_identity": repo.identity, "kept_repo_identity": anchor.identity,
                     "reason": "anchor_identity" if repo.identity == anchor.identity else "fork_lineage"}
                    for repo in family
                )
                continue
            preferred = sorted(family, key=lambda repo: repo.identity)
            preferred.sort(key=lambda repo: (repo.identity == root, repo.stars, repo.pushed_at), reverse=True)
            survivors.append((preferred[0], root, len(family) > 1))
            deduplicated.extend(
                {"repo_identity": repo.identity, "kept_repo_identity": preferred[0].identity,
                 "reason": "fork_lineage"} for repo in preferred[1:]
            )

        survivors.sort(key=lambda candidate: candidate[0].identity)
        survivors.sort(key=lambda candidate: (candidate[0].stars, candidate[0].pushed_at), reverse=True)
        repositories = []
        resolved = []
        for repo, root, had_forks in survivors:
            try:
                sha = await self.resolve_commit(repo)
            except GitHubError as exc:
                failures.append({"repo_identity": repo.identity, "reason": str(exc)})
                continue
            resolved.append(repo)
            repositories.append({
                "repo_identity": repo.identity, "ref": sha,
                "discovery": {"rank": len(resolved), "stars": repo.stars, "pushed_at": repo.pushed_at,
                              "lineage_root": root, "license": repo.license, "language": repo.language,
                              "archived": repo.archived, "size_kb": repo.size,
                              "ranking_reason": "source_repository" if had_forks and repo.identity == root
                              else "stars_and_recent_activity"},
            })

        return {"repositories": repositories, "import_failures": failures,
                "filtered": filtered, "deduplicated": deduplicated,
                "similarity_groups": similarity_groups(resolved)}


def lineage_root(identity, details, canonical):
    seen = set()
    while identity not in seen:
        seen.add(identity)
        repo = details.get(identity)
        if repo is None or not (repo.source or repo.parent):
            return identity
        link = repo.source or repo.parent
        identity = canonical.get(link, link)
    return min(seen)


def similarity_groups(repositories):
    groups = defaultdict(set)
    for repo in repositories:
        name = repo.identity.split("/", 1)[1]
        for term in set(re.split(r"[_.-]+", name)):
            if len(term) >= 3:
                groups["name", term].add(repo.identity)
        for topic in repo.topics:
            groups["topic", topic].add(repo.identity)
    # Prefer the named similarity when a topic indicates exactly the same group.
    result = []
    seen = set()
    for (basis, term), members in sorted(groups.items()):
        identities = tuple(sorted(members))
        if len(identities) >= 2 and identities not in seen:
            seen.add(identities)
            result.append({"basis": basis, "term": term, "repositories": list(identities)})
    return result

