# UV Dependency Switcher

A Python package that switches UV dependency sources between dev (local editable paths) and release (git URLs) configurations across related projects, and can clone missing local dependency checkouts so those path sources resolve.

## Installation

Install globally to make the command available system-wide:

```bash
uv tool install https://github.com/CommanderPho/uv-deps-switcher.git
cd uv-deps-switcher
uv tool install .
```

For editable/development installation:

```bash
uv tool install -e .
```

After installation, the `uv-deps-switcher` command will be available globally from any directory.

## Configuration

Create a configuration file (`.uv-deps-switcher.toml` or `uv-deps-switcher.toml`) to define groups of repositories that should be switched together.

### Configuration File Location

The tool searches for config files in:
1. Current directory and parent directories (up to workspace root)
2. User home directory (`~/.uv-deps-switcher.toml`)

### Configuration Format

```toml
[groups.main]
description = "Main development group"
repos = ["PhoLogToLabStreamingLayer", "whisper-timestamped"]

[groups.all]
description = "All repos with templating"
repos = ["PhoLogToLabStreamingLayer", "whisper-timestamped", "PhoPyLSLhelper"]
```

Optional: `default_github_username` — when a missing dependency has no `git` URL in the release template, the tool resolves a GitHub username via the following priority chain:
1. `default_github_username` in this config file (explicit override — highest priority)
2. The active repo's `git remote origin` URL (e.g. `https://github.com/CommanderPho/repo.git` → `CommanderPho`)
3. `git config --global github.user` (common GitHub CLI / git convention)
4. Environment variables: `GITHUB_USERNAME`, `GH_USER`, or `GITHUB_USER`

Set `default_github_username` to override all automatic detection (e.g. for a fixed fork or non-GitHub host).

### Project Requirements

Mode switching requires:
- A `templating/` directory containing:
  - `pyproject_template_dev.toml_fragment` - Dev mode template (local editable paths)
  - `pyproject_template_release.toml_fragment` - Release mode template (git URLs)
  - *(optional)* Any additional `pyproject_template_<name>.toml_fragment` files are automatically detected as **custom modes** named `<name>` (e.g. `pyproject_template_kdiba.toml_fragment` → mode `kdiba`).
- Add `templating/uv_deps_switcher/backups/` to your repo's `.gitignore` so pyproject.toml backups are not committed (the tool does this automatically on first run).

`uv-deps-switcher fetch` only needs a `pyproject.toml`. Templates improve clone URL lookup, but fetch can fall back to git sources already in `pyproject.toml` or to the GitHub username chain below.

#### Custom Modes

Drop any extra `pyproject_template_<name>.toml_fragment` file into a project's `templating/` folder and it becomes a custom mode:

```
templating/
  pyproject_template_dev.toml_fragment      ← built-in
  pyproject_template_release.toml_fragment  ← built-in
  pyproject_template_kdiba.toml_fragment    ← custom mode 'kdiba'
```

Custom modes behave like `dev` mode (local paths, clone-checking) if their template contains `path =` entries, or like `release` mode otherwise. Run `uv-deps-switcher list-modes` from inside a project to see which custom modes are available.

The templates should contain the `[tool.uv.sources]` section that will replace the corresponding section in each project's `pyproject.toml`.

### Environment Variable Support

Templates support the `ACTIVE_DEV_PATH_PREFIX` environment variable for machine-specific path configurations:

- **On machines where repos are siblings** (e.g., `ACTIVE_DEV/PhoOfflineEEGAnalysis`, `ACTIVE_DEV/PhoPyLSLhelper`):
  - Leave `ACTIVE_DEV_PATH_PREFIX` unset or set to empty string
  - Paths will be: `../PhoPyLSLhelper`, `../PhoPyMNEHelper`, etc.

- **On machines where repos are in an ACTIVE_DEV subfolder**:
  - Set `ACTIVE_DEV_PATH_PREFIX=ACTIVE_DEV/`
  - Paths will be: `../ACTIVE_DEV/PhoPyLSLhelper`, `../ACTIVE_DEV/PhoPyMNEHelper`, etc.

In template files, use the placeholder `{ACTIVE_DEV_PATH_PREFIX}` (for plain TOML templates) or `{{ ACTIVE_DEV_PATH_PREFIX }}` (for Jinja2 templates):

```toml
phopylslhelper = { path = "../{ACTIVE_DEV_PATH_PREFIX}PhoPyLSLhelper", editable = true }
```

## Usage

### Switch a Group

Switch all repos in a defined group:

```bash
# Switch to dev mode (local editable paths)
uv-deps-switcher dev --group main

# Switch to release mode (git URLs)
uv-deps-switcher release --group main
```

### Switch All Repos

Switch all detected repos (ignores groups):

```bash
uv-deps-switcher dev --all
```

### Switch a Single Repo

Switch a single repo by name:

```bash
uv-deps-switcher dev --repo PhoLogToLabStreamingLayer
```

### Switch Current Project (Local Mode)

When inside a valid project folder (containing the templating files), you can switch just that project without any flags:

```bash
cd /path/to/my-project
uv-deps-switcher dev      # Switch current project to dev mode
uv-deps-switcher release  # Switch current project to release mode
```

This is useful for quickly switching a single project without needing to specify groups or repo names.

### Custom Modes

If a project has additional template files such as `templating/pyproject_template_kdiba.toml_fragment`, they are automatically available as custom modes:

```bash
cd /path/to/my-project
uv-deps-switcher kdiba        # Apply custom 'kdiba' template
uv-deps-switcher list-modes   # Show all built-in and custom modes for this project
```

Custom modes work with all the same flags (`--group`, `--all`, `--repo`, `--dry-run`, etc.). If the custom template contains `path =` entries the tool will perform the same missing-dependency clone-check as `dev` mode.

### Deploy Templates to Current Project

Generate template fragments for the current project based on its existing `[tool.uv.sources]` and `[project.dependencies]`:

```bash
cd /path/to/my-project
uv-deps-switcher deploy-templates

# Dry run to preview what would be created
uv-deps-switcher deploy-templates --dry-run
```

This command:
1. Reads the current `[tool.uv.sources]` section from `pyproject.toml`
2. Filters sources to only include dependencies listed in `[project.dependencies]`
3. Generates dev templates (with local editable paths)
4. Generates external templates (with checkout-prefix local paths)
5. Generates release templates (with git URLs inferred from local repos)
6. Generates workspace templates (`workspace = true` for local path deps)
7. Writes those fragments to the `templating/` directory

### Transitive Source Overrides

Some packages declare local `path` sources for their own dependencies (e.g. `phopymnehelper` → `phopylslhelper`). When the parent is installed from git, uv mis-resolves those paths as subdirectories of the git checkout.

`deploy-templates` automatically adds known transitive overrides to generated release fragments. Today:

- `phopymnehelper` → also emits `phopylslhelper` git source

Consumers should keep these overrides in `pyproject_template_release.toml_fragment` even when `phopylslhelper` is not a direct `[project.dependencies]` entry. Upstream libraries should also commit release-mode `pyproject.toml` files (git URLs, not local paths) for dependencies that are separate repositories.

### Auto-Clone Missing Dependencies

When switching to dev mode, if any local dependency paths don't exist, the tool will offer to clone them from GitHub. Clone URLs come from the release template when present; for dependencies with no `git` URL in the release template, the tool builds a fallback URL (`https://github.com/<username>/<repo>.git`, where `<repo>` is the last path component of the dev path) using a username resolved from the following priority chain:

1. `default_github_username` in `.uv-deps-switcher.toml` (explicit override)
2. The active repo's `git remote origin` URL (e.g. `https://github.com/CommanderPho/emotiv-lsl.git` → `CommanderPho`)
3. `git config --global github.user` (common GitHub CLI / git convention — set via `git config --global github.user YourUsername`)
4. Environment variables: `GITHUB_USERNAME`, `GH_USER`, or `GITHUB_USER`

```
$ uv-deps-switcher dev
Processing my-project...
  Missing local dependencies:
    - phopylslhelper -> ../PhoPyLSLhelper (not found)
    - neuropy -> ../NeuroPy (not found)
  
  Clone 2 missing repo(s) from GitHub? [y/N]: y
    Cloning https://github.com/CommanderPho/phopylslhelper.git...
    Cloned to ../PhoPyLSLhelper
    Cloning https://github.com/CommanderPho/NeuroPy.git...
    Cloned to ../NeuroPy
  Updated my-project to dev mode
```

Use `--no-clone` to skip this prompt and handle missing dependencies manually.

### Fetch Missing Local Checkouts

Clone missing local dependency directories without switching modes or rewriting `pyproject.toml`.

By default, `fetch` looks at the current project's `[tool.uv.sources]` `path` entries. Pass a mode to also include that mode template's path entries. This is required when `pyproject.toml` still points at git URLs:

```bash
# Clone missing paths already listed in pyproject.toml
uv-deps-switcher fetch

# Also clone paths from the dev template
uv-deps-switcher fetch dev

# Clone external-mode destinations into ./EXTERNAL
uv-deps-switcher fetch external --checkout-dest ./EXTERNAL
```

A destination is treated as missing when it does not exist, is an empty directory, or is otherwise not a usable checkout. Non-empty existing directories are left unchanged. Parent directories such as `./EXTERNAL` are created automatically.

Git clone URL priority:
1. `git` sources in `templating/` fragments, preferring `pyproject_template_release.toml_fragment`
2. `git` sources already present in `pyproject.toml`
3. The GitHub username fallback used by auto-clone (`https://github.com/<username>/<dest-folder>.git`)

If a missing dependency has no usable URL, or a clone fails, `fetch` exits non-zero. Failed clones are cleaned up so a later retry is not blocked by a leftover partial directory.

Fetch is recursive by default: after a checkout is present, missing local path dependencies of that repo are fetched too. Use `--no-recursive` to fetch only the requested project(s). `fetch external` needs `--checkout-dest` or `ACTIVE_DEV_PATH_PREFIX` (or an `ACTIVE_DEV` ancestor) so destination paths can be resolved.

```bash
uv-deps-switcher fetch --dry-run
uv-deps-switcher fetch --yes
uv-deps-switcher fetch --no-recursive
uv-deps-switcher fetch --group main
uv-deps-switcher fetch --all
uv-deps-switcher fetch --repo pyPhoTimeline
```

### Recursive Switching (dev-like modes)

When switching to a dev-like mode (`dev`, `external`, or a custom mode whose template uses local `path =` entries), the tool also switches every cloned dependency repo to the same mode. This keeps all `pyproject.toml` files in the checkout tree pointing at the same local editable sources, avoiding uv conflicts such as a parent repo using `./EXTERNAL/PhoPyLSLhelper` while a nested repo still references `git+https://...`.

For `external` mode, each nested repo gets an absolute checkout prefix equal to the shared checkout directory (e.g. `./EXTERNAL` resolved to an absolute path), so sibling dependencies resolve to identical paths.

Nested repos without templating files get templates deployed automatically before switching. Use `--no-recursive` to switch only the requested repo(s).

```bash
# Switch pyPhoTimeline and all EXTERNAL checkouts to external mode
uv-deps-switcher external --checkout-dest ./EXTERNAL

# Switch only the top-level repo, leave nested checkouts unchanged
uv-deps-switcher external --checkout-dest ./EXTERNAL --no-recursive
```

### Additional Options

```bash
# Skip confirmation prompt
uv-deps-switcher dev --group main --yes

# Specify workspace root explicitly
uv-deps-switcher dev --group main --workspace-root /path/to/workspace

# Dry run (show what would be changed without making changes)
uv-deps-switcher dev --group main --dry-run

# Skip auto-clone prompts for missing dependencies
uv-deps-switcher dev --no-clone

# Skip recursive switching of cloned dependency repos (dev-like modes only)
uv-deps-switcher external --checkout-dest ./EXTERNAL --no-recursive

# Clone missing local dependency checkouts without switching modes
uv-deps-switcher fetch
uv-deps-switcher fetch external --checkout-dest ./EXTERNAL

# List available groups
uv-deps-switcher list-groups
```

## How It Works

1. **Workspace Detection**: The tool automatically detects the workspace root by looking for:
   - `.code-workspace` files
   - `.vscode` folders
   - `ACTIVE_DEV` directory name
   - Or use `--workspace-root` to specify explicitly

2. **Project Discovery**: Mode switching scans the workspace for projects containing:
   - `templating/pyproject_template_dev.toml_fragment`
   - `templating/pyproject_template_release.toml_fragment`

   `fetch --all` / `--group` / `--repo` instead discovers workspace children that contain a `pyproject.toml`.

3. **Template Application**: Replaces the `[tool.uv.sources]` section in each project's `pyproject.toml` with the content from the appropriate template file.

4. **Fetch**: Resolves local destination paths, looks up git remotes, and clones missing checkouts without editing `pyproject.toml`.

## Example Template Files

### `templating/pyproject_template_dev.toml_fragment`
```toml
[tool.uv.sources]
lab-recorder-python = { path = "../lab-recorder-python", editable = true }
whisper-timestamped = { path = "../whisper-timestamped", editable = true }
phopylslhelper = { path = "../PhoPyLSLhelper", editable = true }
```

### `templating/pyproject_template_release.toml_fragment`
```toml
[tool.uv.sources]
lab-recorder-python = { git = "https://github.com/CommanderPho/lab-recorder-python.git"}
whisper-timestamped = { git = "https://github.com/CommanderPho/whisper-timestamped.git"} 
phopylslhelper = { git = "https://github.com/CommanderPho/phopylslhelper.git" }
```

## Requirements

- Python 3.10+
- Git, for clone, fetch, and release-template inference from local checkouts
- `tomli` (for Python < 3.11) or `tomllib` (built-in for Python 3.11+)
- `jinja2` (for template rendering)

## License

MIT
