import os
import tempfile
import unittest
from pathlib import Path

from uv_deps_switcher.main import deploy_templates, expand_include_deps
from tests.test_git import _init_test_repo

FRAGMENT_NAMES = (
    "pyproject_template_dev.toml_fragment",
    "pyproject_template_external.toml_fragment",
    "pyproject_template_release.toml_fragment",
    "pyproject_template_workspace.toml_fragment",
)


def _write_pyproject(
    project_path: Path,
    *,
    dependencies: list[str],
    sources: dict[str, dict] | None = None,
) -> None:
    """Write a minimal pyproject.toml with optional [tool.uv.sources]."""
    lines = [
        "[project]",
        'name = "example"',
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
                else:
                    parts.append(f'{key} = "{value}"')
            lines.append(f"{name} = {{ {', '.join(parts)} }}")

    project_path.mkdir(parents=True, exist_ok=True)
    (project_path / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


class DeployTemplatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._original_prefix = os.environ.pop("ACTIVE_DEV_PATH_PREFIX", None)

    def tearDown(self) -> None:
        if self._original_prefix is not None:
            os.environ["ACTIVE_DEV_PATH_PREFIX"] = self._original_prefix
        else:
            os.environ.pop("ACTIVE_DEV_PATH_PREFIX", None)

    def _minimal_project(self, tmp: str) -> Path:
        project_path = Path(tmp) / "ExampleProject"
        _write_pyproject(
            project_path,
            dependencies=["phopylslhelper"],
            sources={"phopylslhelper": {"path": "../PhoPyLSLhelper", "editable": True}},
        )
        return project_path

    def test_deploy_templates_missing_pyproject_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = Path(tmp) / "EmptyProject"
            project_path.mkdir()

            result = deploy_templates(project_path)

            self.assertFalse(result)
            self.assertFalse((project_path / "templating").exists())

    def test_deploy_templates_no_sources_or_dependencies_returns_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = Path(tmp) / "ExampleProject"
            _write_pyproject(project_path, dependencies=[])

            result = deploy_templates(project_path)

            self.assertFalse(result)
            self.assertFalse((project_path / "templating").exists())

    def test_deploy_templates_filters_to_dependency_intersection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = Path(tmp) / "ExampleProject"
            _write_pyproject(
                project_path,
                dependencies=["phopylslhelper"],
                sources={
                    "phopylslhelper": {"path": "../PhoPyLSLhelper", "editable": True},
                    "neuropy": {"path": "../NeuroPy", "editable": True},
                },
            )

            result = deploy_templates(project_path)

            self.assertTrue(result)
            dev_content = (project_path / "templating" / FRAGMENT_NAMES[0]).read_text(encoding="utf-8")
            self.assertIn("phopylslhelper", dev_content)
            self.assertNotIn("neuropy", dev_content)

    def test_deploy_templates_writes_all_four_fragments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = self._minimal_project(tmp)

            result = deploy_templates(project_path)

            self.assertTrue(result)
            templating_dir = project_path / "templating"
            self.assertTrue(templating_dir.is_dir())
            for name in FRAGMENT_NAMES:
                fragment_path = templating_dir / name
                self.assertTrue(fragment_path.is_file(), msg=f"missing {name}")
                content = fragment_path.read_text(encoding="utf-8")
                self.assertTrue(content.startswith("[tool.uv.sources]"), msg=f"{name} missing header")

    def test_deploy_templates_dry_run_does_not_write_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = self._minimal_project(tmp)

            result = deploy_templates(project_path, dry_run=True)

            self.assertTrue(result)
            templating_dir = project_path / "templating"
            self.assertFalse(templating_dir.exists())
            for name in FRAGMENT_NAMES:
                self.assertFalse((project_path / "templating" / name).exists())

    def test_deploy_dev_fragment_substitutes_prefix_at_deploy_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = self._minimal_project(tmp)

            deploy_templates(project_path)

            dev_content = (project_path / "templating" / FRAGMENT_NAMES[0]).read_text(encoding="utf-8")
            self.assertIn('path = "../PhoPyLSLhelper"', dev_content)
            self.assertNotIn("{ACTIVE_DEV_PATH_PREFIX}", dev_content)

    def test_deploy_external_fragment_preserves_runtime_placeholder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = self._minimal_project(tmp)

            deploy_templates(project_path)

            external_content = (project_path / "templating" / FRAGMENT_NAMES[1]).read_text(encoding="utf-8")
            self.assertIn('path = "{ACTIVE_DEV_PATH_PREFIX}/PhoPyLSLhelper"', external_content)
            self.assertNotIn(project_path.parent.resolve().as_posix(), external_content)

    def test_deploy_dev_fragment_uses_env_prefix_at_deploy_time(self) -> None:
        os.environ["ACTIVE_DEV_PATH_PREFIX"] = "ACTIVE_DEV/"
        with tempfile.TemporaryDirectory() as tmp:
            project_path = self._minimal_project(tmp)

            deploy_templates(project_path)

            dev_content = (project_path / "templating" / FRAGMENT_NAMES[0]).read_text(encoding="utf-8")
            self.assertIn('path = "../ACTIVE_DEV/PhoPyLSLhelper"', dev_content)
            self.assertNotIn("{ACTIVE_DEV_PATH_PREFIX}", dev_content)

    def test_deploy_templates_uses_dependencies_when_no_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = Path(tmp) / "ExampleProject"
            _write_pyproject(project_path, dependencies=["phopylslhelper"])

            result = deploy_templates(project_path)

            self.assertTrue(result)
            dev_content = (project_path / "templating" / FRAGMENT_NAMES[0]).read_text(encoding="utf-8")
            self.assertIn("phopylslhelper", dev_content)

    def test_expand_include_deps_adds_transitive_overrides(self) -> None:
        expanded = expand_include_deps({"phopymnehelper"})
        self.assertIn("phopylslhelper", expanded)

    def test_deploy_templates_includes_transitive_phopylslhelper_for_phopymnehelper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = Path(tmp) / "ExampleProject"
            _write_pyproject(
                project_path,
                dependencies=["phopymnehelper"],
                sources={"phopymnehelper": {"git": "https://github.com/CommanderPho/PhoPyMNEHelper.git"}},
            )

            result = deploy_templates(project_path)

            self.assertTrue(result)
            release_content = (
                project_path / "templating" / FRAGMENT_NAMES[2]
            ).read_text(encoding="utf-8")
            self.assertIn("phopylslhelper", release_content)
            self.assertIn("phopymnehelper", release_content)

    def test_deploy_release_infers_git_from_local_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dep_path = root / "PhoPyLSLhelper"
            remote_url = "https://github.com/example/PhoPyLSLhelper.git"
            _init_test_repo(dep_path, remote_url, "develop")

            project_path = root / "ExampleProject"
            _write_pyproject(
                project_path,
                dependencies=["phopylslhelper"],
                sources={"phopylslhelper": {"path": "../PhoPyLSLhelper", "editable": True}},
            )

            result = deploy_templates(project_path)

            self.assertTrue(result)
            release_content = (
                project_path / "templating" / FRAGMENT_NAMES[2]
            ).read_text(encoding="utf-8")
            self.assertIn(f'git = "{remote_url}"', release_content)
            self.assertIn("rev = 'develop'", release_content)

    def test_deploy_templates_skips_existing_valid_fragment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = self._minimal_project(tmp)
            templating_dir = project_path / "templating"
            templating_dir.mkdir(parents=True, exist_ok=True)
            sentinel = "[tool.uv.sources]\n# keep me\n"
            dev_path = templating_dir / FRAGMENT_NAMES[0]
            dev_path.write_text(sentinel, encoding="utf-8")

            result = deploy_templates(project_path)

            self.assertTrue(result)
            self.assertEqual(dev_path.read_text(encoding="utf-8"), sentinel)
            for name in FRAGMENT_NAMES[1:]:
                fragment_path = templating_dir / name
                self.assertTrue(fragment_path.is_file(), msg=f"missing {name}")
                content = fragment_path.read_text(encoding="utf-8")
                self.assertTrue(content.startswith("[tool.uv.sources]"), msg=f"{name} missing header")

    def test_deploy_templates_force_overwrites_existing_valid_fragment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = self._minimal_project(tmp)
            templating_dir = project_path / "templating"
            templating_dir.mkdir(parents=True, exist_ok=True)
            sentinel = "[tool.uv.sources]\n# keep me\n"
            dev_path = templating_dir / FRAGMENT_NAMES[0]
            dev_path.write_text(sentinel, encoding="utf-8")

            result = deploy_templates(project_path, force=True)

            self.assertTrue(result)
            dev_content = dev_path.read_text(encoding="utf-8")
            self.assertNotEqual(dev_content, sentinel)
            self.assertIn("phopylslhelper", dev_content)

    def test_deploy_templates_rewrites_invalid_existing_fragment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = self._minimal_project(tmp)
            templating_dir = project_path / "templating"
            templating_dir.mkdir(parents=True, exist_ok=True)
            invalid = "# not a valid template\n"
            dev_path = templating_dir / FRAGMENT_NAMES[0]
            dev_path.write_text(invalid, encoding="utf-8")

            result = deploy_templates(project_path)

            self.assertTrue(result)
            dev_content = dev_path.read_text(encoding="utf-8")
            self.assertNotEqual(dev_content, invalid)
            self.assertTrue(dev_content.startswith("[tool.uv.sources]"))
            self.assertIn("phopylslhelper", dev_content)


if __name__ == "__main__":
    unittest.main()
