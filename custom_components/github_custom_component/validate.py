"""Validation used by the config flow. No Home Assistant imports."""

from __future__ import annotations

import aiohttp

from .const import TRACK_BRANCH
from .errors import ArchiveError
from .github_client import GitHubClient
from .repo import folder_name_error, normalize_branch, parse_github_repo
from .updater import resolve_target


async def validate_repository(
    session: aiohttp.ClientSession,
    token: str | None,
    repo_url: str,
    branch: str | None,
    folder: str,
    track: str = TRACK_BRANCH,
) -> tuple[str, str]:
    """Confirm the repo, branch, and manifest exist. Returns slug and branch.

    When following releases, the manifest is checked at the latest release
    instead of the branch tip. The branch is still checked: rollback lists its
    recent commits.
    """

    problem = folder_name_error(folder)
    if problem:
        raise ArchiveError(problem)
    parsed = parse_github_repo(repo_url)
    branch_name = normalize_branch(branch or parsed.branch)
    client = GitHubClient(session, token)
    await client.get_repo(parsed.owner, parsed.repo)
    await client.get_commit(parsed.owner, parsed.repo, branch_name)
    target = await resolve_target(
        client, owner=parsed.owner, repo=parsed.repo, branch=branch_name, track=track
    )
    await client.get_manifest(parsed.owner, parsed.repo, target.ref, folder)
    return parsed.slug, branch_name
