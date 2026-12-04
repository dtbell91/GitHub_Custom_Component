"""Install a custom integration that is not already on disk."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import tempfile

from homeassistant.core import HomeAssistant

from .const import TRACK_BRANCH
from .errors import ComponentInvalid, ManifestNotFound
from .github_client import GitHubClient
from .installer import install_new_archive
from .repo import folder_name_error, normalize_branch, parse_github_repo, split_slug
from .updater import resolve_target


@dataclass(frozen=True)
class DeployComponent:
    """One integration found in a repository."""

    domain: str
    name: str
    version: str
    config_flow: bool
    dependencies: tuple[str, ...]


@dataclass(frozen=True)
class DeployScan:
    """Repository commit and the integrations that can be deployed from it."""

    slug: str
    branch: str
    sha: str
    components: tuple[DeployComponent, ...]
    release_tag: str | None = None


def component_from_manifest(data: dict, *, directory_name: str | None) -> DeployComponent:
    """Validate a manifest for a new install.

    ``directory_name`` is the ``custom_components`` child. A root manifest
    passes ``None`` and may use any safe domain.
    """

    domain = data.get("domain")
    name = data.get("name")
    version = data.get("version")
    if not isinstance(domain, str) or not isinstance(name, str) or not isinstance(version, str):
        raise ComponentInvalid(
            "manifest.json needs a domain, name, and version before it can be deployed."
        )
    domain = domain.strip()
    name = name.strip()
    version = version.strip()
    if not domain or not name or not version:
        raise ComponentInvalid(
            "manifest.json needs a domain, name, and version before it can be deployed."
        )
    if directory_name is not None and domain != directory_name:
        raise ComponentInvalid(
            f"Remote manifest domain is {domain!r}, expected {directory_name!r}."
        )
    problem = folder_name_error(domain)
    if problem:
        raise ComponentInvalid(problem)
    dependencies = data.get("dependencies") or []
    if not isinstance(dependencies, list) or not all(isinstance(item, str) for item in dependencies):
        raise ComponentInvalid("manifest.json dependencies must be a list of integration domains.")
    return DeployComponent(
        domain=domain,
        name=name,
        version=version,
        config_flow=bool(data.get("config_flow")),
        dependencies=tuple(dependencies),
    )


async def discover_components(
    client: GitHubClient, owner: str, repo: str, ref: str
) -> tuple[DeployComponent, ...]:
    """Find loadable integrations at the repository root or under custom_components."""

    found: dict[str, DeployComponent] = {}
    invalid = 0
    if await client.file_exists(owner, repo, "manifest.json", ref):
        if not await client.file_exists(owner, repo, "__init__.py", ref):
            invalid += 1
        else:
            invalid += _remember(
                found, await _read_component(client, owner, repo, ref, "", None)
            )
    for entry in await client.list_contents(owner, repo, "custom_components", ref):
        if entry.get("type") != "dir":
            continue
        directory = str(entry.get("name") or "")
        if not directory or directory.startswith("."):
            continue
        base = f"custom_components/{directory}"
        if not await client.file_exists(owner, repo, f"{base}/manifest.json", ref):
            continue
        if not await client.file_exists(owner, repo, f"{base}/__init__.py", ref):
            invalid += 1
            continue
        invalid += _remember(
            found, await _read_component(client, owner, repo, ref, base, directory)
        )
    if found:
        return tuple(sorted(found.values(), key=lambda item: item.domain))
    if invalid:
        raise ComponentInvalid(
            "The repository manifest needs a domain, name, version, and __init__.py."
        )
    raise ManifestNotFound("Could not find a loadable custom integration in the repository.")


async def find_deploy_targets(
    session,
    token: str | None,
    repo_url: str,
    branch: str | None,
    track: str = TRACK_BRANCH,
) -> DeployScan:
    """Resolve the branch tip, or the latest release, and list integrations that can be deployed."""

    parsed = parse_github_repo(repo_url)
    branch_name = normalize_branch(branch or parsed.branch)
    client = GitHubClient(session, token)
    await client.get_repo(parsed.owner, parsed.repo)
    await client.get_commit(parsed.owner, parsed.repo, branch_name)
    target = await resolve_target(
        client, owner=parsed.owner, repo=parsed.repo, branch=branch_name, track=track
    )
    commit = await client.get_commit(parsed.owner, parsed.repo, target.ref)
    components = await discover_components(client, parsed.owner, parsed.repo, commit.sha)
    return DeployScan(
        slug=parsed.slug,
        branch=branch_name,
        sha=commit.sha,
        components=components,
        release_tag=target.release.tag if target.release else None,
    )


async def deploy_archive(
    hass: HomeAssistant,
    session,
    token: str | None,
    slug: str,
    sha: str,
    folder: str,
) -> str:
    """Download one commit and create its custom component folder."""

    owner, repo = split_slug(slug)

    def _prepare() -> Path:
        return Path(tempfile.mkdtemp(prefix="github-custom-component-deploy-"))

    temp_dir = await hass.async_add_executor_job(_prepare)
    zip_path = temp_dir / "repo.zip"
    try:
        client = GitHubClient(session, token)
        await client.download_archive(owner, repo, sha, zip_path)
        return await hass.async_add_executor_job(
            install_new_archive,
            zip_path,
            Path(hass.config.config_dir),
            folder,
        )
    finally:
        await hass.async_add_executor_job(shutil.rmtree, temp_dir, True)


def _remember(found: dict[str, DeployComponent], component: DeployComponent | None) -> int:
    """Store a valid component. Return 1 when the manifest was rejected."""

    if component is None:
        return 1
    found[component.domain] = component
    return 0


async def _read_component(
    client: GitHubClient,
    owner: str,
    repo: str,
    ref: str,
    directory: str,
    directory_name: str | None,
) -> DeployComponent | None:
    path = f"{directory}/manifest.json" if directory else "manifest.json"
    try:
        text = await client.get_text_file(owner, repo, path, ref)
        data = json.loads(text)
    except (ManifestNotFound, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return component_from_manifest(data, directory_name=directory_name)
    except ComponentInvalid:
        return None
