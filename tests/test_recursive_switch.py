import os
import tempfile
import unittest
from pathlib import Path

from uv_deps_switcher.main import read_current_sources, resolve_dependency_path, switch_repos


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


def _write_external_template(project_path: Path, deps: dict[str, str]) -> None:
    templating = project_path / "templating"
    templating.mkdir(parents=True, exist_ok=True)
    lines = ["[tool.uv.sources]"]
    for dep_name, folder in deps.items():
        lines.append(
            f'{dep_name} = {{ path = "{{ACTIVE_DEV_PATH_PREFIX}}/{folder}", editable = true }}'
        )
    (templating / "pyproject_template_external.toml_fragment").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )


def _write_release_template(project_path: Path, sources: dict[str, dict]) -> None:
    templating = project_path / "templating"
    templating.mkdir(parents=True, exist_ok=True)
    lines = ["[tool.uv.sources]"]
    for name, spec in sources.items():
        parts = []
        for key, value in spec.items():
            if key == "rev":
                parts.append(f"{key} = '{value}'")
            else:
                parts.append(f'{key} = "{value}"')
        lines.append(f"{name} = {{ {', '.join(parts)} }}")
    (templating / "pyproject_template_release.toml_fragment").write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )


def _build_external_tree(root: Path) -> tuple[Path, Path, Path]:
    """Create top + two nested helper repos under TopProject/EXTERNAL/."""
    top = root / "TopProject"
    external_dir = top / "EXTERNAL"
    helper_b = external_dir / "HelperB"
    helper_a = external_dir / "HelperA"

    _write_pyproject(
        helper_b,
        dependencies=[],
        sources={},
    )
    _write_external_template(helper_b, {})

    _write_pyproject(
        helper_a,
        dependencies=["helper-b"],
        sources={
            "helper-b": {
                "git": "https://github.com/example/helper-b.git",
                "rev": "develop",
            }
        },
    )
    _write_external_template(helper_a, {"helper-b": "HelperB"})
    _write_release_template(
        helper_a,
        {"helper-b": {"git": "https://github.com/example/helper-b.git", "rev": "develop"}},
    )

    _write_pyproject(
        top,
        dependencies=["helper-a", "helper-b"],
        sources={
            "helper-a": {
                "git": "https://github.com/example/helper-a.git",
                "rev": "develop",
            },
            "helper-b": {
                "git": "https://github.com/example/helper-b.git",
                "rev": "develop",
            },
        },
    )
    _write_external_template(top, {"helper-a": "HelperA", "helper-b": "HelperB"})
    _write_release_template(
        top,
        {
            "helper-a": {"git": "https://github.com/example/helper-a.git", "rev": "develop"},
            "helper-b": {"git": "https://github.com/example/helper-b.git", "rev": "develop"},
        },
    )

    return top, helper_a, helper_b


class RecursiveSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._original_prefix = os.environ.pop("ACTIVE_DEV_PATH_PREFIX", None)

    def tearDown(self) -> None:
        if self._original_prefix is not None:
            os.environ["ACTIVE_DEV_PATH_PREFIX"] = self._original_prefix
        else:
            os.environ.pop("ACTIVE_DEV_PATH_PREFIX", None)

    def test_recursive_external_switch_updates_nested_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            top, helper_a, helper_b = _build_external_tree(Path(tmp))

            fail_count = switch_repos(
                [top],
                "external",
                auto_yes=True,
                no_clone=True,
                path_prefix_override="./EXTERNAL",
            )

            self.assertEqual(fail_count, 0)

            top_sources = read_current_sources(top / "pyproject.toml")
            helper_a_sources = read_current_sources(helper_a / "pyproject.toml")
            helper_b_sources = read_current_sources(helper_b / "pyproject.toml")

            self.assertIn("path", top_sources["helper-b"])
            self.assertIn("path", helper_a_sources["helper-b"])
            self.assertNotIn("git", helper_a_sources["helper-b"])

            top_helper_b_path = resolve_dependency_path(top, top_sources["helper-b"]["path"])
            nested_helper_b_path = resolve_dependency_path(
                helper_a, helper_a_sources["helper-b"]["path"]
            )
            self.assertEqual(top_helper_b_path, nested_helper_b_path)
            self.assertEqual(top_helper_b_path, helper_b.resolve())
            self.assertEqual(helper_b_sources, {})

    def test_no_recursive_leaves_nested_repos_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            top, helper_a, _helper_b = _build_external_tree(Path(tmp))

            fail_count = switch_repos(
                [top],
                "external",
                auto_yes=True,
                no_clone=True,
                path_prefix_override="./EXTERNAL",
                no_recursive=True,
            )

            self.assertEqual(fail_count, 0)

            top_sources = read_current_sources(top / "pyproject.toml")
            helper_a_sources = read_current_sources(helper_a / "pyproject.toml")

            self.assertIn("path", top_sources["helper-b"])
            self.assertIn("git", helper_a_sources["helper-b"])
            self.assertNotIn("path", helper_a_sources["helper-b"])

    def test_recursive_switch_terminates_on_cycles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            top = root / "TopProject"
            external_dir = top / "EXTERNAL"
            repo_a = external_dir / "RepoA"
            repo_b = external_dir / "RepoB"

            _write_pyproject(
                repo_a,
                dependencies=["repo-b"],
                sources={"repo-b": {"git": "https://github.com/example/repo-b.git", "rev": "develop"}},
            )
            _write_external_template(repo_a, {"repo-b": "RepoB"})
            _write_release_template(
                repo_a,
                {"repo-b": {"git": "https://github.com/example/repo-b.git", "rev": "develop"}},
            )

            _write_pyproject(
                repo_b,
                dependencies=["repo-a"],
                sources={"repo-a": {"git": "https://github.com/example/repo-a.git", "rev": "develop"}},
            )
            _write_external_template(repo_b, {"repo-a": "RepoA"})
            _write_release_template(
                repo_b,
                {"repo-a": {"git": "https://github.com/example/repo-a.git", "rev": "develop"}},
            )

            _write_pyproject(
                top,
                dependencies=["repo-a"],
                sources={"repo-a": {"git": "https://github.com/example/repo-a.git", "rev": "develop"}},
            )
            _write_external_template(top, {"repo-a": "RepoA"})
            _write_release_template(
                top,
                {"repo-a": {"git": "https://github.com/example/repo-a.git", "rev": "develop"}},
            )

            fail_count = switch_repos(
                [top],
                "external",
                auto_yes=True,
                no_clone=True,
                path_prefix_override="./EXTERNAL",
            )

            self.assertEqual(fail_count, 0)

            repo_a_sources = read_current_sources(repo_a / "pyproject.toml")
            repo_b_sources = read_current_sources(repo_b / "pyproject.toml")

            self.assertIn("path", repo_a_sources["repo-b"])
            self.assertIn("path", repo_b_sources["repo-a"])
            self.assertNotIn("git", repo_a_sources["repo-b"])
            self.assertNotIn("git", repo_b_sources["repo-a"])


if __name__ == "__main__":
    unittest.main()
