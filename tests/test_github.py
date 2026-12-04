"""GitHub client, config validation, and a private-repo update."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import zipfile

import aiohttp
from aiohttp import web
import pytest

from custom_components.github_custom_component.const import (
    TRACK_BRANCH,
    TRACK_RELEASES,
    UPDATE_MODE_AUTOMATIC,
    UPDATE_MODE_MANUAL,
)
from custom_components.github_custom_component.errors import (
    ArchiveError,
    BranchNotFound,
    InvalidAuth,
    ManifestMismatch,
    NoRelease,
    RateLimited,
    RepoNotFound,
)
from custom_components.github_custom_component.github_client import GitHubClient
from custom_components.github_custom_component.installer import install_archive
from custom_components.github_custom_component.updater import evaluate_update, resolve_target
from custom_components.github_custom_component.validate import validate_repository

TOKEN = "ghp_test_token_do_not_log"


def open_session() -> aiohttp.ClientSession:
    """Use a threaded resolver so Windows tests are not stuck on aiodns."""

    connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
    return aiohttp.ClientSession(connector=connector)


class FakeGitHub:
    """Small stand-in for the GitHub REST API."""

    def __init__(self) -> None:
        self.private = True
        self.branch = "main"
        self.sha = "a" * 40
        self.version = "1.2.0"
        self.domain = "sample"
        self.folder = "sample"
        self.message = "Release 1.2.0"
        self.rate_limit = False
        self.zip_bytes = b""
        self.redirect_to: str | None = None
        self.api_authorization: str | None = None
        self.redirect_authorization: str | None = None
        self.manifest_paths = {
            "custom_components/sample/manifest.json",
        }
        # Latest published release: None means the repository has none.
        self.release: dict | None = None
        self.release_sha = "c" * 40
        self.contents_refs: list[str] = []

    def manifest_body(self) -> dict:
        raw = json.dumps(
            {"domain": self.domain, "name": "Demo", "version": self.version}
        ).encode()
        return {
            "type": "file",
            "encoding": "base64",
            "content": base64.b64encode(raw).decode(),
        }

    def authorized(self, request: web.Request) -> web.Response | None:
        authorization = request.headers.get("Authorization")
        if self.rate_limit:
            return web.Response(status=403, headers={"X-RateLimit-Remaining": "0"})
        if self.private and authorization != f"Bearer {TOKEN}":
            if authorization:
                return web.Response(status=401, text="bad token")
            return web.Response(status=404, text="hidden")
        return None


async def start_site(app: web.Application) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    return runner, f"http://127.0.0.1:{port}"


@pytest.fixture
async def github():
    """Yield a fake API base URL and the mutable GitHub state."""

    state = FakeGitHub()

    async def repo(request: web.Request) -> web.Response:
        denied = state.authorized(request)
        if denied is not None:
            return denied
        return web.json_response({"private": state.private, "default_branch": "main"})

    async def commit(request: web.Request) -> web.Response:
        denied = state.authorized(request)
        if denied is not None:
            return denied
        ref = request.match_info["ref"]
        if state.release and ref in (state.release["tag_name"], state.release_sha):
            return web.json_response(
                {"sha": state.release_sha, "commit": {"message": "Tagged commit"}}
            )
        if ref != state.branch and ref != state.sha:
            return web.Response(status=404)
        return web.json_response({"sha": state.sha, "commit": {"message": state.message}})

    async def latest_release(request: web.Request) -> web.Response:
        denied = state.authorized(request)
        if denied is not None:
            return denied
        if state.release is None:
            return web.Response(status=404)
        return web.json_response(state.release)

    async def contents(request: web.Request) -> web.Response:
        denied = state.authorized(request)
        if denied is not None:
            return denied
        path = request.match_info["path"]
        state.contents_refs.append(request.query.get("ref", ""))
        if path not in state.manifest_paths:
            return web.Response(status=404)
        return web.json_response(state.manifest_body())

    async def zipball(request: web.Request) -> web.Response:
        state.api_authorization = request.headers.get("Authorization")
        denied = state.authorized(request)
        if denied is not None:
            return denied
        if state.redirect_to:
            raise web.HTTPFound(state.redirect_to)
        return web.Response(body=state.zip_bytes, content_type="application/zip")

    app = web.Application()
    app.router.add_get("/repos/{owner}/{repo}", repo)
    app.router.add_get("/repos/{owner}/{repo}/commits/{ref}", commit)
    app.router.add_get("/repos/{owner}/{repo}/releases/latest", latest_release)
    app.router.add_get("/repos/{owner}/{repo}/contents/{path:.*}", contents)
    app.router.add_get("/repos/{owner}/{repo}/zipball/{ref}", zipball)
    runner, base = await start_site(app)

    async def redirected(request: web.Request) -> web.Response:
        state.redirect_authorization = request.headers.get("Authorization")
        return web.Response(body=state.zip_bytes, content_type="application/zip")

    redirect_app = web.Application()
    redirect_app.router.add_get("/zip", redirected)
    redirect_runner, redirect_base = await start_site(redirect_app)
    state.redirect_base = redirect_base  # type: ignore[attr-defined]
    try:
        yield state, base
    finally:
        await runner.cleanup()
        await redirect_runner.cleanup()


@pytest.mark.asyncio
async def test_private_repo_requires_a_token(github) -> None:
    state, base = github
    async with open_session() as session:
        client = GitHubClient(session, "", api_base=base)
        with pytest.raises(RepoNotFound):
            await client.get_repo("owner", "sample")
        client = GitHubClient(session, "wrong-token", api_base=base)
        with pytest.raises(InvalidAuth) as caught:
            await client.get_repo("owner", "sample")
        assert TOKEN not in str(caught.value)
        assert "wrong-token" not in str(caught.value)


@pytest.mark.asyncio
async def test_missing_branch_is_reported(github) -> None:
    _state, base = github
    async with open_session() as session:
        client = GitHubClient(session, TOKEN, api_base=base)
        with pytest.raises(BranchNotFound):
            await client.get_commit("owner", "sample", "missing")


@pytest.mark.asyncio
async def test_validate_repository_against_the_fake_api(github, monkeypatch) -> None:
    state, base = github
    monkeypatch.setattr(
        "custom_components.github_custom_component.validate.GitHubClient",
        lambda session, token: GitHubClient(session, token, api_base=base),
    )
    async with open_session() as session:
        slug, branch = await validate_repository(
            session, TOKEN, "owner/sample", "main", "sample"
        )
        assert (slug, branch) == ("owner/sample", "main")
        state.domain = "other"
        with pytest.raises(ManifestMismatch):
            await validate_repository(session, TOKEN, "owner/sample", "main", "sample")
        state.domain = "sample"
        state.rate_limit = True
        with pytest.raises(RateLimited):
            await validate_repository(session, TOKEN, "owner/sample", "main", "sample")


@pytest.mark.asyncio
async def test_download_does_not_send_the_token_to_the_redirect_host(github, tmp_path: Path) -> None:
    state, base = github
    state.redirect_to = f"{state.redirect_base}/zip"
    state.zip_bytes = b"PK\x05\x06" + b"\x00" * 18
    async with open_session() as session:
        client = GitHubClient(session, TOKEN, api_base=base)
        dest = tmp_path / "repo.zip"
        await client.download_archive("owner", "sample", state.sha, dest, max_bytes=100)
    assert state.api_authorization == f"Bearer {TOKEN}"
    assert state.redirect_authorization is None
    assert dest.is_file()


@pytest.mark.asyncio
async def test_download_rejects_oversized_archives(github, tmp_path: Path) -> None:
    state, base = github
    state.zip_bytes = b"0123456789abcdef"
    async with open_session() as session:
        client = GitHubClient(session, TOKEN, api_base=base)
        with pytest.raises(ArchiveError) as caught:
            await client.download_archive(
                "owner", "sample", "a" * 40, tmp_path / "big.zip", max_bytes=8
            )
    assert "size" in str(caught.value).lower()


@pytest.mark.asyncio
async def test_private_repo_check_then_install(github, tmp_path: Path) -> None:
    """Walk the user-facing sequence: detect an update, then install that commit."""

    state, base = github
    state.sha = "b" * 40
    state.version = "1.2.0"
    state.message = "Add private-repo fix"
    archive = tmp_path / "built.zip"
    prefix = "owner-sample-bbbbbbb/"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr(
            prefix + "custom_components/sample/manifest.json",
            json.dumps({"domain": "sample", "name": "Demo", "version": "1.2.0"}),
        )
        zipped.writestr(prefix + "custom_components/sample/__init__.py", "LEVEL = 2\n")
    state.zip_bytes = archive.read_bytes()

    config = tmp_path / "config"
    local = config / "custom_components" / "sample"
    local.mkdir(parents=True)
    (local / "manifest.json").write_text(
        json.dumps({"domain": "sample", "name": "Demo", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (local / "stale.py").write_text("old = True\n", encoding="utf-8")

    async with open_session() as session:
        client = GitHubClient(session, TOKEN, api_base=base)
        first = await evaluate_update(
            client,
            owner="owner",
            repo="sample",
            branch="main",
            folder="sample",
            local_version="1.0.0",
            bootstrapped=False,
            installed_sha=None,
            update_mode=UPDATE_MODE_AUTOMATIC,
        )
        assert first.update_available is True
        assert first.decision.should_install is False
        assert first.latest_display == "1.2.0"
        assert "private-repo fix" in first.commit_message

        manual = await evaluate_update(
            client,
            owner="owner",
            repo="sample",
            branch="main",
            folder="sample",
            local_version="1.0.0",
            bootstrapped=True,
            installed_sha="a" * 40,
            update_mode=UPDATE_MODE_MANUAL,
        )
        assert manual.update_available is True
        assert manual.decision.should_install is False

        automatic = await evaluate_update(
            client,
            owner="owner",
            repo="sample",
            branch="main",
            folder="sample",
            local_version="1.0.0",
            bootstrapped=True,
            installed_sha="a" * 40,
            update_mode=UPDATE_MODE_AUTOMATIC,
        )
        assert automatic.decision.should_install is True

        downloaded = tmp_path / "download.zip"
        await client.download_archive("owner", "sample", automatic.remote_sha, downloaded)
        version = install_archive(downloaded, config, "sample")

    assert version == "1.2.0"
    assert (local / "__init__.py").read_text(encoding="utf-8") == "LEVEL = 2\n"
    assert not (local / "stale.py").exists()
    assert TOKEN not in (local / "__init__.py").read_text(encoding="utf-8")


RELEASE = {
    "tag_name": "v1.3.0",
    "name": "Version 1.3.0",
    "body": "Adds the thing.",
    "html_url": "https://github.com/owner/sample/releases/tag/v1.3.0",
}


@pytest.mark.asyncio
async def test_latest_release_is_reported(github) -> None:
    state, base = github
    async with open_session() as session:
        client = GitHubClient(session, TOKEN, api_base=base)
        with pytest.raises(NoRelease):
            await client.get_latest_release("owner", "sample")
        state.release = dict(RELEASE)
        release = await client.get_latest_release("owner", "sample")
    assert release.tag == "v1.3.0"
    assert release.notes == "Version 1.3.0\n\nAdds the thing."
    assert release.url.endswith("/v1.3.0")


@pytest.mark.asyncio
async def test_branch_tracking_ignores_releases(github) -> None:
    state, base = github
    state.release = dict(RELEASE)
    async with open_session() as session:
        client = GitHubClient(session, TOKEN, api_base=base)
        target = await resolve_target(
            client, owner="owner", repo="sample", branch="main", track=TRACK_BRANCH
        )
    assert target.ref == "main"
    assert target.release is None


@pytest.mark.asyncio
async def test_release_tracking_compares_against_the_release_commit(github) -> None:
    """The branch tip has moved on, but only the release is offered."""

    state, base = github
    state.sha = "b" * 40
    state.release = dict(RELEASE)
    state.version = "1.3.0"
    async with open_session() as session:
        client = GitHubClient(session, TOKEN, api_base=base)
        target = await resolve_target(
            client, owner="owner", repo="sample", branch="main", track=TRACK_RELEASES
        )
        assert target.ref == "v1.3.0"
        evaluation = await evaluate_update(
            client,
            owner="owner",
            repo="sample",
            branch=target.ref,
            folder="sample",
            local_version="1.2.0",
            bootstrapped=True,
            installed_sha="a" * 40,
            update_mode=UPDATE_MODE_MANUAL,
            release=target.release,
        )
        assert evaluation.remote_sha == state.release_sha
        assert evaluation.update_available is True
        assert evaluation.commit_message.startswith("Version 1.3.0")
        assert evaluation.release_url == RELEASE["html_url"]
        # The manifest is read at the release commit, not the branch tip.
        assert state.contents_refs[-1] == state.release_sha

        current = await evaluate_update(
            client,
            owner="owner",
            repo="sample",
            branch=target.ref,
            folder="sample",
            local_version="1.3.0",
            bootstrapped=True,
            installed_sha=state.release_sha,
            update_mode=UPDATE_MODE_AUTOMATIC,
            release=target.release,
        )
        assert current.update_available is False
        assert current.decision.should_install is False


@pytest.mark.asyncio
async def test_validate_repository_following_releases(github, monkeypatch) -> None:
    state, base = github
    monkeypatch.setattr(
        "custom_components.github_custom_component.validate.GitHubClient",
        lambda session, token: GitHubClient(session, token, api_base=base),
    )
    async with open_session() as session:
        with pytest.raises(NoRelease):
            await validate_repository(
                session, TOKEN, "owner/sample", "main", "sample", TRACK_RELEASES
            )
        state.release = dict(RELEASE)
        slug, branch = await validate_repository(
            session, TOKEN, "owner/sample", "main", "sample", TRACK_RELEASES
        )
    assert (slug, branch) == ("owner/sample", "main")
    assert state.contents_refs[-1] == "v1.3.0"


@pytest.mark.asyncio
async def test_download_writes_the_file_off_the_event_loop(
    github, tmp_path: Path, monkeypatch
) -> None:
    """Home Assistant flags file I/O on the event loop thread as a blocking call."""

    import threading

    state, base = github
    # Larger than the write buffer, so it is written in several parts.
    state.zip_bytes = bytes(range(256)) * 12_000
    loop_thread = threading.get_ident()
    open_threads: list[int] = []
    real_open = Path.open

    def tracking_open(self, *args, **kwargs):
        open_threads.append(threading.get_ident())
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracking_open)
    dest = tmp_path / "repo.zip"
    async with open_session() as session:
        client = GitHubClient(session, TOKEN, api_base=base)
        await client.download_archive("owner", "sample", state.sha, dest)
    assert open_threads
    assert loop_thread not in open_threads
    assert dest.read_bytes() == state.zip_bytes


@pytest.mark.asyncio
async def test_oversized_download_leaves_no_partial_file(github, tmp_path: Path) -> None:
    state, base = github
    state.zip_bytes = b"x" * 4096
    dest = tmp_path / "repo.zip"
    async with open_session() as session:
        client = GitHubClient(session, TOKEN, api_base=base)
        with pytest.raises(ArchiveError):
            await client.download_archive("owner", "sample", state.sha, dest, max_bytes=100)
    assert not dest.exists()
