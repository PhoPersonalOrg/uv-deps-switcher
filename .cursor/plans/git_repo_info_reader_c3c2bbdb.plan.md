---
name: Git repo info reader
overview: Add a cross-platform `read_git_repo_info()` utility in a new `git.py` module, refactor existing remote URL logic into it, and wire it into `deploy-templates` so release fragments infer `git` + `rev` from local path dependencies.
todos:
  - id: git-module
    content: Create src/uv_deps_switcher/git.py with normalize_git_remote_url, is_git_repository, get_git_remote_url, read_git_repo_info
    status: completed
  - id: refactor-main
    content: Refactor main.py to import git helpers; remove inline get_git_remote_url
    status: completed
  - id: release-inference
    content: Add infer_git_source_from_path, format_source_line; extend generate_release_template and deploy_templates
    status: completed
  - id: test-git
    content: Add tests/test_git.py with temp-repo git subprocess fixtures
    status: completed
  - id: test-deploy-integration
    content: Add deploy-templates integration test asserting inferred git URL + rev in release fragment
    status: completed
isProject: false
---

# Git Remote and Branch Reader

## Context

[`main.py`](src/uv_deps_switcher/main.py) already has `get_git_remote_url()` (lines 651–671) which reads `origin` via `git remote get-url`, but:

- It only returns the URL (no branch/rev)
- It checks `(repo_path / ".git").exists()` instead of asking git directly (misses some worktree layouts)
- Release template generation in `deploy-templates` still uses **static Jinja URLs** in [`pyproject_template_release.toml_fragment.j2`](src/uv_deps_switcher/templates/pyproject_template_release.toml_fragment.j2), not live repo metadata

You chose to **wire this into deploy-templates**, so the plan covers both the utility and release inference.

## Architecture

```mermaid
flowchart TD
    deploy[deploy_templates] --> sources[read_current_sources]
    deploy --> genRelease[generate_release_template]
    genRelease --> pathDeps["path-based deps"]
    genRelease --> staticFallback["Jinja static fallback"]
    pathDeps --> resolve[resolve_dependency_path]
    resolve --> readInfo[read_git_repo_info]
    readInfo --> gitCLI["git -C path ..."]
    readInfo --> releaseDict["git + rev entries"]
    staticFallback --> releaseDict
    releaseDict --> tomlFragment["[tool.uv.sources] fragment"]
```

## 1. New module: [`src/uv_deps_switcher/git.py`](src/uv_deps_switcher/git.py)

Add focused git helpers using the existing subprocess + `git` CLI pattern (no new dependencies; works on Windows/macOS/Linux when git is installed).

### `normalize_git_remote_url(url: str) -> str`
Extract SSH→HTTPS normalization from current `get_git_remote_url` (`git@github.com:user/repo.git` → `https://github.com/user/repo.git`).

### `is_git_repository(repo_path: Path) -> bool`
Use `git -C <path> rev-parse --is-inside-work-tree` instead of checking `.git` manually. More reliable for worktrees and submodule checkouts.

### `get_git_remote_url(repo_path: Path, remote_name: str = "origin") -> Optional[str]`
Move existing function here; switch to `git -C` flag; delegate URL normalization.

### `read_git_repo_info(repo_path: Path, remote_name: str = "origin") -> Optional[dict]`
Core new function. Returns `None` when the path is missing, not a directory, or not a git work tree.

**Return shape** (plain dict, matching existing codebase style):

| Key | Type | Description |
|-----|------|-------------|
| `remote_name` | `str` | e.g. `"origin"` |
| `remote_url` | `str` | normalized HTTPS URL |
| `branch` | `Optional[str]` | current branch name; `None` when detached HEAD |
| `commit` | `str` | full HEAD SHA |

**Git commands** (all via `subprocess.run`, `git -C str(repo_path)`, 10s timeout, no `shell=True`):

1. `rev-parse --is-inside-work-tree` — gate
2. `remote get-url <remote_name>` — remote URL
3. `rev-parse --abbrev-ref HEAD` — branch (`HEAD` → treat as detached, set `branch=None`)
4. `rev-parse HEAD` — commit SHA

Cross-platform notes:
- Always pass paths through `str(Path(...))` for Windows compatibility
- Catch `FileNotFoundError` (git not installed) and return `None` / `False` gracefully

## 2. Refactor callers in [`main.py`](src/uv_deps_switcher/main.py)

- Import `get_git_remote_url`, `read_git_repo_info` from `.git`
- Remove the inline `get_git_remote_url` definition
- `get_github_username_from_origin` and `resolve_github_username` stay in `main.py`, now calling the moved helper

## 3. Wire into release template generation

### New helpers in `main.py`

**`infer_git_source_from_path(project_path: Path, dep_name: str, path_value: str) -> Optional[dict]`**
- Resolve with existing `resolve_dependency_path()`
- Call `read_git_repo_info(abs_path)`
- Return `{"git": url, "rev": branch_or_commit}` where `rev` is branch if set, else commit; omit `rev` key only if neither is available
- Print a warning to stderr when the path exists but git info cannot be read

**`format_source_line(dep_name: str, spec: dict) -> str`**
- Serialize one `[tool.uv.sources]` entry, e.g. `phopylslhelper = { git = "...", rev = 'develop' }`
- Reuse quoting style from existing templates (single-quoted `rev`)

**`generate_release_template(include_deps, project_path, sources=None) -> str`** (extend signature)
- When `sources` is provided (from `deploy_templates`):
  - For each `dep` in `include_deps`:
    - If `sources[dep]` has `path` → use `infer_git_source_from_path`
    - Elif `sources[dep]` has `git` → preserve existing git/rev from pyproject
    - Else → fall back to current Jinja static template for that dep (preserves transitive entries like `phopylslhelper` when only `phopymnehelper` is a direct git dep)
- When `sources` is `None` (non-deploy callers) → keep current Jinja-only behavior

### Update `deploy_templates`
Pass `sources` into `generate_release_template`:

```python
release_template = generate_release_template(include_deps, project_path, sources=sources)
```

## 4. Tests: [`tests/test_git.py`](tests/test_git.py)

Use `tempfile.TemporaryDirectory` + real `git` subprocess calls (same pattern as existing tests).

| Test | Asserts |
|------|---------|
| `read_git_repo_info_nonexistent_path` | returns `None` |
| `read_git_repo_info_not_git_dir` | returns `None` |
| `read_git_repo_info_with_branch` | init repo, add `origin`, commit on `develop`, correct URL + branch + commit |
| `normalize_git_remote_url_ssh` | SSH URL normalized to HTTPS |
| `get_git_remote_url_delegates` | thin wrapper still works |

Helper for test setup: `_init_test_repo(path, remote_url, branch)` — `git init`, `git remote add origin`, minimal commit (`user.name`/`user.email` set locally), checkout branch.

### Extend [`tests/test_deploy_templates.py`](tests/test_deploy_templates.py)

Add `test_deploy_release_infers_git_from_local_path`:
- Create sibling git repo with known `origin` URL and branch
- Project `pyproject.toml` with `path` source pointing at it
- Run `deploy_templates`
- Assert release fragment contains inferred `git` URL and `rev`

Existing tests (especially transitive `phopymnehelper` → `phopylslhelper`) should continue passing via Jinja fallback.

## 5. Out of scope (follow-up)

- Changing `switch` / `clone` flows beyond what already uses `get_git_remote_url`
- Replacing static Jinja dev/external templates with dynamic path generation
- Reading **all** remotes (only `origin` by default, overridable via `remote_name` param)

## Files changed

| File | Change |
|------|--------|
| [`src/uv_deps_switcher/git.py`](src/uv_deps_switcher/git.py) | **New** — git inspection utilities |
| [`src/uv_deps_switcher/main.py`](src/uv_deps_switcher/main.py) | Refactor imports; release inference + formatting; pass `sources` in deploy |
| [`tests/test_git.py`](tests/test_git.py) | **New** — unit tests for git module |
| [`tests/test_deploy_templates.py`](tests/test_deploy_templates.py) | Integration test for inferred release fragment |
