from pathlib import Path

import pytest

from pgfirstaid_pytest import TestConfig as PgConfig
from pgfirstaid_pytest import connect


@pytest.mark.integration
@pytest.mark.parametrize(
    "sql_file",
    ["pgFirstAid.sql", "view_pgFirstAid.sql", "view_pgFirstAid_managed.sql"],
)
@pytest.mark.parametrize(("major", "fixed_version"), [(17, 170012), (18, 180007)])
def test_backup_advisory_at_fix_boundary(
    config: PgConfig, sql_file: str, major: int, fixed_version: int
) -> None:
    path = Path(__file__).resolve().parents[4] / sql_file
    sql = path.read_text()
    start = sql.index("with issue_data(")
    end = (
        sql.index(";\n-- Return results", start)
        if sql_file == "pgFirstAid.sql"
        else sql.index(")\n) health_results", start)
    )
    # Supply only the version so each boundary runs on any PostgreSQL test server.
    query = sql[start:end].replace("current_setting('server_version_num')", "%s")
    backup_id = f"PG{major}-INCR-BACKUP-STALE-VISIBILITY-MAP-11"
    unrelated_id = f"PG{major}-MEMOIZE-WRONG-RESULTS-10"
    next_major = (major + 1) * 10000
    with connect(config) as conn, conn.cursor() as cur:
        for version in (fixed_version - 1, fixed_version, fixed_version + 1, next_major):
            cur.execute(
                "SELECT object_name, severity, check_name, recommended_action "
                f"FROM ({query}) AS health WHERE object_name IN (%s, %s)",
                (version, backup_id, unrelated_id),
            )
            findings = {
                issue: (severity, name, action)
                for issue, severity, name, action in cur.fetchall()
            }
            if version < fixed_version:
                severity, name, action = findings[backup_id]
                assert (severity, name) == ("MEDIUM", "Known Bug Affecting Your Version")
                assert action.startswith("Upgrade")
                assert "take a new full backup" in action
                assert "subsequent incremental backups" in action
                assert "full backup" not in findings[unrelated_id][2]
            elif version < next_major:
                severity, name, action = findings[backup_id]
                assert (severity, name) == ("INFO", "Incremental Backup Follow-Up")
                assert "take a new full backup" in action
                assert "subsequent incremental backups" in action
                assert not action.startswith("Upgrade")
                assert unrelated_id not in findings
            else:
                assert findings == {}
