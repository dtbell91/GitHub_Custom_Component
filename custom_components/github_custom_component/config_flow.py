"""UI configuration for GitHub - Custom_Component."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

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
    DEFAULT_BRANCH,
    DEPLOY_NEW,
    DOMAIN,
    INTERVAL_DAILY,
    TRACK_BRANCH,
    TRACK_MODES,
    UPDATE_MODE_MANUAL,
    UPDATE_MODES,
)
from .deploy import DeployComponent, deploy_archive, find_deploy_targets
from .errors import AlreadyInstalled, GitHubCustomComponentError, InvalidSchedule
from .installer import integration_dir, list_integrations
from .repo import schedule_error
from .validate import validate_repository


def _track_selector() -> SelectSelector:
    """Choose between following the branch tip and following releases."""

    return SelectSelector(
        SelectSelectorConfig(
            options=TRACK_MODES,
            translation_key="track",
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


class GitHubCustomComponentConfigFlow(ConfigFlow, domain=DOMAIN):
    """Configure one custom integration folder and the GitHub repo that updates it."""

    VERSION = 1

    def __init__(self) -> None:
        self._folder: str | None = None
        self._repo: str | None = None
        self._branch: str | None = None
        self._track: str = TRACK_BRANCH
        self._release_tag: str | None = None
        self._token: str = ""
        self._sha: str = ""
        self._candidates: tuple[DeployComponent, ...] = ()
        self._selected: DeployComponent | None = None
        self._reauth_entry: ConfigEntry | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose an installed integration, or deploy a new one from GitHub."""

        if user_input is not None:
            if user_input[CONF_FOLDER] == DEPLOY_NEW:
                return await self.async_step_deploy_repo()
            self._folder = user_input[CONF_FOLDER]
            await self.async_set_unique_id(self._folder)
            self._abort_if_unique_id_configured()
            return await self.async_step_repo()

        folders = await self.hass.async_add_executor_job(
            list_integrations, Path(self.hass.config.config_dir)
        )
        options = [SelectOptionDict(value=DEPLOY_NEW, label="Deploy new")]
        options.extend(
            SelectOptionDict(value=folder, label=label) for folder, label in folders
        )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FOLDER): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def async_step_deploy_repo(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect a repository and find the integration it can deploy."""

        errors: dict[str, str] = {}
        defaults = user_input or {}
        if user_input is not None:
            try:
                scan = await find_deploy_targets(
                    async_get_clientsession(self.hass),
                    user_input.get(CONF_TOKEN, ""),
                    user_input[CONF_REPO],
                    user_input.get(CONF_BRANCH) or DEFAULT_BRANCH,
                    user_input.get(CONF_TRACK) or TRACK_BRANCH,
                )
            except GitHubCustomComponentError as err:
                errors["base"] = err.code
            else:
                self._repo = scan.slug
                self._branch = scan.branch
                self._track = user_input.get(CONF_TRACK) or TRACK_BRANCH
                self._release_tag = scan.release_tag
                self._sha = scan.sha
                self._token = user_input.get(CONF_TOKEN, "") or ""
                self._candidates = scan.components
                if len(scan.components) == 1:
                    try:
                        return await self._select_deploy_target(scan.components[0])
                    except AlreadyInstalled:
                        errors["base"] = "already_installed"
                else:
                    return await self.async_step_deploy_choose()

        return self.async_show_form(
            step_id="deploy_repo",
            data_schema=self._repo_schema(defaults),
            errors=errors,
            description_placeholders={"folder": "a new integration"},
        )

    async def async_step_deploy_choose(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask which integration to deploy when a repository contains several."""

        errors: dict[str, str] = {}
        if user_input is not None:
            selected = next(
                (
                    item
                    for item in self._candidates
                    if item.domain == user_input[CONF_FOLDER]
                ),
                None,
            )
            if selected is None:
                errors["base"] = "component_invalid"
            else:
                try:
                    return await self._select_deploy_target(selected)
                except AlreadyInstalled:
                    errors["base"] = "already_installed"

        return self.async_show_form(
            step_id="deploy_choose",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FOLDER): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=item.domain,
                                    label=f"{item.name} ({item.domain} {item.version})",
                                )
                                for item in self._candidates
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={"repo": self._repo or ""},
        )

    async def async_step_deploy_schedule(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the update schedule, then install the confirmed commit."""

        errors: dict[str, str] = {}
        if user_input is not None and self._selected is not None and self._folder and self._sha:
            try:
                schedule_error(user_input[CONF_UPDATE_MODE], user_input[CONF_CHECK_INTERVAL])
                if integration_dir(
                    Path(self.hass.config.config_dir), self._folder
                ).exists():
                    raise AlreadyInstalled(
                        f"{self._folder} is already installed. Choose that folder to update it."
                    )
                await deploy_archive(
                    self.hass,
                    async_get_clientsession(self.hass),
                    self._token,
                    self._repo or "",
                    self._sha,
                    self._folder,
                )
            except InvalidSchedule:
                errors["base"] = "automatic_needs_interval"
            except GitHubCustomComponentError as err:
                errors["base"] = err.code
            else:
                pending = "config_flow" if self._selected.config_flow else "yaml"
                return self.async_create_entry(
                    title=self._selected.name,
                    data={
                        CONF_FOLDER: self._folder,
                        CONF_REPO: self._repo,
                        CONF_BRANCH: self._branch,
                        CONF_TRACK: self._track,
                        CONF_TOKEN: self._token,
                        CONF_UPDATE_MODE: user_input[CONF_UPDATE_MODE],
                        CONF_CHECK_INTERVAL: user_input[CONF_CHECK_INTERVAL],
                        CONF_INSTALLED_SHA: self._sha,
                        CONF_PENDING_RESTART: pending,
                    },
                )

        return self.async_show_form(
            step_id="deploy_schedule",
            data_schema=self._schedule_schema(user_input),
            errors=errors,
            description_placeholders=self._deploy_placeholders(),
        )

    async def _select_deploy_target(self, component: DeployComponent) -> ConfigFlowResult:
        """Remember one discovered integration and continue when its folder is free."""

        self._selected = component
        self._folder = component.domain
        await self.async_set_unique_id(component.domain)
        self._abort_if_unique_id_configured()
        if integration_dir(Path(self.hass.config.config_dir), component.domain).exists():
            raise AlreadyInstalled(
                f"{component.domain} is already installed. Choose that folder to update it."
            )
        return await self.async_step_deploy_schedule()

    def _deploy_placeholders(self) -> dict[str, str]:
        """Text for the deploy confirmation."""

        selected = self._selected
        if selected is None:
            return {
                "name": "",
                "domain": self._folder or "",
                "version": "",
                "repo": self._repo or "",
                "sha": "",
                "next_step": "",
                "dependencies": "",
            }
        if selected.config_flow:
            next_step = (
                "After the restart, add it from Settings, Devices and services."
            )
        else:
            next_step = "After the restart, configure it in YAML."
        dependencies = ""
        if selected.dependencies:
            dependencies = (
                " It depends on "
                + ", ".join(selected.dependencies)
                + ", which must already be installed."
            )
        return {
            "name": selected.name,
            "domain": selected.domain,
            "version": selected.version,
            "repo": self._repo or "",
            "sha": (
                f"{self._sha[:7]} (release {self._release_tag})"
                if self._release_tag
                else self._sha[:7]
            ),
            "next_step": next_step,
            "dependencies": dependencies,
        }

    async def async_step_repo(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the GitHub repository, branch, and token."""

        errors: dict[str, str] = {}
        defaults = user_input or {}
        if user_input is not None:
            try:
                slug, branch = await validate_repository(
                    async_get_clientsession(self.hass),
                    user_input.get(CONF_TOKEN, ""),
                    user_input[CONF_REPO],
                    user_input.get(CONF_BRANCH) or DEFAULT_BRANCH,
                    self._folder or "",
                    user_input.get(CONF_TRACK) or TRACK_BRANCH,
                )
            except GitHubCustomComponentError as err:
                errors["base"] = err.code
            else:
                self._repo = slug
                self._branch = branch
                self._track = user_input.get(CONF_TRACK) or TRACK_BRANCH
                self._token = user_input.get(CONF_TOKEN, "") or ""
                return await self.async_step_schedule()

        return self.async_show_form(
            step_id="repo",
            data_schema=self._repo_schema(defaults),
            errors=errors,
            description_placeholders={"folder": self._folder or ""},
        )

    async def async_step_schedule(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose manual or automatic updates and how often to check."""

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                schedule_error(user_input[CONF_UPDATE_MODE], user_input[CONF_CHECK_INTERVAL])
            except InvalidSchedule:
                errors["base"] = "automatic_needs_interval"
            else:
                return self.async_create_entry(
                    title=self._folder or self._repo or DOMAIN,
                    data={
                        CONF_FOLDER: self._folder,
                        CONF_REPO: self._repo,
                        CONF_BRANCH: self._branch,
                        CONF_TRACK: self._track,
                        CONF_TOKEN: self._token,
                        CONF_UPDATE_MODE: user_input[CONF_UPDATE_MODE],
                        CONF_CHECK_INTERVAL: user_input[CONF_CHECK_INTERVAL],
                    },
                )

        return self.async_show_form(
            step_id="schedule",
            data_schema=self._schedule_schema(user_input),
            errors=errors,
            description_placeholders={"repo": self._repo or ""},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start a token refresh when GitHub rejects the saved token."""

        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new token and verify it against the saved repository."""

        errors: dict[str, str] = {}
        entry = self._reauth_entry
        if entry is None:
            return self.async_abort(reason="unknown")
        if user_input is not None:
            try:
                await validate_repository(
                    async_get_clientsession(self.hass),
                    user_input[CONF_TOKEN],
                    entry.data[CONF_REPO],
                    entry.data.get(CONF_BRANCH),
                    entry.data[CONF_FOLDER],
                    entry.data.get(CONF_TRACK) or TRACK_BRANCH,
                )
            except GitHubCustomComponentError as err:
                errors["base"] = err.code
            else:
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={**entry.data, CONF_TOKEN: user_input[CONF_TOKEN]},
                )
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_TOKEN): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "repo": entry.data[CONF_REPO],
                "folder": entry.data[CONF_FOLDER],
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> GitHubCustomComponentOptionsFlow:
        """Return the options flow."""

        return GitHubCustomComponentOptionsFlow()

    @staticmethod
    def _repo_schema(defaults: dict[str, Any]) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(CONF_REPO, default=defaults.get(CONF_REPO, "")): TextSelector(),
                vol.Required(
                    CONF_BRANCH, default=defaults.get(CONF_BRANCH, DEFAULT_BRANCH)
                ): TextSelector(),
                vol.Required(
                    CONF_TRACK, default=defaults.get(CONF_TRACK, TRACK_BRANCH)
                ): _track_selector(),
                vol.Optional(CONF_TOKEN, default=defaults.get(CONF_TOKEN, "")): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )

    @staticmethod
    def _schedule_schema(defaults: dict[str, Any] | None) -> vol.Schema:
        current = defaults or {}
        return vol.Schema(
            {
                vol.Required(
                    CONF_UPDATE_MODE,
                    default=current.get(CONF_UPDATE_MODE, UPDATE_MODE_MANUAL),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=UPDATE_MODES,
                        translation_key="update_mode",
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    CONF_CHECK_INTERVAL,
                    default=current.get(CONF_CHECK_INTERVAL, INTERVAL_DAILY),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=list(CHECK_INTERVALS),
                        translation_key="check_interval",
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )


class GitHubCustomComponentOptionsFlow(OptionsFlow):
    """Change branch, token, and schedule for an existing entry."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and store updated options."""

        errors: dict[str, str] = {}
        entry = self.config_entry
        if user_input is not None:
            token = user_input.get(CONF_TOKEN) or entry.data.get(CONF_TOKEN, "")
            try:
                schedule_error(user_input[CONF_UPDATE_MODE], user_input[CONF_CHECK_INTERVAL])
                slug, branch = await validate_repository(
                    async_get_clientsession(self.hass),
                    token,
                    entry.data[CONF_REPO],
                    user_input[CONF_BRANCH],
                    entry.data[CONF_FOLDER],
                    user_input[CONF_TRACK],
                )
            except InvalidSchedule:
                errors["base"] = "automatic_needs_interval"
            except GitHubCustomComponentError as err:
                errors["base"] = err.code
            else:
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={
                        **entry.data,
                        CONF_REPO: slug,
                        CONF_BRANCH: branch,
                        CONF_TRACK: user_input[CONF_TRACK],
                        CONF_TOKEN: token,
                        CONF_UPDATE_MODE: user_input[CONF_UPDATE_MODE],
                        CONF_CHECK_INTERVAL: user_input[CONF_CHECK_INTERVAL],
                    },
                )
                return self.async_create_entry(
                    data={
                        CONF_UPDATE_MODE: user_input[CONF_UPDATE_MODE],
                        CONF_CHECK_INTERVAL: user_input[CONF_CHECK_INTERVAL],
                    }
                )

        mode = entry.options.get(CONF_UPDATE_MODE, entry.data.get(CONF_UPDATE_MODE))
        interval = entry.options.get(
            CONF_CHECK_INTERVAL, entry.data.get(CONF_CHECK_INTERVAL)
        )
        defaults = {
            CONF_BRANCH: entry.data.get(CONF_BRANCH, DEFAULT_BRANCH),
            CONF_TRACK: entry.data.get(CONF_TRACK) or TRACK_BRANCH,
            CONF_UPDATE_MODE: mode,
            CONF_CHECK_INTERVAL: interval,
        }
        if user_input:
            defaults.update(user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_BRANCH, default=defaults[CONF_BRANCH]): TextSelector(),
                    vol.Required(CONF_TRACK, default=defaults[CONF_TRACK]): _track_selector(),
                    vol.Optional(CONF_TOKEN): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Required(
                        CONF_UPDATE_MODE, default=defaults[CONF_UPDATE_MODE]
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=UPDATE_MODES,
                            translation_key="update_mode",
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_CHECK_INTERVAL, default=defaults[CONF_CHECK_INTERVAL]
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=list(CHECK_INTERVALS),
                            translation_key="check_interval",
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "folder": entry.data[CONF_FOLDER],
                "repo": entry.data[CONF_REPO],
            },
        )
