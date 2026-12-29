import shutil
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def release_script():
    justfile = Path(__file__).resolve().parents[1] / "justfile"
    source = justfile.read_text(encoding="utf-8").split('release bump="patch":\n', 1)[1]
    source = source.split("\n\n# publish", 1)[0]
    return textwrap.dedent(source).replace("{{ bump }}", "patch")


def test_release_requires_gh_before_running_commands(release_script, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: calls.append(args))

    with pytest.raises(SystemExit, match="GitHub CLI"):
        exec(release_script, {})

    assert calls == []


@pytest.mark.parametrize(
    ("status", "package_version", "error"),
    [
        (" M unrelated.py", "1.30.1", "Working tree is not clean"),
        ("", "1.30.1.rc0", "does not match release version"),
    ],
)
def test_release_rejects_dirty_tree_or_mismatched_version(release_script, monkeypatch, tmp_path, status, package_version, error):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[tool.bumpversion]\ncurrent_version = "1.30.1"\n')
    package = tmp_path / "src" / "stubber"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(f'__version__ = "{package_version}"\n')
    monkeypatch.setattr(shutil, "which", lambda name: "gh")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args == ["git", "branch", "--show-current"]:
            return SimpleNamespace(stdout="main\n")
        if args == ["git", "status", "--porcelain"]:
            return SimpleNamespace(stdout=status)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit, match=error):
        exec(release_script, {})

    assert not any(args[:2] == ("uvx", "bump-my-version") for args in calls)
    assert not any(args[:2] == ("git", "push") for args in calls)


def test_release_dispatch_failure_reports_pushed_commit(release_script, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "pyproject.toml"
    config.write_text('[tool.bumpversion]\ncurrent_version = "1.30.1"\n')
    package = tmp_path / "src" / "stubber"
    package.mkdir(parents=True)
    version_file = package / "__init__.py"
    version_file.write_text('__version__ = "1.30.1"\n')
    monkeypatch.setattr(shutil, "which", lambda name: "gh")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args == ["git", "branch", "--show-current"]:
            return SimpleNamespace(stdout="main\n")
        if args == ["git", "status", "--porcelain"]:
            return SimpleNamespace(stdout="")
        if args == ("uvx", "bump-my-version", "bump", "patch"):
            config.write_text('[tool.bumpversion]\ncurrent_version = "1.30.2"\n')
            version_file.write_text('__version__ = "1.30.2"\n')
        if args == ["uvx", "bump-my-version", "show", "current_version"]:
            return SimpleNamespace(stdout="1.30.2\n")
        if args == ["git", "rev-parse", "HEAD"]:
            return SimpleNamespace(stdout="abc123\n")
        if args[:3] == ("gh", "workflow", "run"):
            raise subprocess.CalledProcessError(1, args)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit, match="version=1.30.2 and commit=abc123"):
        exec(release_script, {})

    assert ("git", "push", "origin", "main") in calls


def test_release_rechecks_version_after_bump(release_script, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "pyproject.toml"
    config.write_text('[tool.bumpversion]\ncurrent_version = "1.30.1"\n')
    package = tmp_path / "src" / "stubber"
    package.mkdir(parents=True)
    version_file = package / "__init__.py"
    version_file.write_text('__version__ = "1.30.1"\n')
    monkeypatch.setattr(shutil, "which", lambda name: "gh")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args == ["git", "branch", "--show-current"]:
            return SimpleNamespace(stdout="main\n")
        if args == ("uvx", "bump-my-version", "bump", "patch"):
            config.write_text('[tool.bumpversion]\ncurrent_version = "1.30.2"\n')
            version_file.write_text('__version__ = "1.30.2.rc0"\n')
        if args == ["uvx", "bump-my-version", "show", "current_version"]:
            return SimpleNamespace(stdout="1.30.2\n")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit, match="does not match release version"):
        exec(release_script, {})

    assert not any(args[:2] == ("git", "add") for args in calls)
    assert not any(args[:2] == ("git", "push") for args in calls)


def test_release_workflow_checks_package_version(monkeypatch, tmp_path):
    workflow = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"
    source = workflow.read_text(encoding="utf-8").split("          import os\n", 1)[1]
    script = textwrap.dedent("          import os\n" + source.split("\n          PY", 1)[0])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EXPECTED_VERSION", "1.30.1")
    (tmp_path / "pyproject.toml").write_text('[tool.bumpversion]\ncurrent_version = "1.30.1"\n')
    package = tmp_path / "src" / "stubber"
    package.mkdir(parents=True)
    version_file = package / "__init__.py"
    version_file.write_text('__version__ = "1.30.1.rc0"\n')

    with pytest.raises(SystemExit, match="package version"):
        exec(script, {})

    version_file.write_text('__version__ = "1.30.1"\n')
    exec(script, {})
