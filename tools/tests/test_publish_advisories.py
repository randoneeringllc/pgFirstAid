from datetime import date
import json
from pathlib import Path
import os
import shutil
import subprocess
import sys

import pytest
import yaml


TOOLS = Path(__file__).resolve().parents[1]
SCRIPT = TOOLS / "publish_advisories.sh"
sys.path.insert(0, str(TOOLS))


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    git(tmp_path, "init", "--bare", "remote")
    git(tmp_path, "init", "--initial-branch=main", "work")
    work = tmp_path / "work"
    git(work, "config", "user.name", "Test Maintainer")
    git(work, "config", "user.email", "maintainer@example.com")
    (work / "data").mkdir()
    for name in ("data/cves.json", "data/known_bugs.json", "data/postgres_versions.json",
                 "pgFirstAid.sql", "view_pgFirstAid.sql", "view_pgFirstAid_managed.sql"):
        (work / name).write_text("initial\n")
    git(work, "add", ".")
    git(work, "commit", "-m", "Initial files")
    git(work, "remote", "add", "origin", str(tmp_path / "remote"))
    git(work, "push", "origin", "main")
    return work


def publish(work: Path) -> subprocess.CompletedProcess[str]:
    assert SCRIPT.is_file()
    return subprocess.run(["bash", str(SCRIPT), "main"], cwd=work, text=True, capture_output=True)


def test_publishes_only_changes_and_leaves_identical_branch(checkout: Path) -> None:
    assert publish(checkout).stdout.strip() == "none"
    (checkout / "data/cves.json").write_text("updated\n")
    (checkout / "scratch.json").write_text("scratch\n")
    first = publish(checkout)
    assert (first.returncode, first.stdout.strip()) == (0, "changed"), first.stderr
    ref = "refs/heads/chore/postgres-catalog-refresh"
    oid = git(checkout, "ls-remote", "origin", ref)
    second = publish(checkout)
    assert (second.returncode, second.stdout.strip()) == (0, "unchanged"), second.stderr
    assert git(checkout, "ls-remote", "origin", ref) == oid
    commit = oid.split()[0]
    assert git(checkout, "diff", "--name-only", "HEAD", commit) == "data/cves.json"


def test_identical_outputs_leave_branch_unchanged_after_default_branch_advance(checkout: Path) -> None:
    ref = "refs/heads/chore/postgres-catalog-refresh"
    (checkout / "data/cves.json").write_text("updated\n")
    first = publish(checkout)
    assert (first.returncode, first.stdout.strip()) == (0, "changed"), first.stderr
    tip = git(checkout, "ls-remote", "origin", ref)

    replay = checkout.parent / "replay"
    git(checkout, "worktree", "add", "--detach", str(replay), "main")
    (replay / "README.md").write_text("Unrelated default-branch change\n")
    git(replay, "add", "README.md")
    git(replay, "commit", "-m", "Update README")
    git(replay, "push", "origin", "HEAD:main")
    assert not git(replay, "status", "--porcelain")

    (replay / "data/cves.json").write_text("updated\n")
    result = publish(replay)
    assert (result.returncode, result.stdout.strip()) == (0, "unchanged"), result.stderr
    assert git(replay, "ls-remote", "origin", ref) == tip


def test_no_diff_refresh_reports_stale_bot_branch_after_main_correction(checkout: Path) -> None:
    ref = "refs/heads/chore/postgres-catalog-refresh"
    (checkout / "data/cves.json").write_text("bot update\n")
    assert publish(checkout).stdout.strip() == "changed"
    tip = git(checkout, "ls-remote", "origin", ref)
    (checkout / "data/cves.json").write_text("maintainer correction\n")
    git(checkout, "add", "data/cves.json")
    git(checkout, "commit", "-m", "Correct catalog on main")
    git(checkout, "push", "origin", "main")

    result = publish(checkout)
    assert (result.returncode, result.stdout.strip()) == (0, "stale"), result.stderr
    assert git(checkout, "ls-remote", "origin", ref) == tip


def test_stale_workflow_closes_only_open_bot_pr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workflow_path = TOOLS.parent / ".github/workflows/release-notes-scout.yml"
    workflow = yaml.safe_load(workflow_path.read_text())
    steps = workflow["jobs"]["refresh"]["steps"]
    command = next(step["run"] for step in steps if step.get("name") == "Reconcile the catalog PR")
    log = tmp_path / "gh.log"
    fake = tmp_path / "gh"
    fake.write_text('''#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$TEST_GH_LOG"
case "$*" in
  'api --method GET '*) printf '62\\n' ;;
  'api '*) printf '%s\\n' "$TEST_PR_AUTHOR" ;;
  'pr close 62 --repo example/fixture') ;;
  *) exit 1 ;;
esac
''')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TEST_GH_LOG", str(log))
    monkeypatch.setenv("TEST_PR_AUTHOR", "github-actions[bot]")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/fixture")
    monkeypatch.setenv("DEFAULT_BRANCH", "main")
    monkeypatch.setenv("MAINTENANCE_BRANCH", "chore/postgres-catalog-refresh")
    monkeypatch.setenv("PUBLISH_RESULT", "stale")

    result = subprocess.run(["bash", "-c", command], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines()[-1] == "pr close 62 --repo example/fixture"

    log.write_text("")
    monkeypatch.setenv("TEST_PR_AUTHOR", "maintainer")
    result = subprocess.run(["bash", "-c", command], text=True, capture_output=True)
    assert result.returncode != 0
    assert "pr close" not in log.read_text()


def test_does_not_recreate_branch_deleted_immediately_before_push(
    checkout: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ref = "refs/heads/chore/postgres-catalog-refresh"
    (checkout / "data/cves.json").write_text("update one\n")
    result = publish(checkout)
    assert (result.returncode, result.stdout.strip()) == (0, "changed"), result.stderr
    (checkout / "data/cves.json").write_text("update two\n")

    wrapper = checkout.parent / "git"
    wrapper.write_text('''#!/usr/bin/env bash
set -euo pipefail
if [[ $1 == push ]]; then
  "$TEST_GIT" --git-dir="$TEST_GIT_REMOTE" update-ref -d "$TEST_GIT_REF"
fi
exec "$TEST_GIT" "$@"
''')
    wrapper.chmod(0o755)
    executable = shutil.which("git")
    assert executable is not None
    monkeypatch.setenv("TEST_GIT", executable)
    monkeypatch.setenv("TEST_GIT_REMOTE", str(checkout.parent / "remote"))
    monkeypatch.setenv("TEST_GIT_REF", ref)
    monkeypatch.setenv("PATH", str(wrapper.parent) + os.pathsep + os.environ["PATH"])

    result = publish(checkout)
    assert result.returncode != 0
    assert "stale info" in result.stderr
    assert not git(checkout, "ls-remote", "origin", ref)


def test_refuses_to_publish_against_stale_default_branch(checkout: Path) -> None:
    git(checkout, "commit", "--allow-empty", "-m", "Concurrent default branch update")
    git(checkout, "push", "origin", "main")
    git(checkout, "switch", "--detach", "HEAD^")
    (checkout / "data/cves.json").write_text("updated\n")
    result = publish(checkout)
    assert result.returncode != 0
    assert "Default branch changed" in result.stderr
    assert not git(checkout, "ls-remote", "origin", "refs/heads/chore/postgres-catalog-refresh")


def test_full_refresh_publishes_production_outputs_once(checkout: Path) -> None:
    import generate_cve_sql as generate
    import refresh_advisories as refresh

    installers = ("pgFirstAid.sql", "view_pgFirstAid.sql", "view_pgFirstAid_managed.sql")
    for name in installers:
        (checkout / name).write_bytes((TOOLS.parent / name).read_bytes())
    data = checkout / "data"
    snapshot = {major: {"latest_minor": 4, "supported": True} for major in ("17", "18")}
    kept = {"issue_id": "PG18-KEEP", "fixed_in_minor": 4, "summary": "Kept",
            "doc_link": "https://www.postgresql.org/docs/release/18.4/"}
    retired = {**kept, "issue_id": "PG17-RETIRE"}
    (data / "known_bugs.json").write_text(json.dumps({"bugs": [kept, retired]}))
    (data / "cves.json").write_text('{"cves": []}')
    (data / "postgres_versions.json").write_text(json.dumps(snapshot))
    git(checkout, "add", ".")
    git(checkout, "commit", "-m", "Fixture baseline")
    git(checkout, "push", "origin", "main")
    patch = "https://www.postgresql.org/docs/release/18."

    def page(minor: int, summary: str) -> str:
        return f'''
        <div class="sect1" id="RELEASE-18-{minor}">
          <div class="titlepage"><div><div>
            <h2 class="title">E.2.&nbsp;Release 18.{minor} <a href="#RELEASE-18-{minor}" class="id_link">#</a></h2>
          </div></div></div>
          <p><strong>Release date:&nbsp;</strong>2030-02-01</p>
          <div class="sect2" id="RELEASE-18-{minor}-CHANGES">
            <div class="titlepage"><div><div>
              <h3 class="title">E.2.2.&nbsp;Changes <a href="#RELEASE-18-{minor}-CHANGES" class="id_link">#</a></h3>
            </div></div></div>
            <div class="itemizedlist"><ul class="itemizedlist" style="list-style-type: disc;">
              <li class="listitem"><p>{summary}</p></li>
            </ul></div>
          </div>
        </div>'''

    sources = {
        refresh.VERSIONS_URL: json.dumps([
            {"major": "17", "latestMinor": "4", "supported": False, "eolDate": "2030-01-01"},
            {"major": "18", "latestMinor": "6", "supported": True, "eolDate": "2031-01-01"},
        ]),
        refresh.notes.PGDG_RELEASE_INDEX: '''
        <div id="release-notes"><details class="release-notes-list">
        <summary>PostgreSQL 18</summary><ul>
        <li><a href="/docs/release/18.5/">18.5</a></li>
        <li><a href="/docs/release/18.6/">18.6</a></li>
        </ul></details></div>''',
        patch + "5/": page(5, "Fix wrong results from planner"),
        patch + "6/": None,
        refresh.security.PGDG_URL: '''
        <table class="table table-striped"><thead>
        <tr><th>Reference</th><th>Affected</th><th>Fixed</th><th>Component &amp; CVSS v3 Base Score</th><th>Description</th></tr>
        </thead><tbody><tr>
        <td><a href="/support/security/CVE-2026-12345/">CVE-2026-12345</a></td>
        <td>18</td><td>18.6</td>
        <td><a href="https://nvd.nist.gov/vuln-metrics/example">8.0</a></td>
        <td>Upstream description</td></tr></tbody></table>''',
    }
    day = date(2030, 2, 1)
    with pytest.raises(ValueError, match=r"18\.6"):
        refresh.refresh_catalogs(data, fetch=sources.__getitem__, today=day)
    assert not git(checkout, "status", "--porcelain")
    sources[patch + "6/"] = page(6, "Fix crash in executor")
    summary = refresh.refresh_catalogs(data, fetch=sources.__getitem__, today=day)
    assert "PG17-RETIRE" in summary and "CVE-2026-12345" in summary
    bugs = json.loads((data / "known_bugs.json").read_text())
    assert [bug["fixed_in_minor"] for bug in bugs["bugs"]] == [4, 5, 6]
    assert bugs["bugs"][0] == kept
    cve_rows = generate.render_cve_rows(json.loads((data / "cves.json").read_text()))
    bug_rows = generate.render_bug_rows(bugs)
    versions = json.loads((data / "postgres_versions.json").read_text())
    version_rows = generate.render_version_rows(versions)
    eol_rows = generate.render_eol_major_rows(versions)
    for name in installers:
        path = checkout / name
        path.write_text(generate.regenerate_one(path, cve_rows, bug_rows, version_rows, eol_rows))
    result = publish(checkout)
    assert (result.returncode, result.stdout.strip()) == (0, "changed"), result.stderr
    ref = git(checkout, "ls-remote", "origin", "refs/heads/chore/postgres-catalog-refresh").split()[0]
    assert set(git(checkout, "diff", "--name-only", "HEAD", ref).splitlines()) == {
        *installers, "data/cves.json", "data/known_bugs.json", "data/postgres_versions.json",
    }
    refresh.refresh_catalogs(data, fetch=sources.__getitem__, today=date(2030, 2, 8))
    result = publish(checkout)
    assert (result.returncode, result.stdout.strip()) == (0, "unchanged"), result.stderr


def test_refuses_to_replace_maintainer_branch(checkout: Path) -> None:
    ref = "refs/heads/chore/postgres-catalog-refresh"
    git(checkout, "push", "origin", f"HEAD:{ref}")
    before = git(checkout, "ls-remote", "origin", ref)
    (checkout / "data/cves.json").write_text("updated\n")
    result = publish(checkout)
    assert result.returncode != 0
    assert git(checkout, "ls-remote", "origin", ref) == before
