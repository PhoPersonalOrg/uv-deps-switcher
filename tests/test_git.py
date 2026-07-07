import subprocess
import tempfile
import unittest
from pathlib import Path

from uv_deps_switcher.git import (
    get_git_remote_url,
    normalize_git_remote_url,
    read_git_repo_info,
)


def _run_git(cwd: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr or result.stdout)


def _init_test_repo(repo_path: Path, remote_url: str, branch: str) -> None:
    repo_path.mkdir(parents=True, exist_ok=True)
    _run_git(repo_path, "init")
    _run_git(repo_path, "config", "user.email", "test@example.com")
    _run_git(repo_path, "config", "user.name", "Test User")
    _run_git(repo_path, "remote", "add", "origin", remote_url)
    (repo_path / "README.md").write_text("test\n", encoding="utf-8")
    _run_git(repo_path, "add", "README.md")
    _run_git(repo_path, "commit", "-m", "initial commit")
    _run_git(repo_path, "branch", "-M", branch)


class GitModuleTests(unittest.TestCase):
    def test_read_git_repo_info_nonexistent_path(self) -> None:
        self.assertIsNone(read_git_repo_info(Path("/nonexistent/path/to/repo")))

    def test_read_git_repo_info_not_git_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain_dir = Path(tmp) / "not-a-repo"
            plain_dir.mkdir()
            self.assertIsNone(read_git_repo_info(plain_dir))

    def test_normalize_git_remote_url_ssh(self) -> None:
        url = normalize_git_remote_url("git@github.com:CommanderPho/PhoPyLSLhelper.git")
        self.assertEqual(url, "https://github.com/CommanderPho/PhoPyLSLhelper.git")

    def test_get_git_remote_url_delegates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_path = Path(tmp) / "ExampleRepo"
            _init_test_repo(
                repo_path,
                "https://github.com/example/ExampleRepo.git",
                "main",
            )
            self.assertEqual(
                get_git_remote_url(repo_path),
                "https://github.com/example/ExampleRepo.git",
            )

    def test_read_git_repo_info_with_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_path = Path(tmp) / "PhoPyLSLhelper"
            remote_url = "https://github.com/example/PhoPyLSLhelper.git"
            _init_test_repo(repo_path, remote_url, "develop")

            info = read_git_repo_info(repo_path)

            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info["remote_name"], "origin")
            self.assertEqual(info["remote_url"], remote_url)
            self.assertEqual(info["branch"], "develop")
            self.assertTrue(info["commit"])
            self.assertRegex(info["commit"], r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
