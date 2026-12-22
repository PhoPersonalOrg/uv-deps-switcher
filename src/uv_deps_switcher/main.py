"""Main CLI entry point for UV dependency switcher."""

import argparse
import os
import re
import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from jinja2 import Environment, BaseLoader, TemplateNotFound

try:
    import tomllib
except ImportError:
    import tomli as tomllib

from .config import find_config_file, get_default_github_username, get_github_username_from_env, get_github_username_from_git_config, get_group_repos, list_groups, load_config
from .git import get_git_remote_url, read_git_repo_info


# Transitive deps that need explicit [tool.uv.sources] overrides in release mode
# when a parent package is installed from git with local path sources in its pyproject.
TRANSITIVE_SOURCE_OVERRIDES: Dict[str, List[str]] = {
    "phopymnehelper": ["phopylslhelper"],
}


def expand_include_deps(deps: Set[str]) -> Set[str]:
    """Add transitive source overrides required by the given direct dependencies."""
    expanded = set(deps)
    changed = True
    while changed:
        changed = False
        for dep in list(expanded):
            for transitive in TRANSITIVE_SOURCE_OVERRIDES.get(dep, []):
                if transitive not in expanded:
                    expanded.add(transitive)
                    changed = True
    return expanded


class PackageTemplateLoader(BaseLoader):
    """Jinja2 template loader that loads from package resources."""
    
    def __init__(self, package: str):
        self.package = package
    
    def get_source(self, environment, template):
        try:
            # Python 3.9+ way to read package resources
            template_path = resources.files(self.package).joinpath(template)
            source = template_path.read_text(encoding="utf-8")
            return source, str(template_path), lambda: True
        except (FileNotFoundError, TypeError):
            raise TemplateNotFound(template)


def get_jinja_env() -> Environment:
    """Get Jinja2 environment configured to load templates from package."""
    loader = PackageTemplateLoader("uv_deps_switcher.templates")
    return Environment(loader=loader, keep_trailing_newline=True)


def parse_template_sources(template_content: str) -> dict:
    """Parse template content and extract the [tool.uv.sources] dictionary."""
    try:
        parsed = tomllib.loads(template_content)
        return parsed.get("tool", {}).get("uv", {}).get("sources", {})
    except Exception:
        return {}


def extract_dev_paths(template_content: str) -> Dict[str, str]:
    """Extract local paths from dev template. Returns {dep_name: local_path}."""
    sources = parse_template_sources(template_content)
    paths = {}
    for dep_name, config in sources.items():
        if isinstance(config, dict) and "path" in config:
            paths[dep_name] = config["path"]
    return paths


def extract_git_sources(template_content: str) -> Dict[str, Tuple[str, Optional[str]]]:
    """Extract git sources from release template. Returns {dep_name: (git_url, rev)}."""
    sources = parse_template_sources(template_content)
    git_sources = {}
    for dep_name, config in sources.items():
        if isinstance(config, dict) and "git" in config:
            rev = config.get("rev")
            git_sources[dep_name] = (config["git"], rev if isinstance(rev, str) else None)
    return git_sources


def resolve_dependency_path(project_path: Path, path_value: str) -> Path:
    """Resolve a dependency path from a template (relative or absolute)."""
    path = Path(path_value)
    if path.is_absolute():
        return path.resolve()
    return (project_path / path_value).resolve()


def _dir_is_empty(path: Path) -> bool:
    """Return True when *path* is an existing empty directory."""
    try:
        next(path.iterdir())
        return False
    except StopIteration:
        return True
    except OSError:
        return False


def destination_is_ready(path: Path) -> bool:
    """Return True when *path* is a usable local dependency checkout.

    Missing paths, broken symlinks, files, and empty directories are not ready.
    """
    if path.is_symlink():
        return path.exists()
    if not path.exists() or path.is_file():
        return False
    if path.is_dir():
        return not _dir_is_empty(path)
    return False


def find_missing_dependencies(project_path: Path, dev_paths: Dict[str, str]) -> List[Tuple[str, str]]:
    """Check which local dependency paths are not ready. Returns list of (dep_name, missing_path)."""
    missing = []
    for dep_name, path_value in dev_paths.items():
        abs_path = resolve_dependency_path(project_path, path_value)
        if not destination_is_ready(abs_path):
            missing.append((dep_name, path_value))
    return missing


def normalize_clone_rev(rev: str) -> str:
    """Normalize uv-style revs into names accepted by git clone --branch."""
    if rev.startswith("origin/"):
        return rev[len("origin/"):]
    return rev


def is_commit_sha(rev: str) -> bool:
    """Return True when *rev* looks like a git commit SHA."""
    return bool(re.fullmatch(r"[0-9a-fA-F]{7,40}", rev))


def _cleanup_failed_clone(target_path: Path, *, created_target: bool, reused_empty_dir: bool) -> None:
    """Remove leftover files from a failed clone so a later retry can succeed."""
    try:
        if created_target and target_path.exists():
            if target_path.is_dir() and not target_path.is_symlink():
                shutil.rmtree(target_path)
            else:
                target_path.unlink()
        elif reused_empty_dir and target_path.is_dir():
            for child in target_path.iterdir():
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
    except Exception as e:
        print(f"    Warning: Could not clean up failed clone at {target_path}: {e}", file=sys.stderr)


def clone_dependency(git_url: str, target_path: Path, rev: Optional[str] = None, dry_run: bool = False, replace_existing: bool = False) -> bool:
    """Clone a git repository to the specified path."""
    clone_rev = normalize_clone_rev(rev) if rev else None
    checkout_after_clone = clone_rev if clone_rev and is_commit_sha(clone_rev) else None
    clone_command = ["git", "clone", git_url, str(target_path)]
    if clone_rev and checkout_after_clone is None:
        clone_command = ["git", "clone", "--branch", clone_rev, git_url, str(target_path)]

    target_exists = target_path.exists() or target_path.is_symlink()
    reused_empty_dir = (
        target_path.exists()
        and target_path.is_dir()
        and not target_path.is_symlink()
        and _dir_is_empty(target_path)
    )

    if dry_run:
        rev_msg = f" at {clone_rev}" if clone_rev else ""
        if replace_existing and target_exists and not reused_empty_dir:
            print(f"    [DRY RUN] Would remove {target_path}")
        print(f"    [DRY RUN] Would clone {git_url}{rev_msg} to {target_path}")
        if checkout_after_clone:
            print(f"    [DRY RUN] Would checkout {checkout_after_clone} in {target_path}")
        return True

    if target_path.exists() and target_path.is_file():
        print(f"    Error: {target_path} exists and is a file, cannot clone", file=sys.stderr)
        return False
    
    if target_exists and not reused_empty_dir:
        if replace_existing:
            try:
                print(f"    Removing existing checkout at {target_path}...")
                if target_path.is_dir() and not target_path.is_symlink():
                    shutil.rmtree(target_path)
                else:
                    target_path.unlink()
            except Exception as e:
                print(f"    Error removing {target_path}: {e}", file=sys.stderr)
                return False
        else:
            print(f"    Warning: {target_path} already exists, skipping clone", file=sys.stderr)
            return True

    created_target = not target_path.exists()
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        rev_msg = f" at {clone_rev}" if clone_rev else ""
        print(f"    Cloning {git_url}{rev_msg}...")
        result = subprocess.run(clone_command, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            print(f"    Error cloning: {result.stderr}", file=sys.stderr)
            _cleanup_failed_clone(target_path, created_target=created_target, reused_empty_dir=reused_empty_dir)
            return False
        if checkout_after_clone:
            checkout_result = subprocess.run(["git", "-C", str(target_path), "checkout", checkout_after_clone], capture_output=True, text=True, timeout=120)
            if checkout_result.returncode != 0:
                print(f"    Error checking out {checkout_after_clone}: {checkout_result.stderr}", file=sys.stderr)
                _cleanup_failed_clone(target_path, created_target=created_target, reused_empty_dir=reused_empty_dir)
                return False
        if not destination_is_ready(target_path):
            print(f"    Error: Clone finished but {target_path} is not a usable checkout", file=sys.stderr)
            _cleanup_failed_clone(target_path, created_target=created_target, reused_empty_dir=reused_empty_dir)
            return False
        print(f"    Cloned to {target_path}")
        return True
    except FileNotFoundError:
        print("    Error: git executable not found. Install Git and retry.", file=sys.stderr)
        _cleanup_failed_clone(target_path, created_target=created_target, reused_empty_dir=reused_empty_dir)
        return False
    except subprocess.TimeoutExpired:
        print(f"    Error: Clone timed out after 5 minutes", file=sys.stderr)
        _cleanup_failed_clone(target_path, created_target=created_target, reused_empty_dir=reused_empty_dir)
        return False
    except Exception as e:
        print(f"    Error cloning: {e}", file=sys.stderr)
        _cleanup_failed_clone(target_path, created_target=created_target, reused_empty_dir=reused_empty_dir)
        return False


def check_and_clone_missing_deps(project_path: Path, dev_template: str, release_template: str, dry_run: bool = False, auto_yes: bool = False, no_clone: bool = False, default_github_username: Optional[str] = None, replace_repos: bool = False) -> bool:
    """Check for missing dependencies and offer to clone them. Returns True if ready to proceed."""
    if no_clone:
        return True
    
    # Extract paths and URLs from templates
    dev_paths = extract_dev_paths(dev_template)
    git_sources = extract_git_sources(release_template)
    
    effective_username = resolve_github_username(project_path, config_override=default_github_username)
    
    # Find paths that need clone work.
    deps_to_clone = list(dev_paths.items()) if replace_repos else find_missing_dependencies(project_path, dev_paths)
    
    if not deps_to_clone:
        return True
    
    # Show dependencies that will be cloned or replaced.
    if replace_repos:
        print("  Will replace local dependency checkout(s):")
    else:
        print("  Missing local dependencies:")
    cloneable = []
    for dep_name, rel_path in deps_to_clone:
        abs_path = resolve_dependency_path(project_path, rel_path)
        path_status = "exists" if abs_path.exists() or abs_path.is_symlink() else "missing"
        if dep_name in git_sources:
            git_url, rev = git_sources[dep_name]
            if replace_repos:
                print(f"    - {dep_name} -> {rel_path} ({path_status})")
            else:
                print(f"    - {dep_name} -> {rel_path} (not found)")
            cloneable.append((dep_name, rel_path, git_url, rev))
        elif effective_username:
            repo_name = Path(rel_path).name
            fallback_url = f"https://github.com/{effective_username}/{repo_name}.git"
            if replace_repos:
                print(f"    - {dep_name} -> {rel_path} ({path_status}, inferred from origin)")
            else:
                print(f"    - {dep_name} -> {rel_path} (not found, inferred from origin)")
            cloneable.append((dep_name, rel_path, fallback_url, None))
        else:
            if replace_repos:
                print(f"    - {dep_name} -> {rel_path} ({path_status}, no git URL available)")
            else:
                print(f"    - {dep_name} -> {rel_path} (not found, no git URL available)")
    
    if not cloneable:
        print("  Warning: No git URLs available for missing dependencies", file=sys.stderr)
        return True  # Continue anyway, uv will fail later if deps are missing
    
    # Ask user if they want to clone
    if not dry_run and not auto_yes:
        if replace_repos:
            response = input(
                f"\n  Remove and re-clone {len(cloneable)} repo(s)? "
                "This deletes existing directories. [y/N]: "
            )
        else:
            response = input(f"\n  Clone {len(cloneable)} missing repo(s) from GitHub? [y/N]: ")
        if response.lower() not in ["y", "yes"]:
            if replace_repos:
                print("  Skipping replacement, continuing with switch...")
            else:
                print("  Skipping clone, continuing with switch...")
            return True
    
    # Clone each missing dependency
    all_success = True
    for dep_name, rel_path, git_url, rev in cloneable:
        target_path = resolve_dependency_path(project_path, rel_path)
        if not clone_dependency(
            git_url,
            target_path,
            rev=rev,
            dry_run=dry_run,
            replace_existing=replace_repos,
        ):
            all_success = False
    
    return all_success


def _is_self_path(path_value: str) -> bool:
    """Return True when *path_value* refers to the current project."""
    normalized = path_value.replace("\\", "/").rstrip("/")
    return normalized in {".", ""}


def extract_pyproject_paths(pyproject_path: Path) -> Dict[str, str]:
    """Extract local path sources from pyproject.toml. Returns {dep_name: local_path}."""
    sources = read_current_sources(pyproject_path)
    paths: Dict[str, str] = {}
    for dep_name, config in sources.items():
        path_value: Optional[str] = None
        if isinstance(config, dict) and isinstance(config.get("path"), str):
            path_value = config["path"]
        elif isinstance(config, list):
            for item in config:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    path_value = item["path"]
                    break
        if path_value and not _is_self_path(path_value):
            paths[dep_name] = path_value
    return paths


def collect_git_sources_from_templates(project_path: Path) -> Dict[str, Tuple[str, Optional[str]]]:
    """Collect git sources from templating fragments, preferring the release fragment."""
    templating_dir = project_path / "templating"
    git_sources: Dict[str, Tuple[str, Optional[str]]] = {}
    if not templating_dir.is_dir():
        return git_sources

    fragments: List[Path] = []
    release_fragment = templating_dir / "pyproject_template_release.toml_fragment"
    if release_fragment.is_file():
        fragments.append(release_fragment)

    prefix = "pyproject_template_"
    suffix = ".toml_fragment"
    for fragment in sorted(templating_dir.iterdir()):
        if not fragment.is_file():
            continue
        name = fragment.name
        if name.startswith(prefix) and name.endswith(suffix) and fragment != release_fragment:
            fragments.append(fragment)

    for fragment in fragments:
        try:
            content = fragment.read_text(encoding="utf-8")
        except Exception:
            continue
        for dep_name, spec in extract_git_sources(content).items():
            if dep_name not in git_sources:
                git_sources[dep_name] = spec
    return git_sources


def _git_source_from_config(config: object) -> Optional[Tuple[str, Optional[str]]]:
    """Return (git_url, rev) from a uv source config dict or list of dicts."""
    candidates = config if isinstance(config, list) else [config]
    for item in candidates:
        if isinstance(item, dict) and isinstance(item.get("git"), str):
            rev = item.get("rev")
            return item["git"], rev if isinstance(rev, str) else None
    return None


def collect_git_sources_for_fetch(project_path: Path) -> Dict[str, Tuple[str, Optional[str]]]:
    """Collect git sources from templates, then fill gaps from pyproject.toml."""
    git_sources = collect_git_sources_from_templates(project_path)
    for dep_name, config in read_current_sources(project_path / "pyproject.toml").items():
        if dep_name in git_sources:
            continue
        spec = _git_source_from_config(config)
        if spec is not None:
            git_sources[dep_name] = spec
    return git_sources


def collect_fetch_destinations(
    project_path: Path,
    mode: Optional[str] = None,
    path_prefix_override: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """Return unique (dep_name, path) destinations from pyproject.toml and an optional mode template."""
    destinations: List[Tuple[str, str]] = []
    seen_resolved: Set[Path] = set()

    def _add(dep_name: str, path_value: str) -> None:
        if _is_self_path(path_value):
            return
        resolved = resolve_dependency_path(project_path, path_value)
        if resolved in seen_resolved:
            return
        seen_resolved.add(resolved)
        destinations.append((dep_name, path_value))

    for dep_name, path_value in extract_pyproject_paths(project_path / "pyproject.toml").items():
        _add(dep_name, path_value)

    if mode:
        template_content = read_template(project_path, mode, path_prefix_override=path_prefix_override)
        if template_content is None:
            print(
                f"  Warning: Could not read {mode} template for {project_path.name}; "
                "using pyproject.toml paths only",
                file=sys.stderr,
            )
        else:
            for dep_name, path_value in extract_dev_paths(template_content).items():
                _add(dep_name, path_value)

    return destinations


def fetch_missing_deps(
    project_path: Path,
    destinations: List[Tuple[str, str]],
    *,
    dry_run: bool = False,
    auto_yes: bool = False,
    default_github_username: Optional[str] = None,
) -> bool:
    """Clone missing local dependency checkouts. Does not modify pyproject.toml."""
    missing = [
        (dep_name, path_value)
        for dep_name, path_value in destinations
        if not destination_is_ready(resolve_dependency_path(project_path, path_value))
    ]
    if not missing:
        print("  No missing local dependency checkouts")
        return True

    git_sources = collect_git_sources_for_fetch(project_path)
    effective_username = resolve_github_username(project_path, config_override=default_github_username)

    print("  Missing local dependencies:")
    cloneable: List[Tuple[str, str, str, Optional[str]]] = []
    for dep_name, rel_path in missing:
        if dep_name in git_sources:
            git_url, rev = git_sources[dep_name]
            print(f"    - {dep_name} -> {rel_path} (not found)")
            cloneable.append((dep_name, rel_path, git_url, rev))
        elif effective_username:
            repo_name = Path(rel_path).name
            fallback_url = f"https://github.com/{effective_username}/{repo_name}.git"
            print(f"    - {dep_name} -> {rel_path} (not found, inferred from origin)")
            cloneable.append((dep_name, rel_path, fallback_url, None))
        else:
            print(f"    - {dep_name} -> {rel_path} (not found, no git URL available)")

    if not cloneable:
        print("  Error: No git URLs available for missing dependencies", file=sys.stderr)
        return False

    if len(cloneable) != len(missing):
        print("  Error: Some missing dependencies have no git URL", file=sys.stderr)

    if not dry_run and not auto_yes:
        response = input(f"\n  Clone {len(cloneable)} missing repo(s)? [y/N]: ")
        if response.lower() not in ["y", "yes"]:
            print("  Skipping clone...")
            return True

    all_success = True
    for _dep_name, rel_path, git_url, rev in cloneable:
        target_path = resolve_dependency_path(project_path, rel_path)
        if not dry_run:
            try:
                target_path.parent.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                print(f"    Error creating {target_path.parent}: {e}", file=sys.stderr)
                all_success = False
                continue
        if not clone_dependency(git_url, target_path, rev=rev, dry_run=dry_run):
            all_success = False

    if dry_run:
        return all_success and len(cloneable) == len(missing)

    unresolved = [
        (dep_name, path_value)
        for dep_name, path_value in missing
        if not destination_is_ready(resolve_dependency_path(project_path, path_value))
    ]
    if unresolved:
        print("  Error: Some local dependency checkouts are still missing:", file=sys.stderr)
        for dep_name, path_value in unresolved:
            print(f"    - {dep_name} -> {path_value}", file=sys.stderr)
        return False

    return all_success


def fetch_single_repo(
    repo_path: Path,
    *,
    mode: Optional[str] = None,
    dry_run: bool = False,
    auto_yes: bool = False,
    path_prefix_override: Optional[str] = None,
    required: bool = True,
) -> Tuple[bool, List[Path]]:
    """Fetch missing local dependency checkouts for one repo. Returns (success, local_dependency_paths)."""
    repo_name = repo_path.name
    print(f"Processing {repo_name}...")

    pyproject_path = repo_path / "pyproject.toml"
    if not pyproject_path.exists():
        print(f"  Warning: {pyproject_path} does not exist, skipping", file=sys.stderr)
        return (False if required else True), []

    destinations = collect_fetch_destinations(
        repo_path,
        mode=mode,
        path_prefix_override=path_prefix_override,
    )
    if not destinations:
        print("  No local path dependencies to fetch")
        return True, []

    default_username = get_default_github_username()
    ok = fetch_missing_deps(
        repo_path,
        destinations,
        dry_run=dry_run,
        auto_yes=auto_yes,
        default_github_username=default_username,
    )

    local_dep_paths: List[Path] = []
    for _dep_name, path_value in destinations:
        abs_path = resolve_dependency_path(repo_path, path_value)
        if dry_run:
            local_dep_paths.append(abs_path)
        elif abs_path.exists() and (abs_path / "pyproject.toml").exists():
            local_dep_paths.append(abs_path)

    return ok, local_dep_paths


def fetch_repos(
    repos: List[Path],
    *,
    mode: Optional[str] = None,
    dry_run: bool = False,
    auto_yes: bool = False,
    path_prefix_override: Optional[str] = None,
    no_recursive: bool = False,
) -> int:
    """Fetch missing local dependency checkouts for a list of repos."""
    fail_count = 0
    recursive = not no_recursive

    visited: Set[Path] = set()
    worklist: List[Tuple[Path, Optional[str], bool]] = [
        (repo, path_prefix_override, False) for repo in repos
    ]

    while worklist:
        repo_path, prefix, is_nested = worklist.pop(0)
        repo_key = repo_path.resolve()
        if repo_key in visited:
            continue
        visited.add(repo_key)

        ok, local_dep_paths = fetch_single_repo(
            repo_path,
            mode=mode,
            dry_run=dry_run,
            auto_yes=auto_yes,
            path_prefix_override=prefix,
            required=not is_nested,
        )
        if not ok:
            fail_count += 1
            continue

        if not recursive:
            continue

        for dep_path in local_dep_paths:
            dep_key = dep_path.resolve()
            if dep_key in visited:
                continue
            if not dep_path.exists():
                continue
            if mode == "external":
                nested_prefix = dep_path.parent.resolve().as_posix()
            else:
                nested_prefix = prefix
            worklist.append((dep_path, nested_prefix, True))

    return fail_count


def find_projects_with_pyproject(workspace_root: Path) -> List[Path]:
    """Find workspace child directories that contain a pyproject.toml."""
    projects: List[Path] = []
    if not workspace_root.exists():
        return projects

    for item in workspace_root.iterdir():
        if item.is_dir() and (item / "pyproject.toml").exists():
            projects.append(item)
    return projects


def extract_source_key(line: str) -> Optional[str]:
    """Extract the key name from a TOML source line (e.g., 'some-dep = {...}' -> 'some-dep')."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or stripped.startswith("["):
        return None
    if "=" in stripped:
        key = stripped.split("=", 1)[0].strip()
        # Handle quoted keys
        if (key.startswith('"') and key.endswith('"')) or (key.startswith("'") and key.endswith("'")):
            key = key[1:-1]
        return key if key else None
    return None


def ensure_backup_dir_gitignored(project_path: Path) -> None:
    """Add the uv_deps_switcher backups folder to the project's .gitignore if not already present."""
    gitignore_path = project_path / ".gitignore"
    # The pattern we want to ensure is present
    pattern = "**/templating/uv_deps_switcher/backups"

    # Read existing content (or start fresh if the file doesn't exist)
    if gitignore_path.exists():
        existing = gitignore_path.read_text(encoding="utf-8")
    else:
        existing = ""

    # Check whether the pattern is already covered (exact line match)
    lines = existing.splitlines()
    if any(line.strip() == pattern for line in lines):
        return  # Already present, nothing to do

    # Append the pattern under a descriptive comment block
    addition = "\n# uv-deps-switcher\n" + pattern + "\n"
    with gitignore_path.open("a", encoding="utf-8") as f:
        f.write(addition)
    print(f"  Added '{pattern}' to {gitignore_path}")


def find_workspace_root(start_path: Path) -> Optional[Path]:
    """Find workspace root by looking for .code-workspace, .vscode, or ACTIVE_DEV."""
    current = start_path.resolve()
    
    # Check for .code-workspace or .vscode folder
    while current != current.parent:
        if (current / ".code-workspace").exists() or (current / ".vscode").exists():
            return current
        # Check if we're in ACTIVE_DEV
        if current.name == "ACTIVE_DEV":
            return current
        current = current.parent
    
    return None


def find_active_dev_dir(start_path: Path) -> Optional[Path]:
    """Walk up from *start_path* and return the nearest ancestor named ACTIVE_DEV."""
    current = start_path.resolve()
    while current != current.parent:
        if current.name == "ACTIVE_DEV":
            return current
        current = current.parent
    return None


def get_active_dev_path_prefix(
    project_path: Optional[Path] = None,
    override: Optional[str] = None,
    auto_detect_absolute: bool = False,
) -> str:
    """Resolve ACTIVE_DEV_PATH_PREFIX for template substitution.

    Priority:
    1. Explicit ``--checkout-dest`` override, when provided
    2. ``ACTIVE_DEV_PATH_PREFIX`` environment variable when explicitly set
       (including empty string — used for sibling-relative ``../`` templates)
    3. Auto-detect the nearest ``ACTIVE_DEV`` ancestor of *project_path* when
       absolute-prefix mode is enabled
    4. Empty string
    """
    if override is not None:
        return override

    if "ACTIVE_DEV_PATH_PREFIX" in os.environ:
        return os.environ["ACTIVE_DEV_PATH_PREFIX"]

    if auto_detect_absolute and project_path is not None:
        active_dev = find_active_dev_dir(project_path)
        if active_dev is not None:
            return active_dev.as_posix()

    return ""


def is_valid_project(project_path: Path) -> bool:
    """Check if a directory is a valid project with templating."""
    templating_dir = project_path / "templating"
    dev_template = templating_dir / "pyproject_template_dev.toml_fragment"
    release_template = templating_dir / "pyproject_template_release.toml_fragment"
    return dev_template.exists() and release_template.exists()


def is_valid_template_file(path: Path) -> bool:
    """A fragment is valid if it exists and starts with the [tool.uv.sources] header."""
    if not path.is_file():
        return False
    try:
        return path.read_text(encoding="utf-8").lstrip().startswith("[tool.uv.sources]")
    except Exception:
        return False


def find_projects_with_templating(workspace_root: Path) -> List[Path]:
    """Find all projects that have templating folders with both dev and release templates."""
    projects = []
    
    if not workspace_root.exists():
        return projects
    
    for item in workspace_root.iterdir():
        if not item.is_dir():
            continue
        
        templating_dir = item / "templating"
        if not templating_dir.exists() or not templating_dir.is_dir():
            continue
        
        dev_template = templating_dir / "pyproject_template_dev.toml_fragment"
        release_template = templating_dir / "pyproject_template_release.toml_fragment"
        
        if dev_template.exists() and release_template.exists():
            projects.append(item)
    
    return projects


def read_template(project_path: Path, mode: str, path_prefix_override: Optional[str] = None) -> Optional[str]:
    """Read template file for a project and process environment variable placeholders."""
    template_file = project_path / "templating" / f"pyproject_template_{mode}.toml_fragment"
    
    if not template_file.exists():
        return None
    
    try:
        template_content = template_file.read_text(encoding="utf-8")

        path_prefix = get_active_dev_path_prefix(
            project_path,
            override=path_prefix_override,
            auto_detect_absolute=(mode == "external"),
        )
        processed_content = template_content.replace("{ACTIVE_DEV_PATH_PREFIX}", path_prefix)
        return processed_content
    except Exception as e:
        print(f"Error reading template {template_file}: {e}", file=sys.stderr)
        return None


# Built-in modes that are always recognised regardless of templating folder contents.
BUILTIN_MODES: Set[str] = {"dev", "release", "workspace"}


def discover_custom_modes(project_path: Path) -> List[str]:
    """Scan a project's templating/ folder for extra mode templates.

    Any file named ``pyproject_template_<name>.toml_fragment`` that is *not*
    one of the built-in modes (dev, release, workspace) is treated as a custom
    dev mode named ``<name>``.

    Returns a sorted list of custom mode names (e.g. ['kdiba', 'staging']).
    """
    templating_dir = project_path / "templating"
    if not templating_dir.exists() or not templating_dir.is_dir():
        return []

    custom: List[str] = []
    prefix = "pyproject_template_"
    suffix = ".toml_fragment"
    for f in templating_dir.iterdir():
        if not f.is_file():
            continue
        name = f.name
        if name.startswith(prefix) and name.endswith(suffix):
            mode = name[len(prefix):-len(suffix)]
            if mode and mode not in BUILTIN_MODES:
                custom.append(mode)
    return sorted(custom)


def is_dev_like_mode(mode: str, project_path: Path, path_prefix_override: Optional[str] = None) -> bool:
    """Return True if *mode* uses local editable paths (i.e. contains path = entries).

    Built-in 'dev' mode is always dev-like.  For custom modes the template
    content is inspected: if it contains any ``path =`` entries it is treated as
    dev-like and clone-checking will be applied.
    """
    if mode == "dev":
        return True
    content = read_template(project_path, mode, path_prefix_override=path_prefix_override)
    if content is None:
        return False
    return bool(extract_dev_paths(content))


def get_valid_modes(project_path: Optional[Path] = None) -> List[str]:
    """Return the full list of accepted mode names for *project_path*.

    Always includes the three built-in modes.  If *project_path* is provided
    any custom modes discovered in that project's templating/ folder are
    appended.
    """
    modes = sorted(BUILTIN_MODES)
    if project_path is not None:
        custom = discover_custom_modes(project_path)
        modes = modes + [m for m in custom if m not in modes]
    return modes



def update_pyproject_sources(pyproject_path: Path, template_content: str, dry_run: bool = False) -> bool:
    """Update [tool.uv.sources] section in pyproject.toml, merging template items with existing entries."""
    if not pyproject_path.exists():
        print(f"Error: {pyproject_path} does not exist", file=sys.stderr)
        return False
    
    if dry_run:
        print(f"  [DRY RUN] Would update {pyproject_path}")
        return True
    
    try:
        # Parse template to get keys and build a mapping of key -> line content
        template_sources = parse_template_sources(template_content)
        template_keys = set(template_sources.keys())
        
        # Build template lines mapping (key -> full line text)
        template_lines_map = {}
        for tline in template_content.strip().split("\n"):
            tkey = extract_source_key(tline)
            if tkey and tkey in template_keys:
                template_lines_map[tkey] = tline
        
        # Track which template keys have been used
        used_template_keys = set()
        
        # Read current file
        content = pyproject_path.read_text(encoding="utf-8")
        lines = content.split("\n")
        new_lines = []
        in_sources_section = False
        section_found = False
        
        # Process lines to find and merge [tool.uv.sources] section
        i = 0
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            
            # Detect start of [tool.uv.sources] section
            if stripped == "[tool.uv.sources]":
                section_found = True
                in_sources_section = True
                new_lines.append("[tool.uv.sources]")
                i += 1
                
                # Process existing section lines and merge with template
                while i < len(lines):
                    next_line = lines[i]
                    next_stripped = next_line.strip()
                    
                    # Stop at next section (starts with [)
                    if next_stripped.startswith("[") and not next_stripped.startswith("[tool.uv.sources"):
                        in_sources_section = False
                        # Add any unused template keys before leaving section
                        for tkey in template_keys - used_template_keys:
                            if tkey in template_lines_map:
                                new_lines.append(template_lines_map[tkey])
                        # Add blank line before next section if needed
                        if new_lines and new_lines[-1].strip():
                            new_lines.append("")
                        new_lines.append(next_line)
                        i += 1
                        break
                    
                    # Check if this line has a key we should replace
                    line_key = extract_source_key(next_line)
                    if line_key and line_key in template_keys:
                        # Replace with template version
                        if line_key in template_lines_map:
                            new_lines.append(template_lines_map[line_key])
                        used_template_keys.add(line_key)
                    elif next_stripped:
                        # Keep existing line (not in template, or blank/comment)
                        new_lines.append(next_line)
                    else:
                        # Preserve blank lines
                        new_lines.append(next_line)
                    
                    i += 1
                
                # Handle case where section goes to end of file
                if in_sources_section:
                    in_sources_section = False
                    # Add any unused template keys
                    for tkey in template_keys - used_template_keys:
                        if tkey in template_lines_map:
                            new_lines.append(template_lines_map[tkey])
                continue
            
            # Regular line - add it if we're not in sources section
            if not in_sources_section:
                new_lines.append(line)
            
            i += 1
        
        # If section wasn't found, append it at the end
        if not section_found:
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines.append("[tool.uv.sources]")
            for tkey in template_keys:
                if tkey in template_lines_map:
                    new_lines.append(template_lines_map[tkey])
        
        # Save backup before writing changes
        backup_dir = pyproject_path.parent / "templating" / "uv_deps_switcher" / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        ensure_backup_dir_gitignored(pyproject_path.parent)
        shutil.copy2(pyproject_path, backup_dir / "pyproject.toml.bak")
        
        # Write updated content
        updated_content = "\n".join(new_lines)
        if not updated_content.endswith("\n"):
            updated_content += "\n"
        pyproject_path.write_text(updated_content, encoding="utf-8")
        return True
        
    except Exception as e:
        print(f"Error updating {pyproject_path}: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return False


def extract_package_name(dep_string: str) -> str:
    """Extract package name from a dependency string (e.g., 'package>=1.0' -> 'package')."""
    # Remove extras like [extra1,extra2]
    dep_string = re.split(r'\[', dep_string)[0]
    # Remove version specifiers
    dep_string = re.split(r'[<>=!~;]', dep_string)[0]
    return dep_string.strip()


def read_project_dependencies(pyproject_path: Path) -> Set[str]:
    """Read all dependency names from [project.dependencies] in a pyproject.toml file."""
    if not pyproject_path.exists():
        return set()
    
    try:
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
        
        deps = set()
        # Read from [project.dependencies]
        project_deps = data.get("project", {}).get("dependencies", [])
        for dep in project_deps:
            pkg_name = extract_package_name(dep)
            if pkg_name:
                deps.add(pkg_name)
        
        # Also read from [project.optional-dependencies] if present
        optional_deps = data.get("project", {}).get("optional-dependencies", {})
        for group_deps in optional_deps.values():
            for dep in group_deps:
                pkg_name = extract_package_name(dep)
                if pkg_name:
                    deps.add(pkg_name)
        
        return deps
    except Exception as e:
        print(f"Error reading dependencies from {pyproject_path}: {e}", file=sys.stderr)
        return set()


def read_current_sources(pyproject_path: Path) -> Dict[str, dict]:
    """Read the current [tool.uv.sources] section from a pyproject.toml file."""
    if not pyproject_path.exists():
        return {}
    
    try:
        with open(pyproject_path, "rb") as f:
            data = tomllib.load(f)
        return data.get("tool", {}).get("uv", {}).get("sources", {})
    except Exception as e:
        print(f"Error reading sources from {pyproject_path}: {e}", file=sys.stderr)
        return {}


def format_source_line(dep_name: str, spec: dict) -> str:
    """Serialize one [tool.uv.sources] entry."""
    parts = []
    for key, value in spec.items():
        if isinstance(value, bool):
            parts.append(f"{key} = {'true' if value else 'false'}")
        elif key == "rev":
            parts.append(f"{key} = '{value}'")
        else:
            parts.append(f'{key} = "{value}"')
    return f"{dep_name} = {{ {', '.join(parts)} }}"


def infer_git_source_from_path(project_path: Path, dep_name: str, path_value: str) -> Optional[dict]:
    """Infer a git source spec from a local dependency path."""
    abs_path = resolve_dependency_path(project_path, path_value)
    if not abs_path.exists():
        return None

    info = read_git_repo_info(abs_path)
    if not info:
        print(
            f"Warning: Could not read git info for {dep_name} at {abs_path}",
            file=sys.stderr,
        )
        return None

    source: Dict[str, str] = {"git": info["remote_url"]}
    rev = info["branch"] or info["commit"]
    if rev:
        source["rev"] = rev
    return source


def get_github_username_from_origin(repo_path: Path) -> Optional[str]:
    """Extract GitHub username from the repo's origin URL (e.g. https://github.com/CommanderPho/emotiv-lsl.git -> CommanderPho)."""
    url = get_git_remote_url(repo_path)
    if not url or "github.com" not in url:
        return None
    match = re.search(r"github\.com[/:]([^/]+)", url)
    return match.group(1) if match else None


def resolve_github_username(project_path: Path, config_override: Optional[str] = None) -> Optional[str]:
    """Resolve the GitHub username to use for cloning missing dependencies.

    Priority chain (highest to lowest):
    1. config_override — explicit value from .uv-deps-switcher.toml
    2. git remote origin URL of project_path — e.g. https://github.com/CommanderPho/repo.git → CommanderPho
    3. git config --global github.user — common GitHub CLI / git convention
    4. Environment variables: GITHUB_USERNAME, GH_USER, GITHUB_USER
    """
    if config_override and config_override.strip():
        return config_override.strip()
    origin_username = get_github_username_from_origin(project_path)
    if origin_username:
        return origin_username
    git_config_username = get_github_username_from_git_config()
    if git_config_username:
        return git_config_username
    return get_github_username_from_env()


def filter_sources_by_dependencies(sources: Dict[str, dict], dependencies: Set[str]) -> Dict[str, dict]:
    """Filter sources dict to only include entries that match project dependencies."""
    filtered = {}
    for key, value in sources.items():
        if key in dependencies:
            filtered[key] = value
    return filtered


def render_template(
    template_name: str,
    include_deps: Set[str],
    project_path: Optional[Path] = None,
    path_prefix_override: Optional[str] = None,
    substitute_path_prefix: bool = True,
) -> str:
    """Render a Jinja2 template with the given dependencies to include."""
    env = get_jinja_env()
    template = env.get_template(template_name)
    render_kwargs: Dict[str, object] = {"include_deps": include_deps}
    if substitute_path_prefix:
        path_prefix = get_active_dev_path_prefix(project_path, override=path_prefix_override)
        render_kwargs["ACTIVE_DEV_PATH_PREFIX"] = path_prefix
    return template.render(**render_kwargs)


def generate_dev_template(include_deps: Set[str], project_path: Optional[Path] = None) -> str:
    """Generate dev template fragment using Jinja2 template."""
    return render_template("pyproject_template_dev.toml_fragment.j2", include_deps, project_path)


def generate_external_template(include_deps: Set[str], project_path: Optional[Path] = None) -> str:
    """Generate external template fragment using Jinja2 template."""
    return render_template(
        "pyproject_template_external.toml_fragment.j2",
        include_deps,
        project_path,
        substitute_path_prefix=False,
    )


def generate_release_template(
    include_deps: Set[str],
    project_path: Optional[Path] = None,
    sources: Optional[Dict[str, dict]] = None,
) -> str:
    """Generate release template fragment using Jinja2 template or inferred git sources."""
    if sources is None or project_path is None:
        return render_template("pyproject_template_release.toml_fragment.j2", include_deps, project_path)

    lines = ["[tool.uv.sources]"]
    for dep in sorted(include_deps):
        spec: Optional[dict] = None
        source_config = sources.get(dep)
        if isinstance(source_config, dict):
            if "path" in source_config:
                spec = infer_git_source_from_path(project_path, dep, source_config["path"])
            elif "git" in source_config:
                spec = {"git": source_config["git"]}
                rev = source_config.get("rev")
                if isinstance(rev, str):
                    spec["rev"] = rev

        if spec is None:
            static_fragment = render_template(
                "pyproject_template_release.toml_fragment.j2",
                {dep},
                project_path,
            )
            for line in static_fragment.strip().split("\n"):
                stripped = line.strip()
                if stripped and not stripped.startswith("["):
                    lines.append(line)
        else:
            lines.append(format_source_line(dep, spec))

    return "\n".join(lines) + "\n"


def generate_workspace_template(include_deps: Set[str], project_path: Optional[Path] = None) -> str:
    """Generate workspace template fragment using Jinja2 template."""
    return render_template("pyproject_template_workspace.toml_fragment.j2", include_deps, project_path)


def generate_workspace_fragment_from_templates(project_path: Path, path_prefix_override: Optional[str] = None) -> Optional[str]:
    """Generate a workspace fragment from existing dev and release fragments.

    For each dep that has a local path in the dev fragment, emits `dep = { workspace = true }`.
    All other entries (git-pinned tools/libs) are preserved unchanged from the release fragment.
    Returns the fragment string, or None if dev/release fragments are missing or empty.
    """
    dev_content = read_template(project_path, "dev", path_prefix_override=path_prefix_override)
    release_content = read_template(project_path, "release", path_prefix_override=path_prefix_override)
    if not dev_content or not release_content:
        return None

    workspace_keys = set(extract_dev_paths(dev_content).keys())
    if not workspace_keys:
        return None

    release_lines = release_content.strip().split("\n")
    emitted_workspace_keys: Set[str] = set()
    output_lines: List[str] = []

    for line in release_lines:
        key = extract_source_key(line)
        if key and key in workspace_keys:
            output_lines.append(f"{key} = {{ workspace = true }}")
            emitted_workspace_keys.add(key)
        else:
            output_lines.append(line)

    for key in workspace_keys - emitted_workspace_keys:
        output_lines.append(f"{key} = {{ workspace = true }}")

    return "\n".join(output_lines) + "\n"


def deploy_templates(project_path: Path, dry_run: bool = False, force: bool = False) -> bool:
    """Deploy template fragments to a project based on its current dependencies and sources."""
    pyproject_path = project_path / "pyproject.toml"
    
    if not pyproject_path.exists():
        print(f"Error: {pyproject_path} does not exist", file=sys.stderr)
        return False
    
    # Read current sources and dependencies
    sources = read_current_sources(pyproject_path)
    dependencies = read_project_dependencies(pyproject_path)
    
    # Determine which dependencies to include in templates
    # Use sources keys if available, otherwise use project dependencies
    if sources:
        # Filter to only include source keys that are also in dependencies
        include_deps = set(sources.keys())
        if dependencies:
            include_deps = include_deps & dependencies
    elif dependencies:
        include_deps = dependencies
    else:
        print("Error: No [tool.uv.sources] or [project.dependencies] found in pyproject.toml", file=sys.stderr)
        return False
    
    if not include_deps:
        print("Warning: No matching dependencies found. Using all sources.", file=sys.stderr)
        include_deps = set(sources.keys()) if sources else dependencies

    include_deps = expand_include_deps(include_deps)

    # Generate templates using Jinja2
    dev_template = generate_dev_template(include_deps, project_path)
    external_template = generate_external_template(include_deps, project_path)
    release_template = generate_release_template(include_deps, project_path, sources=sources)
    workspace_template = generate_workspace_template(include_deps, project_path)

    # Show what will be created
    print(f"Deploying templates to {project_path.name}...")
    print(f"  Dependencies to include: {', '.join(sorted(include_deps))}")

    templating_dir = project_path / "templating"
    fragment_plan = [
        (templating_dir / "pyproject_template_dev.toml_fragment", dev_template),
        (templating_dir / "pyproject_template_external.toml_fragment", external_template),
        (templating_dir / "pyproject_template_release.toml_fragment", release_template),
        (templating_dir / "pyproject_template_workspace.toml_fragment", workspace_template),
    ]

    def _fragment_action(path: Path) -> str:
        if is_valid_template_file(path):
            return "overwrite" if force else "skip"
        return "create"

    if dry_run:
        print("\n[DRY RUN]")
        for path, content in fragment_plan:
            action = _fragment_action(path)
            rel_path = path.relative_to(project_path)
            if action == "skip":
                print(f"  Would skip {rel_path} (already valid)")
            elif action == "overwrite":
                print(f"  Would overwrite {rel_path}")
            else:
                print(f"  Would create {rel_path}")
        print("\nDev template content:")
        print(dev_template)
        print("External template content:")
        print(external_template)
        print("Release template content:")
        print(release_template)
        print("Workspace template content:")
        print(workspace_template)
        return True

    # Create templating directory if it doesn't exist
    templating_dir.mkdir(parents=True, exist_ok=True)

    skipped_count = 0
    try:
        for path, content in fragment_plan:
            action = _fragment_action(path)
            if action == "skip":
                print(f"  Skipped {path} (existing valid template)")
                skipped_count += 1
                continue
            path.write_text(content, encoding="utf-8")
            if action == "overwrite":
                print(f"  Overwrote {path}")
            else:
                print(f"  Created {path}")
        if skipped_count:
            print("Hint: Re-run with --force to overwrite existing valid templates.", file=sys.stderr)
        return True
    except Exception as e:
        print(f"Error writing templates: {e}", file=sys.stderr)
        return False


def ensure_workspace_fragment(repo_path: Path, dry_run: bool = False, path_prefix_override: Optional[str] = None) -> Optional[str]:
    """Ensure a workspace fragment exists for repo_path, generating it from dev+release if needed.

    Returns the fragment content string if available (either pre-existing or freshly generated),
    or None if it could not be produced.
    """
    workspace_file = repo_path / "templating" / "pyproject_template_workspace.toml_fragment"
    if workspace_file.exists():
        return read_template(repo_path, "workspace", path_prefix_override=path_prefix_override)

    content = generate_workspace_fragment_from_templates(repo_path, path_prefix_override=path_prefix_override)
    if content is None:
        return None

    if dry_run:
        print(f"  [DRY RUN] Would generate workspace fragment at {workspace_file}")
        return content

    templating_dir = repo_path / "templating"
    templating_dir.mkdir(parents=True, exist_ok=True)
    workspace_file.write_text(content, encoding="utf-8")
    print(f"  Generated workspace fragment: {workspace_file}")
    return content


def read_mode_template(
    repo_path: Path,
    mode: str,
    *,
    dry_run: bool = False,
    path_prefix_override: Optional[str] = None,
    auto_deploy: bool = False,
) -> Optional[str]:
    """Read the template for *mode*, optionally deploying templates first."""
    if mode == "workspace":
        content = ensure_workspace_fragment(
            repo_path, dry_run=dry_run, path_prefix_override=path_prefix_override
        )
    else:
        content = read_template(repo_path, mode, path_prefix_override=path_prefix_override)

    if content is not None or not auto_deploy:
        return content

    pyproject_path = repo_path / "pyproject.toml"
    if not pyproject_path.exists():
        return None

    print(f"  Deploying templates to {repo_path.name} (required for {mode} mode)...")
    if not deploy_templates(repo_path, dry_run=dry_run):
        if mode not in BUILTIN_MODES:
            print(
                f"  Warning: Could not deploy templates for custom mode '{mode}' on {repo_path.name}",
                file=sys.stderr,
            )
        return None

    if mode == "workspace":
        return ensure_workspace_fragment(
            repo_path, dry_run=dry_run, path_prefix_override=path_prefix_override
        )
    return read_template(repo_path, mode, path_prefix_override=path_prefix_override)


def collect_local_dependency_paths(
    repo_path: Path,
    template_content: str,
    *,
    dry_run: bool = False,
) -> List[Path]:
    """Return local dependency repo paths referenced by a dev-like template."""
    dep_paths: List[Path] = []
    for _dep_name, rel_path in extract_dev_paths(template_content).items():
        abs_path = resolve_dependency_path(repo_path, rel_path)
        if dry_run:
            dep_paths.append(abs_path)
        elif abs_path.exists() and (abs_path / "pyproject.toml").exists():
            dep_paths.append(abs_path)
    return dep_paths


def switch_single_repo(
    repo_path: Path,
    mode: str,
    *,
    dry_run: bool = False,
    auto_yes: bool = False,
    no_clone: bool = False,
    path_prefix_override: Optional[str] = None,
    replace_repos: bool = False,
    cleanup_external: bool = False,
    auto_deploy: bool = False,
) -> Tuple[bool, List[Path]]:
    """Switch one repo to *mode*. Returns (success, local_dependency_paths)."""
    repo_name = repo_path.name
    print(f"Processing {repo_name}...")

    template_content = read_mode_template(
        repo_path,
        mode,
        dry_run=dry_run,
        path_prefix_override=path_prefix_override,
        auto_deploy=auto_deploy,
    )

    if template_content is None:
        print(f"  Error: Could not read template for {repo_name}", file=sys.stderr)
        return False, []

    pyproject_path = repo_path / "pyproject.toml"
    if not pyproject_path.exists():
        print(f"  Warning: {pyproject_path} does not exist, skipping", file=sys.stderr)
        return False, []

    dev_like = is_dev_like_mode(mode, repo_path, path_prefix_override=path_prefix_override)

    if dev_like:
        release_template = read_template(repo_path, "release", path_prefix_override=path_prefix_override)
        if release_template:
            default_username = get_default_github_username()
            deps_ready = check_and_clone_missing_deps(
                repo_path,
                template_content,
                release_template,
                dry_run=dry_run,
                auto_yes=auto_yes,
                no_clone=no_clone,
                default_github_username=default_username,
                replace_repos=replace_repos,
            )
            if not deps_ready:
                print(f"  Error: Failed to clone dependencies for {repo_name}", file=sys.stderr)
                return False, []

    if not update_pyproject_sources(pyproject_path, template_content, dry_run=dry_run):
        print(f"  Error: Failed to update {repo_name}", file=sys.stderr)
        return False, []

    if not dry_run:
        print(f"  Updated {repo_name} to {mode} mode")

    if cleanup_external and mode != "external":
        external_template = read_template(repo_path, "external", path_prefix_override=path_prefix_override)
        if external_template:
            for _dep_name, rel_path in extract_dev_paths(external_template).items():
                abs_path = resolve_dependency_path(repo_path, rel_path)
                if abs_path.exists() and abs_path.is_dir():
                    if dry_run:
                        print(f"  [DRY RUN] Would remove {abs_path}")
                    else:
                        shutil.rmtree(abs_path)
                        print(f"  Removed {abs_path}")

    local_dep_paths: List[Path] = []
    if dev_like:
        local_dep_paths = collect_local_dependency_paths(
            repo_path, template_content, dry_run=dry_run
        )

    return True, local_dep_paths


def switch_repos(
    repos: List[Path],
    mode: str,
    dry_run: bool = False,
    auto_yes: bool = False,
    no_clone: bool = False,
    path_prefix_override: Optional[str] = None,
    replace_repos: bool = False,
    cleanup_external: bool = False,
    no_recursive: bool = False,
) -> int:
    """Switch dependencies for a list of repos, recursively for dev-like modes."""
    fail_count = 0
    recursive = not no_recursive and any(
        is_dev_like_mode(mode, repo, path_prefix_override=path_prefix_override)
        for repo in repos
    )

    visited: Set[Path] = set()
    worklist: List[Tuple[Path, Optional[str], bool]] = [
        (repo, path_prefix_override, False) for repo in repos
    ]

    while worklist:
        repo_path, prefix, is_nested = worklist.pop(0)
        repo_key = repo_path.resolve()
        if repo_key in visited:
            continue
        visited.add(repo_key)

        ok, local_dep_paths = switch_single_repo(
            repo_path,
            mode,
            dry_run=dry_run,
            auto_yes=auto_yes,
            no_clone=no_clone,
            path_prefix_override=prefix,
            replace_repos=replace_repos,
            cleanup_external=cleanup_external,
            auto_deploy=is_nested,
        )
        if not ok:
            fail_count += 1
            continue

        if not recursive:
            continue

        for dep_path in local_dep_paths:
            dep_key = dep_path.resolve()
            if dep_key in visited:
                continue
            if mode == "external":
                nested_prefix = dep_path.parent.resolve().as_posix()
            else:
                nested_prefix = prefix
            worklist.append((dep_path, nested_prefix, True))

    return fail_count


def main():
    """Main CLI entry point."""
    # Handle list-groups command separately
    if len(sys.argv) > 1 and sys.argv[1] == "list-groups":
        groups = load_config()
        list_groups(groups)
        return 0

    # Handle list-modes command: show built-in + any custom modes for cwd
    if len(sys.argv) > 1 and sys.argv[1] == "list-modes":
        cwd = Path.cwd()
        builtin = sorted(BUILTIN_MODES)
        custom = discover_custom_modes(cwd)
        print("Built-in modes: " + ", ".join(builtin))
        if custom:
            print("Custom modes (from templating/ folder): " + ", ".join(custom))
        else:
            print("Custom modes: (none found in templating/ folder)")
        return 0

    # Handle deploy-templates command
    deploy_template_subcommands = {"deploy-templates"}
    is_deploy_template_subcommand = len(sys.argv) > 1 and sys.argv[1] in deploy_template_subcommands
    is_deploy_template_flag = len(sys.argv) > 1 and sys.argv[1] == "--deploy-templates"
    if is_deploy_template_subcommand or is_deploy_template_flag:
        if is_deploy_template_flag and len(sys.argv) > 2:
            print("Error: --deploy-templates does not accept additional arguments", file=sys.stderr)
            return 1

        deploy_prog = "uv-deps-switcher --deploy-templates" if is_deploy_template_flag else f"uv-deps-switcher {sys.argv[1]}"
        deploy_parser = argparse.ArgumentParser(prog=deploy_prog, description="Deploy template fragments to current project based on its dependencies")
        deploy_parser.add_argument("--dry-run", action="store_true", help="Show what would be created without making changes")
        deploy_parser.add_argument("-y", "--yes", "--force", action="store_true", dest="yes", help="Skip confirmation prompts (auto-confirm all actions)")
        deploy_args = deploy_parser.parse_args([] if is_deploy_template_flag else sys.argv[2:])
        
        cwd = Path.cwd()
        pyproject_path = cwd / "pyproject.toml"
        
        if not pyproject_path.exists():
            print("Error: No pyproject.toml found in current directory", file=sys.stderr)
            return 1
        
        if deploy_templates(cwd, dry_run=deploy_args.dry_run, force=deploy_args.yes):
            if not deploy_args.dry_run:
                print("\nSuccessfully deployed templates!")
            return 0
        return 1

    # Handle fetch command: clone missing local dependency checkouts without switching modes
    if len(sys.argv) > 1 and sys.argv[1] == "fetch":
        fetch_parser = argparse.ArgumentParser(
            prog="uv-deps-switcher fetch",
            description=(
                "Clone missing local dependency checkouts from git remotes found in templates. "
                "Does not modify pyproject.toml."
            ),
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="""
Examples:
  uv-deps-switcher fetch
  uv-deps-switcher fetch dev
  uv-deps-switcher fetch external --checkout-dest ./EXTERNAL
  uv-deps-switcher fetch --dry-run
  uv-deps-switcher fetch --yes
  uv-deps-switcher fetch --no-recursive
  uv-deps-switcher fetch --group main
  uv-deps-switcher fetch --all
  uv-deps-switcher fetch --repo pyPhoTimeline
            """,
        )
        fetch_parser.add_argument(
            "mode",
            nargs="?",
            help=(
                "Optional mode whose template path entries are unioned with "
                "pyproject.toml local path sources (e.g. dev, external, or a custom mode)"
            ),
        )
        fetch_parser.add_argument("--group", help="Fetch missing checkouts for all repos in a defined group")
        fetch_parser.add_argument("--all", action="store_true", help="Fetch missing checkouts for all detected repos")
        fetch_parser.add_argument("--repo", help="Fetch missing checkouts for a single repo by name")
        fetch_parser.add_argument("--workspace-root", type=Path, help="Explicit workspace root path")
        fetch_parser.add_argument(
            "-y", "--yes", "--force",
            action="store_true",
            dest="yes",
            help="Skip confirmation prompts (auto-confirm all actions)",
        )
        fetch_parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be cloned without making changes",
        )
        fetch_parser.add_argument(
            "--checkout-dest",
            metavar="PATH",
            help=(
                "Override ACTIVE_DEV_PATH_PREFIX for this run (e.g. ./EXTERNAL). "
                "Sets the base directory for local dependency paths and clone targets."
            ),
        )
        fetch_parser.add_argument(
            "--no-recursive",
            action="store_true",
            help="Do not recursively fetch missing checkouts of cloned dependency repos",
        )
        fetch_args = fetch_parser.parse_args(sys.argv[2:])

        repos_to_fetch: List[Path] = []
        if not fetch_args.all and not fetch_args.group and not fetch_args.repo:
            cwd = Path.cwd()
            if (cwd / "pyproject.toml").exists():
                repos_to_fetch = [cwd]
            else:
                print(
                    "Error: Must specify --group, --all, or --repo, or run from a project folder with pyproject.toml",
                    file=sys.stderr,
                )
                return 1
        else:
            if fetch_args.workspace_root:
                workspace_root = fetch_args.workspace_root.resolve()
            else:
                workspace_root = find_workspace_root(Path.cwd())
                if workspace_root is None:
                    print("Error: Could not detect workspace root. Use --workspace-root to specify it.", file=sys.stderr)
                    return 1

            all_projects = find_projects_with_pyproject(workspace_root)
            if not all_projects:
                print(f"No projects with pyproject.toml found in {workspace_root}", file=sys.stderr)
                return 1

            if fetch_args.all:
                repos_to_fetch = all_projects
            elif fetch_args.group:
                groups = load_config()
                group_repos = get_group_repos(groups, fetch_args.group)
                if group_repos is None:
                    print(f"Error: Group '{fetch_args.group}' not found in configuration", file=sys.stderr)
                    print("Available groups:", file=sys.stderr)
                    list_groups(groups)
                    return 1

                for project_path in all_projects:
                    if project_path.name in group_repos:
                        repos_to_fetch.append(project_path)

                found_repos = {p.name for p in repos_to_fetch}
                missing_repos = set(group_repos) - found_repos
                if missing_repos:
                    print(
                        f"Warning: Some repos in group '{fetch_args.group}' were not found: {', '.join(missing_repos)}",
                        file=sys.stderr,
                    )
            elif fetch_args.repo:
                for project_path in all_projects:
                    if project_path.name == fetch_args.repo:
                        repos_to_fetch.append(project_path)
                        break
                if not repos_to_fetch:
                    print(f"Error: Repo '{fetch_args.repo}' not found", file=sys.stderr)
                    return 1

        if not repos_to_fetch:
            print("No repos to fetch", file=sys.stderr)
            return 1

        if fetch_args.mode == "external":
            prefix = get_active_dev_path_prefix(
                repos_to_fetch[0],
                override=fetch_args.checkout_dest,
                auto_detect_absolute=True,
            )
            if not prefix:
                print(
                    "Error: fetch external requires --checkout-dest or ACTIVE_DEV_PATH_PREFIX",
                    file=sys.stderr,
                )
                return 1

        mode_label = f" using {fetch_args.mode} template paths" if fetch_args.mode else ""
        print(f"Fetching missing local dependency checkouts for {len(repos_to_fetch)} repo(s){mode_label}:")
        for repo_path in repos_to_fetch:
            print(f"  - {repo_path.name}")

        if fetch_args.dry_run:
            print("\n[DRY RUN MODE - No changes will be made]\n")
        elif not fetch_args.yes:
            response = input("\nProceed? [y/N]: ")
            if response.lower() not in ["y", "yes"]:
                print("Cancelled")
                return 0

        print()
        fail_count = fetch_repos(
            repos_to_fetch,
            mode=fetch_args.mode,
            dry_run=fetch_args.dry_run,
            auto_yes=True,
            path_prefix_override=fetch_args.checkout_dest,
            no_recursive=fetch_args.no_recursive,
        )

        if fail_count > 0:
            return 1

        if not fetch_args.dry_run:
            print(f"\nSuccessfully fetched missing checkouts for {len(repos_to_fetch)} repo(s)")

        return 0
    
    # Collect custom modes from cwd so we can show them in help text.
    _cwd_for_modes = Path.cwd()
    _custom_modes = discover_custom_modes(_cwd_for_modes)
    _all_mode_names = sorted(BUILTIN_MODES) + _custom_modes

    parser = argparse.ArgumentParser(
        description="Switch UV dependency sources between dev and release configurations",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  uv-deps-switcher dev                              # Switch current project (if valid)
  uv-deps-switcher release                          # Switch current project to release mode
  uv-deps-switcher workspace                        # Switch current project to workspace mode (monorepo)
  uv-deps-switcher kdiba                            # Switch using a custom mode template
  uv-deps-switcher dev --group main                 # Switch all repos in a group
  uv-deps-switcher release --group main
  uv-deps-switcher workspace --all                  # Switch all repos to workspace mode
  uv-deps-switcher dev --all                        # Switch all detected repos
  uv-deps-switcher dev --repo PhoLogToLabStreamingLayer
  uv-deps-switcher external --checkout-dest ./EXTERNAL
  uv-deps-switcher external --checkout-dest ./EXTERNAL --replace-repos
  uv-deps-switcher list-groups
  uv-deps-switcher list-modes                       # List built-in and custom modes
  uv-deps-switcher deploy-templates                 # Deploy templates to current project
  uv-deps-switcher --deploy-templates               # Deploy templates to current project
  uv-deps-switcher fetch                            # Clone missing local path dependency checkouts
  uv-deps-switcher fetch external --checkout-dest ./EXTERNAL
        """
    )

    _mode_help = (
        "Mode to switch to: dev (local editable paths), release (git URLs), "
        "workspace (uv monorepo, { workspace = true }), or any custom mode "
        "defined by a pyproject_template_<name>.toml_fragment file in the "
        "project's templating/ folder (e.g. 'kdiba' for "
        "pyproject_template_kdiba.toml_fragment). "
        + (f"Custom modes detected in cwd: {', '.join(_custom_modes)}." if _custom_modes else "No custom modes detected in cwd.")
    )
    parser.add_argument(
        "mode",
        help=_mode_help,
    )
    parser.add_argument(
        "--group",
        help="Switch all repos in a defined group"
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Switch all detected repos (ignores groups)"
    )
    parser.add_argument(
        "--repo",
        help="Switch a single repo by name"
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        help="Explicit workspace root path"
    )
    parser.add_argument(
        "-y", "--yes", "--force",
        action="store_true",
        dest="yes",
        help="Skip confirmation prompts (auto-confirm all actions)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be changed without making changes"
    )
    parser.add_argument(
        "--no-clone",
        action="store_true",
        help="Skip prompts to clone missing dependencies (dev mode only)"
    )
    parser.add_argument(
        "--replace-repos",
        action="store_true",
        help=(
            "Remove and re-clone local dependency checkouts listed in the mode template "
            "(dev-like modes only). Uses git URLs from the release template."
        )
    )
    parser.add_argument(
        "--cleanup-external",
        action="store_true",
        help="Remove external checkouts when switching away from external mode"
    )
    parser.add_argument(
        "--checkout-dest",
        metavar="PATH",
        help=(
            "Override ACTIVE_DEV_PATH_PREFIX for this run (e.g. ./EXTERNAL). "
            "Sets the base directory for local dependency paths and clone targets."
        )
    )
    parser.add_argument(
        "--no-recursive",
        action="store_true",
        help=(
            "Do not recursively switch cloned dependency repos to the same mode "
            "(dev-like modes only)"
        ),
    )
    
    args = parser.parse_args()

    if args.replace_repos and args.no_clone:
        print("Error: --replace-repos cannot be used with --no-clone", file=sys.stderr)
        return 1

    # Validate mode: must be a built-in or a custom mode discoverable from each
    # project.  We do a pre-flight check against cwd and the known built-ins;
    # per-project validation happens naturally when read_template returns None.
    if args.mode not in BUILTIN_MODES and args.mode not in _custom_modes:
        # Allow it if there's no project-level templating dir yet (workspace
        # mode, --all, --group flows will validate per-project), but warn when
        # it looks clearly wrong (not matching the filename convention).
        import re as _re
        if not _re.match(r'^[a-zA-Z0-9_\-]+$', args.mode):
            print(f"Error: '{args.mode}' is not a valid mode name.", file=sys.stderr)
            print(f"Built-in modes: {', '.join(sorted(BUILTIN_MODES))}", file=sys.stderr)
            if _custom_modes:
                print(f"Custom modes (cwd): {', '.join(_custom_modes)}", file=sys.stderr)
            return 1

    # Determine which repos to switch
    repos_to_switch = []

    # Check if running in local project mode (no flags, current dir is valid project)
    if not args.all and not args.group and not args.repo:
        cwd = Path.cwd()
        if is_valid_project(cwd):
            repos_to_switch = [cwd]
        else:
            pyproject_path = cwd / "pyproject.toml"
            if not pyproject_path.exists():
                print("Error: Must specify --group, --all, or --repo, or run from within a valid project folder", file=sys.stderr)
                print("Hint: cd to a UV project (with pyproject.toml) and run `uv-deps-switcher deploy-templates` to set up.", file=sys.stderr)
                return 1
            print("Error: Must specify --group, --all, or --repo, or run from within a valid project folder", file=sys.stderr)
            should_deploy = args.yes
            if not should_deploy:
                deploy_prompt = f"Deploy templates to {cwd.name}"
                if args.dry_run:
                    deploy_prompt += " (dry run)"
                response = input(f"{deploy_prompt}? [y/N]: ")
                should_deploy = response.lower() in ["y", "yes"]
            if should_deploy:
                if deploy_templates(cwd, dry_run=args.dry_run, force=args.yes):
                    if args.dry_run:
                        print("Hint: Re-run without --dry-run to create templates, then run your switch command again.", file=sys.stderr)
                        return 1
                    if is_valid_project(cwd):
                        repos_to_switch = [cwd]
                    else:
                        return 1
                else:
                    return 1
            else:
                print("Hint: Run `uv-deps-switcher deploy-templates` to create the required templating/ files.", file=sys.stderr)
                return 1
    else:
        # Need workspace root for --all, --group, or --repo modes
        if args.workspace_root:
            workspace_root = Path(args.workspace_root).resolve()
        else:
            workspace_root = find_workspace_root(Path.cwd())
            if workspace_root is None:
                print("Error: Could not detect workspace root. Use --workspace-root to specify it.", file=sys.stderr)
                return 1
        
        # Find all projects with templating
        all_projects = find_projects_with_templating(workspace_root)
        
        if not all_projects:
            print(f"No projects with templating folders found in {workspace_root}", file=sys.stderr)
            return 1
        
        if args.all:
            repos_to_switch = all_projects
        elif args.group:
            groups = load_config()
            group_repos = get_group_repos(groups, args.group)
            if group_repos is None:
                print(f"Error: Group '{args.group}' not found in configuration", file=sys.stderr)
                print("Available groups:", file=sys.stderr)
                list_groups(groups)
                return 1
            
            # Match group repo names to project paths
            for project_path in all_projects:
                if project_path.name in group_repos:
                    repos_to_switch.append(project_path)
            
            # Check for missing repos
            found_repos = {p.name for p in repos_to_switch}
            missing_repos = set(group_repos) - found_repos
            if missing_repos:
                print(f"Warning: Some repos in group '{args.group}' were not found: {', '.join(missing_repos)}", file=sys.stderr)
        elif args.repo:
            for project_path in all_projects:
                if project_path.name == args.repo:
                    repos_to_switch.append(project_path)
                    break
            if not repos_to_switch:
                print(f"Error: Repo '{args.repo}' not found", file=sys.stderr)
                return 1
    
    if not repos_to_switch:
        print("No repos to switch", file=sys.stderr)
        return 1
    
    # Show what will be changed
    print(f"Switching {len(repos_to_switch)} repo(s) to {args.mode} mode:")
    for repo_path in repos_to_switch:
        print(f"  - {repo_path.name}")
    
    if args.dry_run:
        print("\n[DRY RUN MODE - No changes will be made]\n")
    elif not args.yes:
        response = input("\nProceed? [y/N]: ")
        if response.lower() not in ["y", "yes"]:
            print("Cancelled")
            return 0
    
    # Perform the switch
    print()
    fail_count = switch_repos(
        repos_to_switch,
        args.mode,
        dry_run=args.dry_run,
        auto_yes=args.yes,
        no_clone=args.no_clone,
        path_prefix_override=args.checkout_dest,
        replace_repos=args.replace_repos,
        cleanup_external=args.cleanup_external,
        no_recursive=args.no_recursive,
    )
    
    if fail_count > 0:
        return 1
    
    if not args.dry_run:
        print(f"\nSuccessfully switched {len(repos_to_switch)} repo(s) to {args.mode} mode")
    
    return 0


if __name__ == "__main__":
    sys.exit(main())
