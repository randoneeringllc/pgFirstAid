from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def workflow(name: str) -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())


@pytest.fixture
def command_environment(tmp_path: Path) -> dict[str, str]:
    for command in ("uv", "psql"):
        path = tmp_path / command
        path.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"printf '%s\\n' '{command.upper()}' \"$@\"\n"
        )
        path.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = str(tmp_path) + os.pathsep + env["PATH"]
    return env


@pytest.mark.parametrize("allow", [False, True])
def test_local_installer_routes_legacy_upgrades_only_when_enabled(
    command_environment: dict[str, str],
    allow: bool,
) -> None:
    env = command_environment.copy()
    env.update(
        PGFA_TEST_ALLOW_LEGACY_UPGRADE="1" if allow else "0",
        REPO_ROOT=str(ROOT),
        PGHOST="ci-host",
        PGPORT="5432",
        PGUSER="ci-user",
        PGDATABASE="ci-database",
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            (
                'PSQL=(psql); source "$REPO_ROOT/testing/local-workflows/'
                'install_pgfirstaid.sh"; install_pgfirstaid_for_test'
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    arguments = result.stdout.splitlines()
    if allow:
        assert arguments[0] == "UV"
        assert "--allow-legacy-upgrade" in arguments
        assert str(ROOT / "testing" / "ci_install.py") in arguments
        assert "PSQL" not in arguments
    else:
        assert arguments == ["PSQL", "-f", str(ROOT / "pgFirstAid.sql")]


@pytest.mark.parametrize(
    ("arguments", "stdin"),
    [
        ([], True),
        (["-c", "SELECT 1"], False),
        (["-f", "fixture.sql"], False),
        (["--command=SELECT 1"], False),
        (["--file=fixture.sql"], False),
        (["-d", "-c"], True),
    ],
)
def test_report_client_pins_all_queries_to_one_transaction(
    command_environment: dict[str, str],
    arguments: list[str],
    stdin: bool,
) -> None:
    env = command_environment.copy()
    env["REPO_ROOT"] = str(ROOT)
    result = subprocess.run(
        [
            "bash",
            "-c",
            (
                'source "$REPO_ROOT/testing/local-workflows/install_pgfirstaid.sh"; '
                'pgfirstaid_test_psql "$@"'
            ),
            "fixture",
            *arguments,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    expected = ["PSQL", "--single-transaction"]
    if stdin:
        expected.append("--file=-")
    assert result.stdout.splitlines() == [*expected, *arguments]


def test_pr_safe_checks_collect_mirror_contract_tests() -> None:
    steps = workflow("pr-safe-checks.yml")["jobs"]["safe-checks"]["steps"]
    contract_tests = next(
        step for step in steps if step["name"] == "Run pure contract tests"
    )
    arguments = shlex.split(contract_tests["run"].replace("\\\n", ""))
    assert "testing/test_tangled_mirror.py" in arguments


def test_hosted_database_matrices_cover_postgres_15_through_19() -> None:
    majors = ["15", "16", "17", "18", "19"]
    local_workflow = workflow("nixos-local-test.yml")
    local = local_workflow["jobs"]["local-test"]
    managed = workflow("neon-integration-pg-matrix.yml")["jobs"]["integration"]
    inputs = local_workflow[True]["workflow_dispatch"]["inputs"]
    assert inputs["postgres_version"]["options"] == majors
    assert '\'["15","16","17","18","19"]\'' in (
        local["strategy"]["matrix"]["postgres_version"]
    )
    assert managed["strategy"]["matrix"]["postgres_version"] == majors
    for job in (local, managed):
        assert not job.get("continue-on-error")
        assert job["env"]["PG_VERSION"] == "${{ matrix.postgres_version }}"
        prepare = next(
            step for step in job["steps"] if step["name"] == "Prepare disposable PostgreSQL"
        )
        assert "server_version_num" in prepare["run"]
        assert not prepare.get("continue-on-error")


def test_disposable_database_jobs_do_not_enable_legacy_upgrades_globally() -> None:
    local = workflow("nixos-local-test.yml")["jobs"]["local-test"]
    hosted = workflow("neon-integration-pg-matrix.yml")["jobs"]["integration"]
    for job in (local, hosted):
        assert "PGFA_TEST_ALLOW_LEGACY_UPGRADE" not in job["env"]
    for step in local["steps"]:
        assert "--allow-legacy-upgrade" not in step.get("run", "")


def test_hosted_matrix_checks_fresh_install_and_requires_isolated_upgrade() -> None:
    job = workflow("neon-integration-pg-matrix.yml")["jobs"]["integration"]
    installers = [
        step for step in job["steps"] if "../ci_install.py" in step.get("run", "")
    ]
    assert len(installers) == 2
    fresh, upgrade = installers
    assert "--allow-legacy-upgrade" not in fresh["run"]
    assert "PGDATABASE" not in fresh.get("env", {})
    assert "--allow-legacy-upgrade" in upgrade["run"]
    assert upgrade["env"]["PGDATABASE"] != job["env"]["PGDATABASE"]
    assert "if" not in upgrade
    assert not job.get("continue-on-error")
    assert not upgrade.get("continue-on-error")


def test_neon_pg19_smoke_uses_selected_project_for_create_and_cleanup() -> None:
    document = workflow("neon-before-after-validate.yml")
    target = document[True]["workflow_dispatch"]["inputs"]["test_target"]
    assert target["options"] == ["before-after", "pg19-smoke"]
    assert target["default"] == "before-after"
    steps = {
        step["name"]: step
        for step in document["jobs"]["before-after-validation"]["steps"]
    }
    select = steps["Select Neon project"]
    assert select["env"]["PG19_PROJECT_ID"] == "${{ vars.NEON_PG19_PROJECT_ID }}"
    project = "${{ steps.project.outputs.id }}"
    assert select["env"]["PG19_DATABASE"] == "${{ vars.NEON_PG19_DATABASE }}"
    assert select["env"]["PG19_ROLE"] == "${{ vars.NEON_PG19_ROLE }}"
    branch_inputs = steps["Create Neon branch"]["with"]
    assert branch_inputs["project_id"] == project
    assert branch_inputs["database"] == "${{ steps.project.outputs.database }}"
    assert branch_inputs["role"] == "${{ steps.project.outputs.role }}"
    assert steps["Delete Neon branch"]["env"]["PROJECT_ID"] == project
    assert steps["Delete Neon branch"]["if"] == "always()"
    smoke = steps["Run PostgreSQL 19 managed smoke test"]
    assert smoke["if"] == "inputs.test_target == 'pg19-smoke'"
    assert "server_version_num" in smoke["run"]
    assert "view_pgFirstAid_managed.sql" in smoke["run"]
    assert "ON_ERROR_STOP=1" in smoke["run"]
    for signal in (
        "autovacuum_scores_readable",
        "sequence_error_count_visible",
        "both_plan_counts_visible",
    ):
        assert f"IF NOT signals.{signal} THEN" in smoke["run"]
    for name in (
        "Install pgFirstAid on branch", "Pre-change baseline", "Apply changes",
        "Post-change comparison", "Compare critical counts",
    ):
        assert steps[name]["if"] == "inputs.test_target != 'pg19-smoke'"


def test_cloned_branch_installer_upgrades_before_installing_views(
    command_environment: dict[str, str],
) -> None:
    steps = workflow("neon-before-after-validate.yml")["jobs"][
        "before-after-validation"
    ]["steps"]
    install = next(
        step for step in steps if step.get("name") == "Install pgFirstAid on branch"
    )
    env = command_environment.copy()
    env["DB_URL"] = "synthetic-ci-dsn"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", install["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    arguments = result.stdout.splitlines()
    assert arguments[0] == "UV"
    boundary = arguments.index("PSQL")
    assert "--allow-legacy-upgrade" in arguments[:boundary]
    dsn_option = arguments.index("--dsn-env")
    assert arguments[dsn_option + 1] == "DB_URL"
    assert "synthetic-ci-dsn" not in arguments[:boundary]
    assert "\\i pgFirstAid.sql" not in install["run"]


def test_ci_installer_loads_its_binary_driver_on_nix(tmp_path: Path) -> None:
    python = os.getenv("PGFA_TEST_NIX_PYTHON")
    if not python:
        pytest.skip("Set PGFA_TEST_NIX_PYTHON to a Nix Python interpreter")
    assert Path(python).resolve().is_relative_to(Path("/nix/store"))
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.pop("VIRTUAL_ENV", None)
    env["UV_LINK_MODE"] = "copy"
    env["UV_PROJECT_ENVIRONMENT"] = str(tmp_path / "nix-environment")
    result = subprocess.run(
        [
            "uv",
            "run",
            "--frozen",
            "--project",
            str(ROOT),
            "--python",
            python,
            "python",
            "testing/ci_install.py",
            "--help",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--allow-legacy-upgrade" in result.stdout
