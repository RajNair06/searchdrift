"""get_code_version(): which SearchDrift code ran, wherever it is run from."""

import subprocess
from importlib.metadata import version

import pytest

from searchdrift import runner
from searchdrift.runner import get_code_version

INSTALLED = f"searchdrift=={version('searchdrift')}"


def git(repo, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A git repository with one commit holding __init__.py."""
    git(tmp_path, "init", "-q")
    (tmp_path / "__init__.py").write_text("")
    git(tmp_path, "add", "__init__.py")
    git(tmp_path, "commit", "-qm", "first")
    return tmp_path


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    monkeypatch.delenv("CODE_VERSION", raising=False)


def test_docker_image_sets_it(monkeypatch):
    monkeypatch.setenv("CODE_VERSION", "abc123")
    assert get_code_version() == "abc123"


def test_our_sha_not_the_current_folders(repo, monkeypatch):
    """Run from a user's project: record SearchDrift's commit, not theirs."""
    ours = git(runner.PACKAGE_DIR, "rev-parse", "HEAD")
    monkeypatch.chdir(repo)
    assert get_code_version().removesuffix("-dirty") == ours
    assert ours != git(repo, "rev-parse", "HEAD")


def test_clean_and_dirty(repo, monkeypatch):
    monkeypatch.setattr(runner, "PACKAGE_DIR", repo)
    sha = git(repo, "rev-parse", "HEAD")
    assert get_code_version() == sha
    (repo / "__init__.py").write_text("x = 1\n")  # an uncommitted change
    assert get_code_version() == f"{sha}-dirty"


def test_untracked_package_inside_a_repo(repo, monkeypatch):
    """A virtualenv inside the user's repository: their SHA must not be used."""
    site_packages = repo / ".venv" / "searchdrift"
    site_packages.mkdir(parents=True)
    (site_packages / "__init__.py").write_text("")
    monkeypatch.setattr(runner, "PACKAGE_DIR", site_packages)
    assert get_code_version() == INSTALLED


def test_not_a_repository(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PACKAGE_DIR", tmp_path)
    assert get_code_version() == INSTALLED


def test_git_not_installed(monkeypatch):
    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(runner.subprocess, "run", no_git)
    assert get_code_version() == INSTALLED
