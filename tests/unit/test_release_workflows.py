"""Regression checks for release permissions and the refs used by privileged jobs."""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _workflow(name: str) -> dict[str, Any]:
    # BaseLoader keeps the GitHub Actions key 'on' as a string.
    return yaml.load((WORKFLOWS / f"{name}.yaml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_fork_merge_releases_from_base_repository() -> None:
    """Only a merged PR can trigger automatic tagging with the base repository token."""
    workflow = _workflow("tag-on-merge")
    assert workflow["on"].get("push") == {"branches": ["main"]}
    assert set(workflow["on"]) == {"push", "workflow_dispatch"}
    job = workflow["jobs"]["tag-version"]
    assert job["permissions"] == {"contents": "write", "pull-requests": "read"}
    assert "github.ref == 'refs/heads/main'" in job["if"]
    checkout = job["steps"][0]["with"]
    assert checkout["ref"] == "${{ github.sha }}"
    check = next(step for step in job["steps"] if step.get("id") == "check")
    assert check["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "pull_request.head" not in str(workflow)


@pytest.mark.parametrize("name", ["tag-on-merge", "publish-pypi", "publish-docker"])
def test_release_checks_actual_checkout_before_build_or_tag(name: str) -> None:
    """The triggering SHA can differ from the checked-out tag or merge commit."""
    job = next(iter(_workflow(name)["jobs"].values()))
    checkout, guard, *_ = job["steps"]
    assert checkout["with"]["fetch-depth"] == "0"
    assert "git merge-base --is-ancestor HEAD origin/main" in guard["run"]
    for step in job["steps"]:
        assert "${{" not in step.get("run", ""), "Pass workflow values via env, not shell interpolation"


def test_docker_cache_export_is_optional_but_push_is_required() -> None:
    """A failure to reserve a GitHub cache must not fail the release."""
    steps = _workflow("publish-docker")["jobs"]["test-then-build"]["steps"]
    build = next(step for step in steps if step.get("uses", "").startswith("docker/build-push-action@"))
    assert "ignore-error=true" in build["with"]["cache-to"].split(",")
    assert build["with"]["push"] == "true"
    assert "continue-on-error" not in build


def test_release_jobs_queue_and_only_pypi_upload_can_request_oidc() -> None:
    """Concurrent releases must not replace pending runs or grant build steps OIDC."""
    tagging = _workflow("tag-on-merge")["jobs"]["tag-version"]
    docker = _workflow("publish-docker")["jobs"]["test-then-build"]
    assert tagging["concurrency"]["queue"] == docker["concurrency"]["queue"] == "max"
    pypi = _workflow("publish-pypi")
    assert pypi["permissions"] == {"contents": "read"}
    assert "id-token" not in pypi["jobs"]["build"].get("permissions", {})
    upload = pypi["jobs"]["publish"]
    assert upload["permissions"] == {"id-token": "write"}
    assert all("run" not in step for step in upload["steps"])


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Use local refs only, including a simulated remote-tracking main."""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "--allow-empty", "-qm", "release")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return tmp_path


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=CI", "-c", "user.email=test@example.invalid", *args], cwd=repo, check=True,
        env={"PATH": os.environ["PATH"], "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1"},
    )


def _run(repo: Path, step: dict[str, Any], **env: str) -> subprocess.CompletedProcess[str]:
    output = repo / "output"
    output.write_text("")
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]], cwd=repo, text=True, capture_output=True,
        env={"PATH": os.environ["PATH"], "HOME": str(repo), "GITHUB_OUTPUT": str(output), **env},
    )


@pytest.mark.parametrize("name", ["publish-docker", "publish-pypi"])
def test_publish_only_matching_main_tag(repo: Path, name: str) -> None:
    """Check real git ancestry, tag syntax and equality with the checked-out commit."""
    guard = next(iter(_workflow(name)["jobs"].values()))["steps"][1]
    _git(repo, "tag", "-a", "v1.2.3", "-m", "release")
    _git(repo, "tag", "checkpoint")
    assert _run(repo, guard, TAG="v1.2.3").returncode == 0
    assert _run(repo, guard, TAG="checkpoint").returncode != 0
    _git(repo, "commit", "--allow-empty", "-qm", "other")
    _git(repo, "tag", "v1.2.4")
    assert _run(repo, guard, TAG="v1.2.4").returncode != 0
    _git(repo, "checkout", "-q", "v1.2.3")
    assert _run(repo, guard, TAG="v1.2.4").returncode != 0


def test_push_requires_exact_merged_pr_and_fails_on_api_error(repo: Path) -> None:
    """The push may come from a fork merge, but an associated PR alone is not sufficient."""
    steps = _workflow("tag-on-merge")["jobs"]["tag-version"]["steps"]
    check = next(step for step in steps if step.get("id") == "check")
    gh = repo / "gh"
    gh.write_text(
        '#!/bin/bash -e\n'
        '[[ "$*" == *"--paginate"* && "$*" == *"repos/$GITHUB_REPOSITORY/commits/$GITHUB_SHA/pulls"* ]]\n'
        'echo "[]"\ncat response.json\nexit "${API_STATUS:-0}"\n'
    )
    gh.chmod(0o755)
    env = {
        "PATH": f"{repo}:{os.environ['PATH']}", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REPOSITORY": "owner/project", "GITHUB_SHA": "abc123",
    }
    base = {"ref": "main", "repo": {"full_name": "owner/project"}}
    merged = {
        "merged_at": "2026-01-01T00:00:00Z", "base": base, "merge_commit_sha": "abc123",
        "head": {"repo": {"full_name": "fork/project"}},
    }
    for prs, skip in [
        ([], "true"),
        ([{**merged, "merged_at": None}], "true"),
        ([{**merged, "base": {**base, "ref": "dev"}}], "true"),
        ([{**merged, "base": {**base, "repo": {"full_name": "other/project"}}}], "true"),
        ([{**merged, "merge_commit_sha": "different"}], "true"),
        ([{**merged, "merged_at": None}, merged], "false"),
    ]:
        (repo / "response.json").write_text(json.dumps(prs))
        _run(repo, check, **env).check_returncode()
        assert (repo / "output").read_text().strip() == f"skip={skip}"

    # Even a matching page must not authorize a release if the API call later fails.
    (repo / "response.json").write_text(json.dumps([merged]))
    assert _run(repo, check, API_STATUS="1", **env).returncode != 0
    assert not (repo / "output").read_text()


def test_only_release_tags_suppress_tagging(repo: Path) -> None:
    """An unrelated tag must not prevent a release; a retry must skip a published version."""
    steps = _workflow("tag-on-merge")["jobs"]["tag-version"]["steps"]
    check = next(step for step in steps if step.get("id") == "check")
    for tag, skip in [("checkpoint", "false"), ("v1.2.3", "true")]:
        _git(repo, "tag", tag)
        _run(repo, check, GITHUB_EVENT_NAME="workflow_dispatch").check_returncode()
        assert (repo / "output").read_text().strip() == f"skip={skip}"


def test_docker_recovery_keeps_newer_aliases(repo: Path) -> None:
    """Restoring an older release can only promote aliases it still leads."""
    steps = _workflow("publish-docker")["jobs"]["test-then-build"]["steps"]
    meta = next(step for step in steps if step.get("id") == "meta")
    for tag, aliases in [("v1.2.3", ["latest", "1", "1.2"]), ("v1.3.0", ["1.2"]), ("v1.2.4", [])]:
        _git(repo, "tag", tag)
        _run(repo, meta, TAG="v1.2.3", IMAGE="test/acpbox").check_returncode()
        assert (repo / "output").read_text().splitlines()[1:-1] == [f"test/acpbox:{v}" for v in ["v1.2.3", *aliases]]
