"""Coordinator that checks GitHub and optionally installs updates."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import tempfile

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CHECK_INTERVALS,
    CONF_BRANCH,
    CONF_CHECK_INTERVAL,
    CONF_FOLDER,
    CONF_INSTALLED_SHA,
    CONF_PENDING_RESTART,
    CONF_REPO,
    CONF_TOKEN,
    CONF_TRACK,
    CONF_UPDATE_MODE,
    DOMAIN,
    ISSUE_RESTART,
    NOTIFICATION_RESTART,
    STORAGE_VERSION,
    TRACK_BRANCH,
    UPDATE_MODE_AUTOMATIC,
    VERSION_PROMPT,
)
from .errors import GitHubCustomComponentError, InvalidAuth
from .github_client import GitHubClient
from .history import HistoryRef
from .installer import install_archive, read_local_version
from .policy import persisted_state
from .repo import normalize_branch, split_slug
from .updater import (
    Evaluation,
    Target,
    check_status_text,
    evaluate_update,
    in_sync_displays,
    resolve_target,
    status_attributes,
    version_displays,
)

_LOGGER = logging.getLogger(__name__)


class GitHubCustomComponentStatus:
    """State exposed to entities."""

    def __init__(
        self,
        *,
        installed_sha: str | None,
        remote_sha: str,
        installed_display: str,
        latest_display: str,
        commit_message: str,
        update_available: bool,
        local_version: str,
        remote_version: str,
        release_url: str | None = None,
        release_tag: str | None = None,
    ) -> None:
        self.release_url = release_url
        self.release_tag = release_tag
        self.installed_sha = installed_sha
        self.remote_sha = remote_sha
        self.installed_display = installed_display
        self.latest_display = latest_display
        self.commit_message = commit_message
        self.update_available = update_available
        self.local_version = local_version
        self.remote_version = remote_version


class GitHubCustomComponentCoordinator(DataUpdateCoordinator[GitHubCustomComponentStatus]):
    """Check one custom component folder against one GitHub repository."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        interval = CHECK_INTERVALS[self._interval_key(entry)]
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {entry.data[CONF_FOLDER]}",
            update_interval=interval,
            config_entry=entry,
        )
        self.entry = entry
        self.folder: str = entry.data[CONF_FOLDER]
        owner, repo = split_slug(entry.data[CONF_REPO])
        self.owner = owner
        self.repo_name = repo
        self._store: Store[dict] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._persisted: dict = {}
        self._io = asyncio.Lock()
        self.installing = False
        self._history: list[HistoryRef] = []
        self._selected_label = VERSION_PROMPT
        self._selected_ref: str | None = None

    @property
    def repo(self) -> str:
        """Return the owner/repo slug."""

        return self.entry.data[CONF_REPO]

    @property
    def branch(self) -> str:
        """Return the configured branch."""

        return normalize_branch(self.entry.data.get(CONF_BRANCH))

    @property
    def track(self) -> str:
        """Return branch or releases: what counts as the latest version."""

        return self.entry.data.get(CONF_TRACK) or TRACK_BRANCH

    @property
    def update_mode(self) -> str:
        """Return manual or automatic."""

        return self._preferred(CONF_UPDATE_MODE)

    @property
    def check_interval(self) -> str:
        """Return the configured check interval key."""

        return self._interval_key(self.entry)

    @property
    def paused(self) -> bool:
        """Return whether updates are paused on the installed revision."""

        return bool(self._persisted.get("paused") or self._persisted.get("pinned"))

    @property
    def version_labels(self) -> list[str]:
        """Return the version dropdown, including the prompt."""

        return [VERSION_PROMPT, *[item.label for item in self._history]]

    @property
    def selected_version_label(self) -> str:
        """Return the label currently chosen in the version dropdown."""

        return self._selected_label

    @property
    def selected_ref(self) -> str | None:
        """Return the tag or commit chosen for install, if any."""

        return self._selected_ref

    async def async_set_paused(self, paused: bool) -> None:
        """Pause or resume updates without changing the installed files."""

        async with self._io:
            self._persisted = persisted_state(
                bootstrapped=bool(self._persisted.get("bootstrapped")),
                installed_sha=self._persisted.get("installed_sha"),
                paused=paused,
            )
            await self._store.async_save(self._persisted)
        self.async_update_listeners()

    def select_version(self, label: str) -> None:
        """Remember a version dropdown choice. Does not install it."""

        if label == VERSION_PROMPT:
            self._selected_ref = None
            self._selected_label = VERSION_PROMPT
            self.async_update_listeners()
            return
        match = next((item for item in self._history if item.label == label), None)
        if match is None:
            raise KeyError(label)
        self._selected_ref = match.ref
        self._selected_label = match.label
        self.async_update_listeners()

    async def async_load(self) -> None:
        """Load the last installed commit from disk."""

        self._persisted = await self._store.async_load() or {}
        seeded = self.entry.data.get(CONF_INSTALLED_SHA)
        if seeded and not self._persisted.get("bootstrapped"):
            self._persisted = persisted_state(
                bootstrapped=True,
                installed_sha=str(seeded),
                paused=False,
            )
            await self._store.async_save(self._persisted)

    def note_pending_restart(self) -> None:
        """Show the deploy restart prompt after setup has cleared the old one."""

        pending = self.entry.data.get(CONF_PENDING_RESTART)
        if pending not in {"config_flow", "yaml"}:
            return
        translation_key = "deploy_restart" if pending == "config_flow" else "deploy_restart_yaml"
        self._notify_restart(translation_key=translation_key)
        data = dict(self.entry.data)
        data.pop(CONF_PENDING_RESTART, None)
        self.hass.config_entries.async_update_entry(self.entry, data=data)

    async def async_install(self, *, force: bool = False) -> None:
        """Download the checked commit and replace the custom component folder."""

        async with self._io:
            await self._install_locked(force=force)

    async def _install_locked(self, *, force: bool) -> None:
        """Install while the coordinator I/O lock is held."""

        if self.installing:
            return
        self.installing = True
        self.async_update_listeners()
        try:
            status = self.data
            if status is None or force:
                status = await self._fetch_status(apply_policy=False)
            if (
                not force
                and status.installed_sha
                and status.installed_sha == status.remote_sha
            ):
                return
            version = await self._apply(status.remote_sha)
            installed, latest = in_sync_displays(version)
            self._persisted = persisted_state(
                bootstrapped=True, installed_sha=status.remote_sha, paused=False
            )
            await self._store.async_save(self._persisted)
            self._notify_restart()
            self.async_set_updated_data(
                GitHubCustomComponentStatus(
                    installed_sha=status.remote_sha,
                    remote_sha=status.remote_sha,
                    installed_display=installed,
                    latest_display=latest,
                    commit_message=status.commit_message,
                    update_available=False,
                    local_version=version,
                    remote_version=version,
                    release_url=status.release_url,
                    release_tag=status.release_tag,
                )
            )
            _LOGGER.info(
                "Installed %s %s from %s@%s",
                self.folder,
                version,
                self.repo,
                status.remote_sha[:7],
            )
        finally:
            self.installing = False
            self.async_update_listeners()

    def status_text(self) -> str:
        """Return the sentence shown after the last GitHub check."""

        status = self.data
        error = str(self.last_exception) if self.last_exception else None
        return check_status_text(
            success=self.last_update_success,
            error=error,
            installed=status.installed_display if status else None,
            latest=status.latest_display if status else None,
            update_available=bool(status and status.update_available),
            paused=self.paused,
        )

    def attributes(self) -> dict[str, str | None]:
        """Return token-free attributes for the update entity."""

        status = self.data
        return status_attributes(
            folder=self.folder,
            repo=self.repo,
            branch=self.branch,
            installed_sha=status.installed_sha if status else None,
            remote_sha=status.remote_sha if status else None,
            paused=self.paused,
            track=self.track,
            release_tag=status.release_tag if status else None,
        )

    async def _async_update_data(self) -> GitHubCustomComponentStatus:
        async with self._io:
            try:
                return await self._fetch_status(apply_policy=True)
            except InvalidAuth as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except GitHubCustomComponentError as err:
                raise UpdateFailed(str(err)) from err

    async def _fetch_status(self, *, apply_policy: bool) -> GitHubCustomComponentStatus:
        local_version = await self.hass.async_add_executor_job(
            read_local_version, Path(self.hass.config.config_dir), self.folder
        )
        client = self._client()
        target = await self._target(client)
        evaluation = await evaluate_update(
            client,
            owner=self.owner,
            repo=self.repo_name,
            branch=target.ref,
            folder=self.folder,
            local_version=local_version,
            bootstrapped=bool(self._persisted.get("bootstrapped")),
            installed_sha=self._persisted.get("installed_sha"),
            update_mode=self.update_mode,
            paused=self.paused,
            release=target.release,
        )
        await self._refresh_history()
        if not apply_policy:
            return self._status_from(
                evaluation, target, installed_sha=evaluation.decision.installed_sha
            )

        self._persisted = persisted_state(
            bootstrapped=True,
            installed_sha=evaluation.decision.installed_sha,
            paused=self.paused,
        )
        await self._store.async_save(self._persisted)

        if evaluation.decision.should_install:
            _LOGGER.info(
                "Automatically installing %s from %s (%s)",
                self.folder,
                self.repo,
                evaluation.remote_sha[:7],
            )
            self.installing = True
            self.async_update_listeners()
            try:
                version = await self._apply(evaluation.remote_sha)
            finally:
                self.installing = False
                self.async_update_listeners()
            self._persisted = persisted_state(
                bootstrapped=True, installed_sha=evaluation.remote_sha, paused=False
            )
            await self._store.async_save(self._persisted)
            self._notify_restart()
            installed, latest = in_sync_displays(version)
            return GitHubCustomComponentStatus(
                installed_sha=evaluation.remote_sha,
                remote_sha=evaluation.remote_sha,
                installed_display=installed,
                latest_display=latest,
                commit_message=evaluation.commit_message,
                update_available=False,
                local_version=version,
                remote_version=version,
                release_url=evaluation.release_url,
                release_tag=target.release.tag if target.release else None,
            )

        if evaluation.update_available:
            _LOGGER.info(
                "Update available for %s: %s -> %s",
                self.folder,
                evaluation.installed_display,
                evaluation.latest_display,
            )
        return self._status_from(
            evaluation, target, installed_sha=evaluation.decision.installed_sha
        )

    async def async_install_ref(self, ref: str, *, paused: bool | None = None) -> None:
        """Install a tag or commit.

        Rolling back to something other than the branch tip pauses updates.
        Pass paused to keep the current pause when reinstalling that revision.
        """

        async with self._io:
            await self._install_ref_locked(ref, paused=paused)

    async def _install_ref_locked(self, ref: str, paused: bool | None = None) -> None:
        """Install a specific ref while the coordinator I/O lock is held."""

        if self.installing:
            return
        self.installing = True
        self.async_update_listeners()
        try:
            client = self._client()
            commit = await client.get_commit(self.owner, self.repo_name, ref)
            await client.get_manifest(self.owner, self.repo_name, commit.sha, self.folder)
            version = await self._apply(commit.sha)
            release_url: str | None = None
            release_tag: str | None = None
            if self.data and self.data.remote_sha:
                tip = self.data.remote_sha
                remote_version = self.data.remote_version
                forward_message = self.data.commit_message
                release_url = self.data.release_url
                release_tag = self.data.release_tag
            else:
                target = await self._target(client)
                tip_commit = await client.get_commit(self.owner, self.repo_name, target.ref)
                tip = tip_commit.sha
                forward_message = tip_commit.message
                if target.release:
                    forward_message = target.release.notes
                    release_url = target.release.url
                    release_tag = target.release.tag
                if tip == commit.sha:
                    remote_version = version
                else:
                    tip_manifest = await client.get_manifest(
                        self.owner, self.repo_name, tip, self.folder
                    )
                    remote_version = tip_manifest.version
            behind = commit.sha != tip
            if paused is None:
                paused = behind
            self._persisted = persisted_state(
                bootstrapped=True, installed_sha=commit.sha, paused=paused
            )
            await self._store.async_save(self._persisted)
            self._notify_restart(paused=paused)
            if behind:
                installed_display, latest_display = version_displays(
                    local_version=version,
                    local_sha=commit.sha,
                    remote_version=remote_version,
                    remote_sha=tip,
                )
            else:
                installed_display, latest_display = in_sync_displays(version)
            self.async_set_updated_data(
                GitHubCustomComponentStatus(
                    installed_sha=commit.sha,
                    remote_sha=tip,
                    installed_display=installed_display,
                    latest_display=latest_display,
                    commit_message=forward_message,
                    update_available=behind,
                    local_version=version,
                    remote_version=remote_version if behind else version,
                    release_url=release_url,
                    release_tag=release_tag,
                )
            )
            _LOGGER.info(
                "Installed %s %s at %s%s",
                self.folder,
                version,
                commit.sha[:7],
                " and paused updates" if paused else "",
            )
        finally:
            self.installing = False
            self.async_update_listeners()

    async def _refresh_history(self) -> None:
        """Load tags and recent commits for the version dropdown."""

        try:
            self._history = await self._client().list_history(
                self.owner, self.repo_name, self.branch
            )
        except GitHubCustomComponentError:
            _LOGGER.debug("Could not list versions for %s", self.folder, exc_info=True)
            self._history = []
        self._keep_selection()

    def _keep_selection(self) -> None:
        if self._selected_ref is None:
            self._selected_label = VERSION_PROMPT
            return
        match = next((item for item in self._history if item.ref == self._selected_ref), None)
        if match is None:
            self._selected_ref = None
            self._selected_label = VERSION_PROMPT
            return
        self._selected_label = match.label

    async def _target(self, client: GitHubClient) -> Target:
        """Resolve the branch, or the latest release's tag, that a check compares against."""

        return await resolve_target(
            client,
            owner=self.owner,
            repo=self.repo_name,
            branch=self.branch,
            track=self.track,
        )

    def _status_from(
        self, evaluation: Evaluation, target: Target, *, installed_sha: str | None
    ) -> GitHubCustomComponentStatus:
        return GitHubCustomComponentStatus(
            installed_sha=installed_sha,
            remote_sha=evaluation.remote_sha,
            installed_display=evaluation.installed_display,
            latest_display=evaluation.latest_display,
            commit_message=evaluation.commit_message,
            update_available=evaluation.update_available,
            local_version=evaluation.local_version,
            remote_version=evaluation.remote_version,
            release_url=evaluation.release_url,
            release_tag=target.release.tag if target.release else None,
        )

    async def _apply(self, sha: str) -> str:
        def _prepare() -> Path:
            return Path(tempfile.mkdtemp(prefix="github-custom-component-download-"))

        temp_dir = await self.hass.async_add_executor_job(_prepare)
        zip_path = temp_dir / "repo.zip"
        try:
            await self._client().download_archive(self.owner, self.repo_name, sha, zip_path)
            return await self.hass.async_add_executor_job(
                install_archive,
                zip_path,
                Path(self.hass.config.config_dir),
                self.folder,
            )
        finally:
            await self.hass.async_add_executor_job(_remove_tree, temp_dir)

    def _client(self) -> GitHubClient:
        return GitHubClient(
            async_get_clientsession(self.hass),
            self.entry.data.get(CONF_TOKEN) or "",
        )

    def _notify_restart(
        self, *, paused: bool = False, translation_key: str | None = None
    ) -> None:
        issue_id = ISSUE_RESTART.format(entry_id=self.entry.entry_id)
        key = translation_key or ("rollback_paused" if paused else "restart_required")
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
            translation_placeholders={"name": self.folder},
        )
        if key == "deploy_restart":
            title = "GitHub - Custom_Component installed a new integration"
            message = (
                f"GitHub - Custom_Component installed `{self.folder}`. "
                "Restart Home Assistant, then add it from Settings, Devices and services."
            )
        elif key == "deploy_restart_yaml":
            title = "GitHub - Custom_Component installed a new integration"
            message = (
                f"GitHub - Custom_Component installed `{self.folder}`. "
                "Restart Home Assistant, then configure it in YAML."
            )
        elif paused:
            title = "GitHub - Custom_Component rolled back and paused updates"
            message = (
                f"GitHub - Custom_Component installed the selected version of `{self.folder}` and paused updates. "
                "This folder stays on the installed version until you turn off "
                "Updates paused or install the latest version. "
                "Restart Home Assistant to load the new code."
            )
        else:
            title = "GitHub - Custom_Component restart required"
            message = (
                f"GitHub - Custom_Component wrote a new version of `{self.folder}`. Restart Home Assistant to load the new code."
            )
        if self.hass.services.has_service("persistent_notification", "create"):
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "persistent_notification",
                    "create",
                    {
                        "title": title,
                        "message": message,
                        "notification_id": NOTIFICATION_RESTART.format(
                            entry_id=self.entry.entry_id
                        ),
                    },
                )
            )

    def clear_restart_notice(self) -> None:
        """Drop the restart issue. Called on startup, after a restart has happened."""

        ir.async_delete_issue(
            self.hass, DOMAIN, ISSUE_RESTART.format(entry_id=self.entry.entry_id)
        )
        if self.hass.services.has_service("persistent_notification", "dismiss"):
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "persistent_notification",
                    "dismiss",
                    {
                        "notification_id": NOTIFICATION_RESTART.format(
                            entry_id=self.entry.entry_id
                        )
                    },
                )
            )

    def _preferred(self, key: str) -> str:
        if key in self.entry.options:
            return self.entry.options[key]
        return self.entry.data[key]

    @staticmethod
    def _interval_key(entry: ConfigEntry) -> str:
        if CONF_CHECK_INTERVAL in entry.options:
            return entry.options[CONF_CHECK_INTERVAL]
        return entry.data[CONF_CHECK_INTERVAL]


def _remove_tree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)
