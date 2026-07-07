"""Cross-platform git repository inspection utilities."""

import re
import subprocess
from pathlib import Path
from typing import Optional


def normalize_git_remote_url(url: str) -> str:
    """Normalize git remote URLs to HTTPS where possible."""
    if url.startswith("git@"):
        return re.sub(r"^git@([^:]+):", r"https://\1/", url)
    return url


def _run_git(repo_path: Path, *args: str) -> Optional[str]:
    """Run a git command in *repo_path* and return stripped stdout, or None on failure."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            return result.stdout.strip()
        return None
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


def is_git_repository(repo_path: Path) -> bool:
    """Return True when *repo_path* is inside a git work tree."""
    if not repo_path.exists() or not repo_path.is_dir():
        return False
    value = _run_git(repo_path, "rev-parse", "--is-inside-work-tree")
    return value == "true"


def get_git_remote_url(repo_path: Path, remote_name: str = "origin") -> Optional[str]:
    """Get a git remote URL from a local repository path."""
    if not is_git_repository(repo_path):
        return None
    url = _run_git(repo_path, "remote", "get-url", remote_name)
    if not url:
        return None
    return normalize_git_remote_url(url)


def read_git_repo_info(repo_path: Path, remote_name: str = "origin") -> Optional[dict]:
    """Read git remote and branch information from an existing filesystem folder.

    Returns a dict with keys ``remote_name``, ``remote_url``, ``branch``, and
    ``commit``, or None when the path is not a git repository.
    """
    if not is_git_repository(repo_path):
        return None

    remote_url = get_git_remote_url(repo_path, remote_name=remote_name)
    if not remote_url:
        return None

    branch_ref = _run_git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")
    branch = None if not branch_ref or branch_ref == "HEAD" else branch_ref

    commit = _run_git(repo_path, "rev-parse", "HEAD")
    if not commit:
        return None

    return {
        "remote_name": remote_name,
        "remote_url": remote_url,
        "branch": branch,
        "commit": commit,
    }
