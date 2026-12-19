import os
import re
import subprocess
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/tangled-mirror.yml"
TANGLED = "did:plc:oj7as4z75bjldulnxyuvduhd"


def git(path: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def test_mirror_fetches_only_main_and_release_tags(tmp_path: Path) -> None:
    source, workspace = (tmp_path / name for name in ("source", "workspace"))
    for repo in (source, workspace):
        repo.mkdir()
    git(source, "init", "--initial-branch=main")
    git(source, "config", "user.name", "Mirror Test")
    git(source, "config", "user.email", "test@example.com")
    git(source, "config", "commit.gpgsign", "false")
    git(source, "commit", "--allow-empty", "-m", "first")
    first = git(source, "rev-parse", "HEAD")
    git(source, "tag", "v1.0.0")
    git(source, "tag", "internal")
    git(source, "branch", "feature")

    workflow = yaml.safe_load(WORKFLOW.read_text())
    prepare = workflow["jobs"]["mirror"]["steps"][0]
    assert prepare["env"]["GIT_ALLOW_PROTOCOL"] == "https"
    env = {
        **os.environ,
        "GITHUB_SERVER_URL": "https://github.test",
        "GITHUB_REPOSITORY": "example/project",
        "GITHUB_WORKSPACE": str(workspace),
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{source}.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.test/example/project.git",
    }
    subprocess.run(["bash", "-c", prepare["run"]], cwd=workspace, env=env, check=True)
    assert git(workspace, "rev-parse", "refs/heads/main") == first
    assert git(workspace, "rev-parse", "refs/tags/v1.0.0") == first
    assert set(git(workspace, "for-each-ref", "--format=%(refname)").splitlines()) == {
        "refs/heads/main",
        "refs/tags/v1.0.0",
    }


def test_mirror_uses_pinned_fork_with_nondestructive_settings() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    job = workflow["jobs"]["mirror"]
    assert job["if"] == (
        "github.repository == 'randoneeringllc/pgFirstAid' "
        "&& github.ref == 'refs/heads/main'"
    )
    assert job["environment"] == "tangled-mirror"
    assert job["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
    assert job["env"]["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert job["env"]["GIT_CONFIG_COUNT"] == "0"
    assert job["env"]["GIT_CONFIG_PARAMETERS"] == ""
    push = job["steps"][1]
    assert re.fullmatch(r"randoneering/tangled-mirror@[0-9a-f]{40}", push["uses"])
    assert push["env"]["GIT_ALLOW_PROTOCOL"] == "ssh"
    assert push["with"]["repo"] == TANGLED
    assert push["with"]["branches"] == "main"
    assert push["with"]["tags"] == "true"
    assert all(
        push["with"][name] == "false"
        for name in ("mirror", "prune", "force", "force-tags")
    )
    assert push["with"]["known-hosts"] == "${{ vars.TANGLED_KNOWN_HOSTS }}"
