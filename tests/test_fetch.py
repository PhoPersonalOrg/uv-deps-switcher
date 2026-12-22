import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_git import _init_test_repo, _run_git
from uv_deps_switcher.main import fetch_repos, read_current_sources


def _write_pyproject(
    project_path: Path,
    *,
    dependencies: list[str],
    sources: dict[str, dict] | None = None,
) -> None:
    lines = [
        "[project]",
        f'name = "{project_path.name.lower()}"',
        'version = "0.1.0"',
        "dependencies = [",
    ]
    for dep in dependencies:
        lines.append(f'    "{dep}",')
    lines.append("]")

    if sources is not None:
        lines.extend(["", "[tool.uv.sources]"])
        for name, spec in sources.items():
            parts = []
            for key, value in spec.items():
                if isinstance(value, bool):
                    parts.append(f"{key} = {'true' if value else 'false'}")
                elif key == "rev":
                    parts.append(f"{key} = '{value}'")
                else:
                    parts.append(f'{key} = "{value}"')
            lines.append(f"{name} = {{ {', '.join(parts)} }}")

    project_path.mkdir(parents=True, exist_ok=True)
    (project_path / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_fragment(project_path: Path, mode: str, lines: list[str]) -> None:
    templating = project_path / "templating"
    templating.mkdir(parents=True, exist_ok=True)
    (templating / f"pyproject_template_{mode}.toml_fragment").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )


def _git_url(repo_path: Path) -> str:
    return repo_path.resolve().as_posix()


def _commit_repo_files(repo_path: Path, files: dict[str, str], message: str) -> None:
    for relative_path, content in files.items():
        path = repo_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        _run_git(repo_path, "add", relative_path.replace("\\", "/"))
    _run_git(repo_path, "commit", "-m", message)


class FetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._original_prefix = os.environ.pop("ACTIVE_DEV_PATH_PREFIX", None)

    def tearDown(self) -> None:
        if self._original_prefix is not None:
            os.environ["ACTIVE_DEV_PATH_PREFIX"] = self._original_prefix
        else:
            os.environ.pop("ACTIVE_DEV_PATH_PREFIX", None)

    def test_fetch_clones_missing_pyproject_path_from_release_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remotes" / "HelperA"
            _init_test_repo(remote, "https://github.com/example/HelperA.git", "develop")
            _commit_repo_files(
                remote,
                {
                    "pyproject.toml": (
                        "[project]\nname = \"helper-a\"\nversion = \"0.1.0\"\ndependencies = []\n"
                    )
                },
                "add pyproject",
            )

            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"path": "../HelperA", "editable": True}},
            )
            _write_fragment(
                project,
                "release",
                [
                    "[tool.uv.sources]",
                    f'helper-a = {{ git = "{_git_url(remote)}", rev = \'develop\' }}',
                ],
            )
            original_pyproject = (project / "pyproject.toml").read_text(encoding="utf-8")

            fail_count = fetch_repos([project], auto_yes=True)

            self.assertEqual(fail_count, 0)
            cloned = root / "HelperA"
            self.assertTrue((cloned / "pyproject.toml").is_file())
            self.assertEqual(
                (project / "pyproject.toml").read_text(encoding="utf-8"),
                original_pyproject,
            )
            self.assertIn("path", read_current_sources(project / "pyproject.toml")["helper-a"])

    def test_fetch_dev_unions_pyproject_and_template_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper_remote = root / "remotes" / "HelperA"
            extra_remote = root / "remotes" / "ExtraDep"
            _init_test_repo(helper_remote, "https://github.com/example/HelperA.git", "develop")
            _init_test_repo(extra_remote, "https://github.com/example/ExtraDep.git", "develop")

            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a", "extra-dep"],
                sources={"extra-dep": {"path": "../ExtraDep", "editable": True}},
            )
            _write_fragment(
                project,
                "dev",
                [
                    "[tool.uv.sources]",
                    'helper-a = { path = "../HelperA", editable = true }',
                ],
            )
            _write_fragment(
                project,
                "release",
                [
                    "[tool.uv.sources]",
                    f'helper-a = {{ git = "{_git_url(helper_remote)}" }}',
                    f'extra-dep = {{ git = "{_git_url(extra_remote)}" }}',
                ],
            )

            fail_count = fetch_repos([project], auto_yes=True)
            self.assertEqual(fail_count, 0)
            self.assertTrue((root / "ExtraDep").is_dir())
            self.assertFalse((root / "HelperA").exists())

            fail_count = fetch_repos([project], mode="dev", auto_yes=True)
            self.assertEqual(fail_count, 0)
            self.assertTrue((root / "HelperA").is_dir())
            self.assertTrue((root / "ExtraDep").is_dir())

    def test_fetch_skips_existing_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remotes" / "HelperA"
            _init_test_repo(remote, "https://github.com/example/HelperA.git", "develop")

            existing = root / "HelperA"
            existing.mkdir()
            marker = existing / "keep-me.txt"
            marker.write_text("original\n", encoding="utf-8")

            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"path": "../HelperA", "editable": True}},
            )
            _write_fragment(
                project,
                "release",
                [
                    "[tool.uv.sources]",
                    f'helper-a = {{ git = "{_git_url(remote)}" }}',
                ],
            )

            fail_count = fetch_repos([project], auto_yes=True)

            self.assertEqual(fail_count, 0)
            self.assertEqual(marker.read_text(encoding="utf-8"), "original\n")
            self.assertFalse((existing / ".git").exists())

    def test_fetch_external_clones_into_checkout_dest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remotes" / "HelperA"
            _init_test_repo(remote, "https://github.com/example/HelperA.git", "develop")

            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"git": "https://github.com/example/HelperA.git"}},
            )
            _write_fragment(
                project,
                "external",
                [
                    "[tool.uv.sources]",
                    'helper-a = { path = "{ACTIVE_DEV_PATH_PREFIX}/HelperA", editable = true }',
                ],
            )
            _write_fragment(
                project,
                "release",
                [
                    "[tool.uv.sources]",
                    f'helper-a = {{ git = "{_git_url(remote)}" }}',
                ],
            )

            fail_count = fetch_repos(
                [project],
                mode="external",
                auto_yes=True,
                path_prefix_override="./EXTERNAL",
            )

            self.assertEqual(fail_count, 0)
            self.assertTrue((project / "EXTERNAL" / "HelperA").is_dir())
            self.assertIn("git", read_current_sources(project / "pyproject.toml")["helper-a"])

    def test_fetch_dry_run_does_not_clone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remotes" / "HelperA"
            _init_test_repo(remote, "https://github.com/example/HelperA.git", "develop")

            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"path": "../HelperA", "editable": True}},
            )
            _write_fragment(
                project,
                "release",
                [
                    "[tool.uv.sources]",
                    f'helper-a = {{ git = "{_git_url(remote)}" }}',
                ],
            )

            fail_count = fetch_repos([project], auto_yes=True, dry_run=True)

            self.assertEqual(fail_count, 0)
            self.assertFalse((root / "HelperA").exists())

    def test_recursive_fetch_clones_nested_missing_dep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper_b_remote = root / "remotes" / "HelperB"
            helper_a_remote = root / "remotes" / "HelperA"
            _init_test_repo(helper_b_remote, "https://github.com/example/HelperB.git", "develop")
            _init_test_repo(helper_a_remote, "https://github.com/example/HelperA.git", "develop")
            _commit_repo_files(
                helper_a_remote,
                {
                    "pyproject.toml": (
                        "[project]\n"
                        'name = "helper-a"\n'
                        'version = "0.1.0"\n'
                        'dependencies = ["helper-b"]\n'
                        "\n"
                        "[tool.uv.sources]\n"
                        'helper-b = { path = "../HelperB", editable = true }\n'
                    ),
                    "templating/pyproject_template_release.toml_fragment": (
                        "[tool.uv.sources]\n"
                        f'helper-b = {{ git = "{_git_url(helper_b_remote)}" }}\n'
                    ),
                },
                "add nested dependency metadata",
            )

            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"path": "../HelperA", "editable": True}},
            )
            _write_fragment(
                project,
                "release",
                [
                    "[tool.uv.sources]",
                    f'helper-a = {{ git = "{_git_url(helper_a_remote)}" }}',
                ],
            )

            fail_count = fetch_repos([project], auto_yes=True)

            self.assertEqual(fail_count, 0)
            self.assertTrue((root / "HelperA" / "pyproject.toml").is_file())
            self.assertTrue((root / "HelperB").is_dir())

    def test_no_recursive_leaves_nested_missing_dep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helper_b_remote = root / "remotes" / "HelperB"
            helper_a_remote = root / "remotes" / "HelperA"
            _init_test_repo(helper_b_remote, "https://github.com/example/HelperB.git", "develop")
            _init_test_repo(helper_a_remote, "https://github.com/example/HelperA.git", "develop")
            _commit_repo_files(
                helper_a_remote,
                {
                    "pyproject.toml": (
                        "[project]\n"
                        'name = "helper-a"\n'
                        'version = "0.1.0"\n'
                        'dependencies = ["helper-b"]\n'
                        "\n"
                        "[tool.uv.sources]\n"
                        'helper-b = { path = "../HelperB", editable = true }\n'
                    ),
                    "templating/pyproject_template_release.toml_fragment": (
                        "[tool.uv.sources]\n"
                        f'helper-b = {{ git = "{_git_url(helper_b_remote)}" }}\n'
                    ),
                },
                "add nested dependency metadata",
            )

            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"path": "../HelperA", "editable": True}},
            )
            _write_fragment(
                project,
                "release",
                [
                    "[tool.uv.sources]",
                    f'helper-a = {{ git = "{_git_url(helper_a_remote)}" }}',
                ],
            )

            fail_count = fetch_repos([project], auto_yes=True, no_recursive=True)

            self.assertEqual(fail_count, 0)
            self.assertTrue((root / "HelperA").is_dir())
            self.assertFalse((root / "HelperB").exists())

    def test_fetch_clones_into_empty_destination_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remotes" / "HelperA"
            _init_test_repo(remote, "https://github.com/example/HelperA.git", "develop")

            empty_dest = root / "HelperA"
            empty_dest.mkdir()

            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"path": "../HelperA", "editable": True}},
            )
            _write_fragment(
                project,
                "release",
                [
                    "[tool.uv.sources]",
                    f'helper-a = {{ git = "{_git_url(remote)}" }}',
                ],
            )

            fail_count = fetch_repos([project], auto_yes=True)

            self.assertEqual(fail_count, 0)
            self.assertTrue((empty_dest / ".git").exists())
            self.assertTrue((empty_dest / "README.md").is_file())

    def test_fetch_uses_pyproject_git_url_when_templates_lack_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "remotes" / "HelperA"
            _init_test_repo(remote, "https://github.com/example/HelperA.git", "develop")

            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"git": _git_url(remote), "rev": "develop"}},
            )
            _write_fragment(
                project,
                "dev",
                [
                    "[tool.uv.sources]",
                    'helper-a = { path = "../HelperA", editable = true }',
                ],
            )

            fail_count = fetch_repos([project], mode="dev", auto_yes=True)

            self.assertEqual(fail_count, 0)
            self.assertTrue((root / "HelperA" / "README.md").is_file())
            self.assertIn("git", read_current_sources(project / "pyproject.toml")["helper-a"])

    def test_fetch_fails_when_missing_dep_has_no_git_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "TopProject"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"path": "../HelperA", "editable": True}},
            )

            with patch("uv_deps_switcher.main.resolve_github_username", return_value=None):
                fail_count = fetch_repos([project], auto_yes=True)

            self.assertEqual(fail_count, 1)
            self.assertFalse((root / "HelperA").exists())

    def test_failed_clone_does_not_leave_destination_behind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_remote = root / "remotes" / "DoesNotExist"
            project = root / "TopProject"
            dest = root / "HelperA"
            _write_pyproject(
                project,
                dependencies=["helper-a"],
                sources={"helper-a": {"path": "../HelperA", "editable": True}},
            )
            _write_fragment(
                project,
                "release",
                [
                    "[tool.uv.sources]",
                    f'helper-a = {{ git = "{_git_url(missing_remote)}" }}',
                ],
            )

            fail_count = fetch_repos([project], auto_yes=True)

            self.assertEqual(fail_count, 1)
            self.assertFalse(dest.exists())


if __name__ == "__main__":
    unittest.main()
