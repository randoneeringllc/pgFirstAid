import json
from pathlib import Path

import pytest

from pgfirstaid_pytest import TestConfig as PgConfig
from pgfirstaid_pytest import connect


@pytest.mark.integration
@pytest.mark.parametrize(
    "sql_file",
    ["pgFirstAid.sql", "view_pgFirstAid.sql", "view_pgFirstAid_managed.sql"],
)
def test_version_guidance_in_each_installer(config: PgConfig, sql_file: str) -> None:
    root = Path(__file__).resolve().parents[4]
    sql = (root / sql_file).read_text()
    versions = json.loads((root / "data/postgres_versions.json").read_text())
    major, info = next(
        (major, info) for major, info in versions.items()
        if info["supported"] and info["latest_minor"] > 0
    )
    latest = info["latest_minor"]
    target = int(major) * 10000 + latest
    marker = sql.index("-- GENERATED versions BEGIN")
    start = sql.rindex("\n select", 0, marker)
    row_end = "\n ) as support_status"
    end = sql.index(row_end, marker) + len(row_end)
    query = sql[start:end].replace("current_setting('server_version_num')", "(SELECT num FROM v)")
    with connect(config) as conn, conn.cursor() as cur:
        for version, severity, order, expected in (
            (140025, "HIGH", 2, "PostgreSQL 14 is end of life. Upgrade to a supported major."),
            (target - 1, "INFO", 5, f"Upgrade to PostgreSQL {major}.{latest}"),
            (target, "INFO", 5, "Keep PostgreSQL updated and review configuration settings"),
            (990000, "INFO", 5, "Keep PostgreSQL updated and review configuration settings"),
        ):
            cur.execute(
                f"WITH v(num) AS (VALUES (%s)) "
                f"SELECT severity, severity_order, recommended_action FROM ({query}) AS finding",
                (version,),
            )
            assert cur.fetchone() == (severity, order, expected)
