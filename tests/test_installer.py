"""Archive install tests, including the HACS folder layout."""

from __future__ import annotations

import json
from pathlib import Path
import stat
import zipfile

import pytest

from custom_components.github_custom_component.errors import (
    AlreadyInstalled,
    ArchiveError,
    ManifestMismatch,
    ManifestNotFound,
)
from custom_components.github_custom_component.installer import (
    install_archive,
    install_new_archive,
    list_integrations,
    locate_component,
    safe_extract,
)


def _manifest(domain: str, version: str) -> str:
    return json.dumps({"domain": domain, "name": domain, "version": version})


def _zip(path: Path, files: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)


def test_install_replaces_hacs_layout_and_removes_stale_files(tmp_path: Path) -> None:
    archive = tmp_path / "repo.zip"
    prefix = "owner-sample-abc/"
    _zip(
        archive,
        {
            prefix + "custom_components/sample/manifest.json": _manifest("sample", "1.2.0"),
            prefix + "custom_components/sample/__init__.py": "UPDATED = True\n",
            prefix + "custom_components/sample/new.py": "value = 1\n",
            prefix + "README.md": "not installed\n",
        },
    )
    config = tmp_path / "config"
    folder = config / "custom_components" / "sample"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(_manifest("sample", "1.0.0"), encoding="utf-8")
    (folder / "old.py").write_text("stale = True\n", encoding="utf-8")

    version = install_archive(archive, config, "sample")

    assert version == "1.2.0"
    assert (folder / "new.py").is_file()
    assert (folder / "__init__.py").read_text(encoding="utf-8") == "UPDATED = True\n"
    assert not (folder / "old.py").exists()
    assert not (folder.parent / "sample.github-custom-component-backup").exists()
    assert not (config / "custom_components" / "README.md").exists()


def test_root_manifest_layout_is_accepted(tmp_path: Path) -> None:
    archive = tmp_path / "repo.zip"
    _zip(
        archive,
        {
            "manifest.json": _manifest("sample", "2.0.0"),
            "__init__.py": "ROOT = True\n",
        },
    )
    config = tmp_path / "config"
    version = install_archive(archive, config, "sample")
    installed = config / "custom_components" / "sample"
    assert version == "2.0.0"
    assert (installed / "__init__.py").is_file()


def test_unsafe_archive_does_not_write_files(tmp_path: Path) -> None:
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("ok.txt", "should not land")
        zipped.writestr("../evil.txt", "nope")
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(ArchiveError):
        safe_extract(archive, dest)
    assert not (tmp_path / "evil.txt").exists()
    assert not (dest / "ok.txt").exists()


def test_symlink_entries_are_rejected(tmp_path: Path) -> None:
    archive = tmp_path / "link.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        info = zipfile.ZipInfo("link.py")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zipped.writestr(info, "../outside.py")
    dest = tmp_path / "out"
    dest.mkdir()
    with pytest.raises(ArchiveError):
        safe_extract(archive, dest)


def test_domain_mismatch_and_self_update_are_refused(tmp_path: Path) -> None:
    nested = tmp_path / "extract" / "custom_components" / "sample"
    nested.mkdir(parents=True)
    (nested / "manifest.json").write_text(_manifest("other", "1.0.0"), encoding="utf-8")
    with pytest.raises(ManifestMismatch):
        locate_component(tmp_path / "extract", "sample")

    config = tmp_path / "config"
    archive = tmp_path / "github-custom-component.zip"
    _zip(archive, {"manifest.json": _manifest("github_custom_component", "1.0.0")})
    with pytest.raises(ArchiveError):
        install_archive(archive, config, "github_custom_component")
    with pytest.raises(ArchiveError):
        install_archive(archive, config, "../sample")


def test_folder_list_skips_itself_and_folders_without_a_manifest(tmp_path: Path) -> None:
    base = tmp_path / "custom_components"
    (base / "sample").mkdir(parents=True)
    (base / "sample" / "manifest.json").write_text(_manifest("sample", "1.0.0"), encoding="utf-8")
    (base / "github_custom_component").mkdir()
    (base / "github_custom_component" / "manifest.json").write_text(_manifest("github_custom_component", "1.0.0"), encoding="utf-8")
    (base / "notes").mkdir()
    found = list_integrations(tmp_path)
    assert [item[0] for item in found] == ["sample"]
    assert "1.0.0" in found[0][1]


def test_install_new_creates_a_missing_folder(tmp_path: Path) -> None:
    archive = tmp_path / "repo.zip"
    _zip(
        archive,
        {
            "owner-sample-abc/custom_components/sample/manifest.json": _manifest("sample", "3.0.0"),
            "owner-sample-abc/custom_components/sample/__init__.py": "NEW = True\n",
        },
    )
    config = tmp_path / "config"
    version = install_new_archive(archive, config, "sample")
    installed = config / "custom_components" / "sample"
    assert version == "3.0.0"
    assert (installed / "__init__.py").read_text(encoding="utf-8") == "NEW = True\n"


def test_install_new_refuses_to_overwrite_an_existing_folder(tmp_path: Path) -> None:
    archive = tmp_path / "repo.zip"
    _zip(archive, {"manifest.json": _manifest("sample", "3.0.0"), "__init__.py": "NEW = True\n"})
    config = tmp_path / "config"
    existing = config / "custom_components" / "sample"
    existing.mkdir(parents=True)
    (existing / "manifest.json").write_text(_manifest("sample", "1.0.0"), encoding="utf-8")
    (existing / "keep.py").write_text("keep = True\n", encoding="utf-8")

    with pytest.raises(AlreadyInstalled):
        install_new_archive(archive, config, "sample")

    assert (existing / "keep.py").read_text(encoding="utf-8") == "keep = True\n"
    assert not (existing.parent / "sample.github-custom-component-new").exists()


def test_install_new_removes_a_partial_folder(tmp_path: Path) -> None:
    archive = tmp_path / "bad.zip"
    _zip(archive, {"README.md": "nothing here"})
    config = tmp_path / "config"
    with pytest.raises(ManifestNotFound):
        install_new_archive(archive, config, "sample")
    assert not (config / "custom_components" / "sample").exists()
    assert not (config / "custom_components" / "sample.github-custom-component-new").exists()


def test_missing_component_is_reported(tmp_path: Path) -> None:
    archive = tmp_path / "empty.zip"
    _zip(archive, {"README.md": "nothing here"})
    with pytest.raises(ManifestNotFound):
        install_archive(archive, tmp_path / "config", "sample")
