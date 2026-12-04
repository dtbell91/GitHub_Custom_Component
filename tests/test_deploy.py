"""Discovery rules for deploying an integration that is not on disk yet."""

from __future__ import annotations

import json

import pytest

from custom_components.github_custom_component.deploy import (
    component_from_manifest,
    discover_components,
)
from custom_components.github_custom_component.errors import ComponentInvalid, ManifestNotFound


def _manifest(domain: str, **extra: object) -> str:
    payload = {"domain": domain, "name": domain.title(), "version": "1.0.0", "config_flow": True}
    payload.update(extra)
    return json.dumps(payload)


class _Client:
    def __init__(self) -> None:
        self.files: set[str] = set()
        self.texts: dict[str, str] = {}
        self.dirs: dict[str, list[dict]] = {}

    async def file_exists(self, owner: str, repo: str, path: str, ref: str) -> bool:
        return path in self.files

    async def get_text_file(self, owner: str, repo: str, path: str, ref: str) -> str:
        if path not in self.texts:
            raise ManifestNotFound(path)
        return self.texts[path]

    async def list_contents(self, owner: str, repo: str, path: str, ref: str) -> list:
        return self.dirs.get(path, [])


def test_manifest_requires_domain_name_version_and_a_safe_folder() -> None:
    component = component_from_manifest(
        {"domain": "sample", "name": "Demo", "version": "1.2.0", "dependencies": ["http"]},
        directory_name="sample",
    )
    assert component.domain == "sample"
    assert component.dependencies == ("http",)
    assert component.config_flow is False

    with pytest.raises(ComponentInvalid):
        component_from_manifest(
            {"domain": "sample", "name": "Demo"},
            directory_name="sample",
        )
    with pytest.raises(ComponentInvalid):
        component_from_manifest(
            {"domain": "sample", "name": "Demo", "version": "1.0.0"},
            directory_name="other",
        )
    with pytest.raises(ComponentInvalid):
        component_from_manifest(
            {"domain": "github_custom_component", "name": "Self", "version": "1.0.0"},
            directory_name=None,
        )


async def test_discover_returns_root_and_nested_components() -> None:
    client = _Client()
    client.files.update(
        {
            "manifest.json",
            "__init__.py",
            "custom_components/alpha/manifest.json",
            "custom_components/alpha/__init__.py",
            "custom_components/broken/manifest.json",
        }
    )
    client.texts["manifest.json"] = _manifest("root_demo", config_flow=False)
    client.texts["custom_components/alpha/manifest.json"] = _manifest("alpha")
    client.texts["custom_components/broken/manifest.json"] = _manifest("broken")
    client.dirs["custom_components"] = [
        {"type": "dir", "name": "alpha"},
        {"type": "dir", "name": "broken"},
    ]

    found = await discover_components(client, "owner", "repo", "abc")

    assert [item.domain for item in found] == ["alpha", "root_demo"]
    assert found[0].config_flow is True
    assert found[1].config_flow is False


async def test_discover_reports_a_manifest_that_cannot_be_loaded() -> None:
    client = _Client()
    client.files.update({"custom_components/sample/manifest.json"})
    client.texts["custom_components/sample/manifest.json"] = _manifest("sample")
    client.dirs["custom_components"] = [{"type": "dir", "name": "sample"}]

    with pytest.raises(ComponentInvalid):
        await discover_components(client, "owner", "repo", "abc")
