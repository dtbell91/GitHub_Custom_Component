"""Check GitHub and decide whether an installed integration should update."""

from __future__ import annotations

from dataclasses import dataclass

from .const import TRACK_RELEASES
from .github_client import GitHubClient, ReleaseInfo
from .policy import Decision, decide_check
from .repo import version_displays


@dataclass(frozen=True)
class Target:
    """The ref a check compares against: a branch, or the latest release's tag."""

    ref: str
    release: ReleaseInfo | None = None


async def resolve_target(
    client: GitHubClient, *, owner: str, repo: str, branch: str, track: str
) -> Target:
    """Return what "latest" means for this entry."""

    if track == TRACK_RELEASES:
        release = await client.get_latest_release(owner, repo)
        return Target(ref=release.tag, release=release)
    return Target(ref=branch)


@dataclass(frozen=True)
class Evaluation:
    """Result of comparing the local integration with GitHub."""

    remote_sha: str
    remote_version: str
    commit_message: str
    local_version: str
    decision: Decision
    installed_display: str
    latest_display: str
    release_url: str | None = None

    @property
    def update_available(self) -> bool:
        """Return whether the Update entity should offer an install."""

        return self.decision.update_available


async def evaluate_update(
    client: GitHubClient,
    *,
    owner: str,
    repo: str,
    branch: str,
    folder: str,
    local_version: str,
    bootstrapped: bool,
    installed_sha: str | None,
    update_mode: str,
    paused: bool = False,
    release: ReleaseInfo | None = None,
) -> Evaluation:
    """Fetch the remote commit and manifest, then apply the update policy.

    ``branch`` is the ref to compare against: a branch name, or the tag of
    ``release`` when the entry follows releases.
    """

    commit = await client.get_commit(owner, repo, branch)
    manifest = await client.get_manifest(owner, repo, commit.sha, folder)
    decision = decide_check(
        previous_sha=installed_sha,
        previous_bootstrapped=bootstrapped,
        remote_sha=commit.sha,
        local_version=local_version,
        remote_version=manifest.version,
        update_mode=update_mode,
        paused=paused,
    )
    installed_display, latest_display = version_displays(
        local_version=local_version,
        local_sha=decision.installed_sha,
        remote_version=manifest.version,
        remote_sha=commit.sha,
    )
    return Evaluation(
        remote_sha=commit.sha,
        remote_version=manifest.version,
        commit_message=release.notes if release else commit.message,
        local_version=local_version,
        decision=decision,
        installed_display=installed_display,
        latest_display=latest_display,
        release_url=release.url if release else None,
    )


def in_sync_displays(version: str) -> tuple[str, str]:
    """Version strings after a successful install of the commit just checked."""

    return version, version


def check_status_text(
    *,
    success: bool,
    error: str | None,
    installed: str | None,
    latest: str | None,
    update_available: bool,
    paused: bool,
) -> str:
    """One line the device page can show after a GitHub check."""

    if not success:
        detail = error.strip() if error else "GitHub check failed."
        return f"Check failed: {detail}"
    if not installed or not latest:
        return "No check result yet."
    if paused and update_available:
        return f"Paused on {installed}. Latest on the branch is {latest}."
    if paused:
        return f"Paused on {installed}."
    if update_available:
        return f"Update available: {installed} → {latest}."
    return f"Up to date at {installed}."


def status_attributes(
    *,
    folder: str,
    repo: str,
    branch: str,
    installed_sha: str | None,
    remote_sha: str | None,
    paused: bool = False,
    track: str = "branch",
    release_tag: str | None = None,
) -> dict[str, str | None]:
    """Extra state attributes. These must never include a token."""

    return {
        "folder": folder,
        "repository": repo,
        "branch": branch,
        "tracking": track,
        "latest_release": release_tag,
        "installed_commit": installed_sha,
        "latest_commit": remote_sha,
        "paused": "true" if paused else "false",
    }
