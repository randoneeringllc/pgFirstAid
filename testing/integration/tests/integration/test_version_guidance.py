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
    start = sql.rindex("case\n", 0, marker)
    end = sql.index(" end as recommended_action", marker) + len(" end")
    expression = sql[start:end].replace("current_setting('server_version_num')", "v.num")
    assert expression.count("-- GENERATED versions") == 2
    with connect(config) as conn, conn.cursor() as cur:
        for version, expected in (
            (140025, "PostgreSQL 14 is end of life. Upgrade to a supported major."),
            (target - 1, f"Upgrade to PostgreSQL {major}.{latest}"),
            (target, "Keep PostgreSQL updated and review configuration settings"),
            (990000, "Keep PostgreSQL updated and review configuration settings"),
        ):
            cur.execute(f"SELECT {expression} FROM (VALUES (%s)) AS v(num)", (version,))
            assert cur.fetchone() == (expected,)
