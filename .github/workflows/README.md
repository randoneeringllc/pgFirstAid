# Workflow Notes

## Tangled mirror

**Mirror to Tangled** copies GitHub `main` and `v*` tags to Tangled on pushes to `main`, hourly, and on manual runs from `main`.
The hourly run catches tags created without a push to `main`.
The workflow never force-pushes, prunes refs, or updates other branches.
It pins the [hardened Tangled Mirror fork](https://github.com/randoneering/tangled-mirror/tree/harden/ssh-trust) to a commit SHA.
Review and test changes before updating the pin.

1. Grant a dedicated Tangled account write access to pgFirstAid only and register its SSH public key with Tangled.
2. In GitHub, create the `tangled-mirror` environment and allow deployments from the `main` branch only.
   Do not allow tags.
3. Add the corresponding private key as environment secret `TANGLED_SSH_KEY` and the independently verified `tangled.org` SSH host key, in `known_hosts` format, as environment variable `TANGLED_KNOWN_HOSTS`.
4. After merging the workflow, run **Mirror to Tangled** from `main` and compare `main` and the release tags on both hosts.

If the push rejects an update, inspect the two refs before retrying.
Push from local checkouts to GitHub only once the mirror is active.

## Weekly PostgreSQL catalog maintenance

`release-notes-scout.yml` runs weekly or by manual dispatch from the default branch.
It opens or updates one PR with advisory additions, confirmed major EOL retirements, patch targets, and regenerated SQL.
Review the production diff before merging; do not edit the bot-owned branch directly.
Apply any curator correction in a separate maintainer PR and rerun from the default branch.
If the corrected catalog matches `main` and the old bot PR still proposes different output, the workflow closes the stale PR without changing its branch.

The workflow verifies SQL drift and installs the generated files before publishing.
For a PR created with `GITHUB_TOKEN`, GitHub may hold the PR workflows for approval.
If the merge box shows **Approve workflows to run**, a maintainer with write access should approve them and wait for the SQL drift check on the PR.

The old `pgdg-cve-scraper.yml` remains as an unscheduled compatibility workflow for the trusted workflow guard.
To stop publishing, disable the catalog maintenance workflow in GitHub Actions.
Leave merged catalog updates in place unless review identifies a correction.

## PR Safe Checks

`pr-safe-checks.yml` runs query-workload and remediation-prompt tests on a disposable, socket-only PostgreSQL instance with `pg_stat_statements` loaded. It also checks that all three installers handle the extension without preload. The workflow needs no database credentials or managed service.

## Pull request validation

- **Local Workflow Tests** (`nixos-local-test.yml`) runs the workflow harnesses for qualifying PRs across PostgreSQL 15 through 19.
- **Managed-Mode Integration** (`neon-integration-pg-matrix.yml`) runs pytest, pgTAP, and `seed_and_validate.py --managed` for qualifying PRs across the same versions.
  It tests the managed SQL path on local PostgreSQL, without connecting to Neon.
- Both matrices run on GitHub-hosted Ubuntu with a disposable PostgreSQL service per job and no repository secrets.
  Both support manual runs.
- **Workflow Security Guard** uses `pull_request_target` for PRs targeting `main`.
  It checks out the base commit and fetches only PR workflow YAML as data.
  Keep CODEOWNERS review for workflow changes.

## Run compatibility tests locally

From the repository root, point `PGFA_PROMPT_TEST_DSN` at a disposable PostgreSQL 19 database.
The full suite requires `pg_stat_statements` in `shared_preload_libraries`.
Leave the extension uninstalled in the test database so the fixtures can create it.
The self-hosted checks expect the configured log directory to exist.

```bash
uv run --frozen pytest -q -rs \
  testing/test_function_installation.py testing/test_view_installation.py \
  testing/test_query_context.py testing/test_agent_prompts.py
```

The Docker/psql cases skip unless `PGFA_SQL_TEST_CONTAINER` names an approved disposable container on the runner.
For no-preload coverage, point the DSN at a separate disposable server without `pg_stat_statements` preloaded and run only these cases:

```bash
uv run --frozen pytest -q -rs \
  testing/test_query_context.py::test_installed_statement_stats_work_without_preload
```

## Workflow Guard cutover

1. Land the guard bootstrap so the base verifier accepts either complete set of DB workflows.
2. Configure an Actions policy exception scoped to `.github/workflows/pr-workflow-guard.yml` only.
   Keep `pull_request_target` blocked for the database workflows.
3. Rebase the DB workflow migration on the bootstrap and run a test PR.
   Confirm the base-controlled guard and both PostgreSQL matrices pass before making **Workflow Security Guard** required again.
   Keep path-filtered matrix jobs out of globally required checks.
4. Remove transitional verifier support once the new DB workflows are on `main`.

Require approval for all external contributors while this public repo has a persistent self-hosted runner.

## Manual: `neon-before-after-validate.yml`

Run **Neon Before/After Validation** from a reviewed ref in Actions.
It uses the self-hosted NixOS runner, the `NEON_API_KEY` secret, and the `NEON_PROJECT_ID` variable.
Pass `change_files` to choose SQL files, or leave it blank to discover SQL files under `migrations/`.
The workflow reports results in the run log and attempts to delete the temporary Neon branch after validation.

Choose `pg19-smoke` to test a separate Neon PostgreSQL 19 project configured in the `NEON_PG19_PROJECT_ID` variable.
Set `NEON_PG19_DATABASE` and `NEON_PG19_ROLE` to the database and role on that project's parent branch.
The existing `NEON_API_KEY` secret must have access to the PG19 project.
The smoke test creates its own temporary branch, verifies the server major, installs the managed view, and checks that it returns a PostgreSQL Version finding.
It does not apply migrations or use the optional branch name.

## Reusable: `managed-db-validate.yml`

`managed-db-validate.yml` installs `pgFirstAid.sql`, recreates `view_pgFirstAid_managed.sql`, runs integration tests including the pgTAP-backed checks, and then runs `testing/seed_and_validate.py --managed` against the same target.

## Supported connection modes

- `direct`: caller passes `pg_host`
- `aws`: resolves host from `aws_db_identifier`
- `gcp`: resolves host from `gcp_project_id` and `gcp_instance_name`

## Required inputs and secrets

Connection details depend on the selected connection mode. The reusable workflow always requires:

- `pg_user`
- `pg_database`
- `pg_password`

Provider-specific auth is optional and only needed when the workflow resolves the host automatically.

## Secret handling

- Passwords are passed through workflow inputs and masked by GitHub Actions
- Avoid printing secret values in custom debug statements
