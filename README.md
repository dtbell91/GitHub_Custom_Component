# GitHub - Custom_Component

GitHub - Custom_Component keeps a custom integration that is already installed under `custom_components` in step with a GitHub repository.

This is a fork of [HammondAutomationHub/GitHub_Custom_Component](https://github.com/HammondAutomationHub/GitHub_Custom_Component). It differs from upstream in three ways:

- It can follow GitHub Releases instead of the branch tip.
- It never writes a folder named after a built-in Home Assistant integration, because a custom component with that name would replace it.
- It has no dashboard card, so it adds no JavaScript to the Home Assistant frontend.

You choose the folder, the repository and branch, whether to follow the branch or its releases, and whether updates are manual or automatic. Private repositories use a read-only token. Rolling back to an older tag or commit pauses updates on that revision until you resume them.

GitHub - Custom_Component and the integrations it updates can each be installed from HACS or copied in manually. Both end up in `custom_components`. GitHub - Custom_Component then manages only the folders you add.

## What you configure

Each folder gets its own entry:

- The integration folder, chosen from directories already on disk that contain a `manifest.json`
- A GitHub repository (`https://github.com/owner/repo` or `owner/repo`)
- The branch to follow
- Whether to follow every commit on that branch, or only published GitHub Releases
- A GitHub token, required for private repositories and recommended for public ones
- Manual or automatic install
- How often to check: only when you ask, hourly, every 6 hours, every 12 hours, daily, or weekly

## Install with HACS

1. In HACS, open **Integrations**.
2. Open the top-right menu and choose **Custom repositories**.
3. Add this repository as an **Integration**:

   `https://github.com/dtbell91/GitHub_Custom_Component`
4. In the HACS integrations list, find **GitHub - Custom_Component** and download it.
5. Restart Home Assistant.
6. Go to **Settings → Devices & services → Add integration** and choose **GitHub - Custom_Component**.

HACS reads `custom_components/github_custom_component` from the default branch. This repository is laid out that way.

## Install manually

Copy `custom_components/github_custom_component` into your Home Assistant config directory:

```text
<config>/custom_components/github_custom_component
```

Restart Home Assistant, then add **GitHub - Custom_Component** from **Settings → Devices & services**.

## Create a GitHub token

Private repositories need a token. Add one for public repositories too. GitHub allows very few unauthenticated API calls per hour.

Use a fine-grained personal access token:

1. On GitHub, open **Settings → Developer settings → Personal access tokens → Fine-grained tokens**.
2. Give it access only to the repositories GitHub - Custom_Component should read.
3. Under **Repository permissions**, set **Contents** to **Read-only**.
4. Generate the token and paste it into the token field.

Leave the token out of the repository URL. GitHub - Custom_Component rejects URLs that contain credentials.

Home Assistant stores the token in `.storage/core.config_entries`, the same place it stores other integration secrets. Use a read-only token and protect backups of the config directory.

## Add a folder

The setup dialog has three steps.

1. **Folder.** Choose an integration that is already installed, or **Deploy new**. The installed list is every `custom_components` directory that has a `manifest.json`, except GitHub - Custom_Component itself.
2. **Repository.** Enter the GitHub URL or `owner/repo`, the branch (default `main`), what to follow, and the token when the repository is private. GitHub - Custom_Component checks that the branch exists and that the repository contains this integration. Either layout works:
   - `custom_components/<folder>/manifest.json`, the usual HACS layout
   - `manifest.json` at the repository root, with `domain` equal to the folder name
   Under **Follow**:
   - **Branch** offers every new commit on the branch as an update.
   - **Releases** offers only the newest published GitHub Release. Drafts and pre-releases are skipped. The release title and body become the release notes, and the release page is the release URL. The repository needs at least one published release. The branch is still checked, because the rollback list shows its recent commits.
3. **Schedule.**
   - **Manual** reports an update and waits for you to install it.
   - **Automatic** downloads the update when a later check finds a new commit.
   - Automatic mode needs an interval. "Only when I check" cannot be combined with automatic installs.

The first check of an existing folder never installs. When the local `manifest.json` version already matches the remote manifest, that commit is recorded as installed. When the versions differ, the Update entity shows an update and waits, including in automatic mode. A later scheduled check can install it.

**Deploy new** installs an integration that is not already in `custom_components`. Enter the repository, branch, what to follow, and the token. With **Releases**, the newest published release is installed rather than the branch tip. The folder name is the manifest `domain`. If the repository contains more than one integration, choose one. The confirm step shows the name, version, and commit, then downloads that commit. Home Assistant must be restarted. If the manifest has `config_flow`, add the integration from Settings after the restart. Otherwise configure it in YAML. A folder that already exists is left alone; choose that folder from the list to update it. A failed deploy removes the partial folder.

Change the branch, what to follow, the token, or the schedule later from the integration's **Configure** button. Leave the token blank there to keep the saved token. When GitHub rejects the token, Home Assistant opens a reauthentication prompt.

Each folder can be configured once.

## Devices

GitHub - Custom_Component adds one device per folder.

| Entity | What it does |
| --- | --- |
| Update | Shows the installed and remote versions, including a new commit that did not change the manifest version. After a rollback, the title says updates are paused. **Install** downloads the latest commit on the branch, or the latest release, and turns **Updates paused** off. |
| Status | States the last check: up to date, an update is available, updates are paused, or the check failed. |
| Installed version | The version in the folder now. |
| Version to deploy | The version the last check found on the branch or in the latest release. **Install** deploys that version. |
| Check for updates | Checks GitHub now. A failed check shows the error. The result is on **Status** and on the update card. |
| Rollback version | Lists tags, then recent commits. It starts at "Choose a version to roll back". Choosing one does not install it. |
| Install version and pause | Installs the chosen tag or commit and turns **Updates paused** on. |
| Reinstall | While updates are paused, downloads that same revision again. Otherwise downloads the latest commit, even when the versions already match. |
| Updates paused | Turns on after a rollback. While it is on, automatic mode leaves the folder on the installed revision. Turn it off to follow the branch again. |

When following the branch, the Update entity's release notes are the commit message and the release URL opens that commit on GitHub. When following releases, they are the release title and body and the release page. While updates are paused, the notes also say that automatic checks will leave the folder where it is.

Open either **Rollback version** or **Install version and pause** to read that installing the selected version pauses updates.

## Roll back

On the device, open **Rollback version**, choose a tag or a recent commit, then press **Install version and pause**. GitHub - Custom_Component replaces `custom_components/<folder>` with that revision and turns **Updates paused** on. The update card, the **Updates paused** switch, and a repair item all say the folder is held on that revision.

Turn **Updates paused** off when the next check should follow updates again. **Install** on the Update entity moves to the latest commit or release and clears the pause. You can also turn **Updates paused** on without rolling back, which holds whatever is installed now.

Restart Home Assistant after a rollback, the same as after any other install. Custom component code loads on startup.

The version list shows up to 15 tags, then recent commits on the configured branch that are not already represented by a tag. The dropdown choice is remembered until restart. The pause itself is saved.

## Services

- `github_custom_component.check_updates` — optional `folder`. Omit it to check every entry.
- `github_custom_component.install_update` — `folder` is required. Installs the latest commit or release and clears a pause.
- `github_custom_component.rollback` — `folder` and `version` are required. `version` is a tag name, such as `v1.2.0`, or a commit SHA. The install pauses updates.

Manual mode checks once when Home Assistant starts, so the Update entity has a version to show, and again when you press **Check for updates** or call the service. Automatic mode checks on the interval you chose, including once at startup after the first check. A download raises the repair **Restart required to finish the update**.

## Using this with HACS

Deploy new can place a GitHub repository into `custom_components` without HACS. HACS can also install it first. After either path, GitHub - Custom_Component keeps that folder in step with the branch you named.

When HACS is also set to update that same integration, the two overwrite each other. After GitHub - Custom_Component owns the folder, ignore that repository in HACS or remove it from HACS. Leave the files in `custom_components`.

With **Branch**, GitHub - Custom_Component follows the branch tip, and a GitHub Release is installed when that branch contains the release commit. With **Releases**, it follows the newest published release, as HACS does for repositories that publish releases.

## FAQ

### I started with a public GitHub repository and want to make it private

Leave the folder in `custom_components/<folder>`. GitHub - Custom_Component takes over updates after the GitHub repository is private.

1. Leave the installed folder where it is.
2. On GitHub, change that repository from public to private.
3. Create a fine-grained token that can read the private repository. Set **Contents** to **Read-only**.
4. Add GitHub - Custom_Component, choose that folder, enter the repository and branch, and paste the token.
5. If HACS was updating the public repository, ignore or remove it in HACS. HACS can no longer read a private repository it is not allowed to see, and both updaters would write the same folder.

You change the repository's visibility on GitHub. The first check does not reinstall when the local version already matches. Later commits on the private repository are what GitHub - Custom_Component offers to install.

## Troubleshooting

| Message | What to do |
| --- | --- |
| That integration is already in custom_components | Choose its folder from the list to update it. Deploy new does not overwrite an existing folder. |
| The repository needs a manifest.json | Deploy new needs `domain`, `name`, `version`, and `__init__.py`, either at the repository root or under `custom_components/<domain>`. |
| Repository not found | Confirm `owner/repo`. For a private repository, the token must be allowed to read it. GitHub answers as if the repository does not exist when the token cannot see it. |
| GitHub rejected the token | Create a new fine-grained token with Contents: Read-only, then reauthenticate. |
| Branch was not found | Check the branch name. The default is `main`. |
| The repository has no published release | Publish a GitHub Release, or follow the branch instead. Drafts and pre-releases do not count. |
| The repository needs a manifest.json with domain, name, and version | Also shown when the manifest `domain` is the name of a built-in Home Assistant integration. GitHub - Custom_Component will not write that folder. |
| Could not find manifest.json | The repository needs `custom_components/<folder>/manifest.json`, or a root `manifest.json` whose `domain` is the folder name. |
| Manifest domain does not match | The folder name and the manifest `domain` must be the same. |
| Rate limit reached | Add a token, or check less often than hourly. |
| Restart required | Restart Home Assistant after GitHub - Custom_Component writes new component files. |

Debug logs:

```yaml
logger:
  logs:
    custom_components.github_custom_component: debug
```

The token is never written to the log.

## Development

Requires Python 3.14, the version the pinned Home Assistant release needs. The minimum supported Home Assistant version in `hacs.json` tracks the release the tests are pinned to.

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements_test.txt
.venv/bin/python -m pytest
```

On Windows, use `.venv\Scripts\python` instead of `.venv/bin/python`.

CI runs the tests, hassfest, and HACS validation on every push and pull request. Dependabot proposes upgrades to the pinned test dependencies (including each new Home Assistant release) and to the GitHub Actions, which are pinned to commit SHAs.

To publish a release, set `version` in `manifest.json`, commit, then push a matching tag such as `v1.2.0`. The release workflow checks that the tag and manifest agree, runs the tests, and creates the GitHub Release.

The tests cover repository parsing, the manual and automatic decision, archive installation (including rejection of path traversal and symlinks), token handling, and a private-repository check followed by an install. They do not boot the Home Assistant UI.

## Limits

- GitHub.com only. GitHub Enterprise Server is not supported.
- GitHub - Custom_Component will not update its own folder.
- It will not write a folder named after a built-in Home Assistant integration. Such folders are also left out of the folder list.
- An update copies the integration files into place. The integration's own migrations run when Home Assistant starts.
- A bad commit on the tracked branch can break the next restart. Use manual mode for integrations you depend on, and keep Home Assistant backups.
- An automatic install still needs a restart before the new code runs.
- The download is limited to 100 MB.
- Updates are downloaded with the GitHub API, so a git binary is not required.
