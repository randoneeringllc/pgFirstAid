# Workflow Notes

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

## PR-driven: `neon-integration-pg-matrix.yml`

Runs the full pgFirstAid validation suite against long-lived Neon projects
on every PR open and push. Matrix covers PG15-18 in parallel on the
self-hosted NixOS runner. Installs `pg_stat_statements`, then
`pgFirstAid.sql` + `view_pgFirstAid_managed.sql`, runs the pytest
integration suite, and finishes with `seed_and_validate.py --managed`.

Fork pull requests skip the privileged job before runner assignment
because the job-level guard evaluates in the base workflow file; only
same-repository pull requests and owner-triggered `workflow_dispatch`
runs reach the self-hosted runner and the Neon secrets.

Required secrets (one set per PG version):
`PG{15,16,17,18}_{HOST,PORT,USER,PASSWORD,DATABASE}`.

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
