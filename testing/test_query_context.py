from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import connection as PgConnection

ROOT = Path(__file__).resolve().parents[1]
INSTALLERS = ["pgFirstAid.sql", "view_pgFirstAid.sql", "view_pgFirstAid_managed.sql"]
QUERY_CHECKS = [
    "Top 10 Queries by Total Execution Time",
    "High Mean Execution Time Queries",
    "Top 10 Queries by Temp Block Spills",
    "Low Cache Hit Ratio Queries",
    "High Runtime Variance Queries",
    "High Calls Low Value Queries",
    "High Rows Per Call Queries",
    "High Shared Block Reads Per Call Queries",
    "Top Queries by WAL Bytes Per Call",
    "Not In With Subquery",
]


@pytest.fixture(params=INSTALLERS)
def context_database(
    request: pytest.FixtureRequest,
) -> Iterator[tuple[PgConnection, str]]:
    dsn = os.getenv("PGFA_PROMPT_TEST_DSN")
    if not dsn and not all(
        os.getenv(key) for key in ("PGHOST", "PGUSER", "PGDATABASE")
    ):
        pytest.skip(
            "Set PGFA_PROMPT_TEST_DSN or PG* for a disposable PostgreSQL database"
        )
    conn = psycopg2.connect(dsn or "")
    try:
        with conn.cursor() as cur:
            schema = f"query_context_{uuid4().hex[:8]}"
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(
                sql.SQL(
                    "SET LOCAL search_path TO {}, pg_temp, public, pg_catalog"
                ).format(sql.Identifier(schema))
            )
            cur.execute(sql.SQL(
                "CREATE EXTENSION IF NOT EXISTS pg_stat_statements WITH SCHEMA {}"
            ).format(sql.Identifier(schema)))
            cur.execute(sql.SQL("ALTER EXTENSION pg_stat_statements SET SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute("ALTER VIEW pg_stat_statements RENAME TO pss_original")
            cur.execute("CREATE TABLE pg_stat_statements (LIKE pss_original)")
        yield conn, request.param
    finally:
        conn.rollback()
        conn.close()


@pytest.fixture(params=INSTALLERS)
def workload_insights_database(request: pytest.FixtureRequest) -> Iterator[tuple[PgConnection, str]]:
    dsn = os.getenv("PGFA_PROMPT_TEST_DSN")
    if not dsn and not all(os.getenv(key) for key in ("PGHOST", "PGUSER", "PGDATABASE")):
        pytest.skip("Set PGFA_PROMPT_TEST_DSN or PG* for a disposable PostgreSQL database")
    conn = psycopg2.connect(dsn or "")
    try:
        yield conn, request.param
    finally:
        conn.rollback()
        conn.close()


def test_workload_insights_preserve_existing_checks_with_older_extension(
    workload_insights_database: tuple[PgConnection, str],
) -> None:
    conn, installer = workload_insights_database
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")
        if cur.fetchone():
            pytest.skip("Requires a disposable database without pg_stat_statements installed")
        cur.execute("SELECT current_setting('shared_preload_libraries')")
        if 'pg_stat_statements' not in cur.fetchone()[0]:
            pytest.skip("The compatibility check requires pg_stat_statements preloaded")
        cur.execute("CREATE SCHEMA workload_compatibility")
        cur.execute("CREATE EXTENSION pg_stat_statements WITH SCHEMA workload_compatibility VERSION '1.9'")
        cur.execute("SELECT count(*) FROM pg_catalog.pg_class")
        cur.execute((ROOT / installer).read_text())
        cur.execute("SELECT check_name FROM pgfirstaid_pg_stat_statements_checks()")
        names = {name for (name,) in cur.fetchall()}
    assert "Query Statistics Coverage" in names
    assert "Top 10 Queries by Total Execution Time" in names
    assert "High Recorded Planning Cost" not in names


def test_workload_coverage_reports_real_query_id_redaction(
    workload_insights_database: tuple[PgConnection, str],
) -> None:
    conn, installer = workload_insights_database
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")
        if cur.fetchone():
            pytest.skip("Requires a disposable database without pg_stat_statements installed")
        cur.execute("SHOW shared_preload_libraries")
        if 'pg_stat_statements' not in cur.fetchone()[0]:
            pytest.skip("The redaction check requires pg_stat_statements preloaded")
        cur.execute("CREATE SCHEMA workload_visibility")
        cur.execute("CREATE EXTENSION pg_stat_statements WITH SCHEMA workload_visibility")
        cur.execute("CREATE ROLE workload_redacted_reader NOLOGIN")
        cur.execute("GRANT USAGE ON SCHEMA workload_visibility TO workload_redacted_reader")
        cur.execute("SELECT count(*) FROM pg_catalog.pg_class")
        cur.execute((ROOT / installer).read_text())
        cur.execute("SET LOCAL ROLE workload_redacted_reader")
        cur.execute("SELECT check_name, object_name, current_value FROM pgfirstaid_pg_stat_statements_checks()")
        findings = cur.fetchall()
    coverage, = [value for name, _, value in findings if name == "Query Statistics Coverage"]
    hidden = coverage.split("hidden_query_ids: ", 1)[1].split(",", 1)[0]
    assert int(hidden) > 0
    assert all("queryid: ," not in identity for _, identity, _ in findings)


def test_installed_statement_stats_work_without_preload(
    workload_insights_database: tuple[PgConnection, str],
) -> None:
    conn, installer = workload_insights_database
    with conn.cursor() as cur:
        cur.execute("SHOW shared_preload_libraries")
        if 'pg_stat_statements' in cur.fetchone()[0]:
            pytest.skip("Requires a disposable server without preloaded pg_stat_statements")
        cur.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        cur.execute((ROOT / installer).read_text())
        cur.execute("""
            SELECT check_name, issue_description FROM pgfirstaid_pg_stat_statements_checks()
            WHERE category = 'Query Health'
        """)
        findings = cur.fetchall()
    assert findings == [("Query Statistics Coverage", "Insufficient data: top-level scope unavailable")]


def test_reset_probes_are_compatible_with_strict_plpgsql_assignments(
    workload_insights_database: tuple[PgConnection, str],
) -> None:
    conn, installer = workload_insights_database
    with conn.cursor() as cur:
        cur.execute("SHOW shared_preload_libraries")
        if 'pg_stat_statements' not in cur.fetchone()[0]:
            pytest.skip("The strict-assignment check requires pg_stat_statements preloaded")
        cur.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        cur.execute("SET LOCAL plpgsql.extra_errors = 'strict_multi_assignment'")
        cur.execute((ROOT / installer).read_text())
        cur.execute("SELECT check_name FROM pgfirstaid_pg_stat_statements_checks()")
        assert ("Query Statistics Coverage",) in cur.fetchall()


def test_workload_insights_without_extension(
    workload_insights_database: tuple[PgConnection, str],
) -> None:
    conn, installer = workload_insights_database
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")
        if cur.fetchone():
            pytest.skip("Requires a disposable database without pg_stat_statements installed")
        cur.execute((ROOT / installer).read_text())
        cur.execute("""
            SELECT count(*) FROM pgfirstaid_pg_stat_statements_checks()
            WHERE category = 'Query Health'
        """)
        assert cur.fetchone() == (0,)


@pytest.fixture
def synthetic_workload(
    workload_insights_database: tuple[PgConnection, str],
) -> tuple[PgConnection, str]:
    conn, installer = workload_insights_database
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")
        if cur.fetchone():
            pytest.skip("Requires a disposable database without pg_stat_statements installed")
        cur.execute("CREATE SCHEMA workload_fixture_stats")
        cur.execute("CREATE EXTENSION pg_stat_statements WITH SCHEMA workload_fixture_stats")
        cur.execute("ALTER VIEW workload_fixture_stats.pg_stat_statements RENAME TO pss_original")
        cur.execute("ALTER VIEW workload_fixture_stats.pg_stat_statements_info RENAME TO pss_info_original")
        cur.execute("CREATE TABLE workload_fixture_stats.pg_stat_statements (LIKE workload_fixture_stats.pss_original)")
        cur.execute("CREATE TABLE workload_fixture_stats.pg_stat_statements_info (LIKE workload_fixture_stats.pss_info_original)")
        cur.execute("SET LOCAL search_path TO public, pg_catalog")
        cur.execute("INSERT INTO workload_fixture_stats.pg_stat_statements_info VALUES (3, now() - interval '10 minutes')")
    return conn, installer


@pytest.mark.parametrize("case", ["observed", "fresh", "unknown", "missing_top_level", "thin", "all_young"])
def test_workload_coverage_uses_installed_schema_and_excludes_nested_and_foreign_rows(
    synthetic_workload: tuple[PgConnection, str], case: str,
) -> None:
    conn, installer = synthetic_workload
    with conn.cursor() as cur:
        cur.execute('''
            INSERT INTO workload_fixture_stats.pg_stat_statements (dbid, userid, toplevel, queryid, calls)
            SELECT oid, 10::oid, true, 101, 15 FROM pg_database WHERE datname = current_database()
            UNION ALL SELECT oid, 10::oid, true, NULL, 10 FROM pg_database WHERE datname = current_database()
            UNION ALL SELECT oid, 10::oid, false, 102, 90 FROM pg_database WHERE datname = current_database()
            UNION ALL SELECT oid, 10::oid, true, 103, 100 FROM pg_database WHERE datname = 'template1'
        ''')
        if case == "fresh":
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements_info SET stats_reset = now()")
        elif case == "unknown":
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements_info DROP COLUMN stats_reset")
        elif case == "missing_top_level":
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements DROP COLUMN toplevel")
        elif case == "thin":
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements SET calls = 1 WHERE toplevel")
        elif case == "all_young":
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements ADD COLUMN IF NOT EXISTS stats_since timestamptz")
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements SET stats_since = now()")
        cur.execute((ROOT / installer).read_text())
        cur.execute("SELECT issue_description, current_value FROM pgfirstaid_pg_stat_statements_checks() WHERE check_name = 'Query Statistics Coverage'")
        row = cur.fetchone()
    assert row is not None
    description, evidence = row
    calls = {"missing_top_level": "unknown", "thin": 2}.get(case, 25)
    assert f"observed_calls: {calls}," in evidence
    assert f"hidden_query_ids: {'unknown' if case == 'missing_top_level' else 1}," in evidence
    if case == "missing_top_level":
        assert "top-level scope unavailable" in description
    if case == "all_young":
        assert "known_young_entries: 2" in evidence
    assert "global_deallocation_events: 3" in evidence
    if case == "observed":
        assert "partially visible" in description
    else:
        assert "Insufficient data" in description
    if case == "unknown":
        assert "global_stats_reset: unknown" in evidence


@pytest.mark.parametrize("case", [
    "observed", "fresh", "unknown", "planning_unmeasured", "planning_absent",
    "planning_mean_absent", "young", "wal_below_share", "reset_during_read",
    "reset_unavailable_after", "usable_calls_19", "usable_calls_20",
])
def test_material_planning_and_total_wal_findings(synthetic_workload: tuple[PgConnection, str], case: str) -> None:
    conn, installer = synthetic_workload
    with conn.cursor() as cur:
        cur.execute('''
            INSERT INTO workload_fixture_stats.pg_stat_statements
              (dbid, userid, toplevel, queryid, query, calls, plans, total_plan_time,
               mean_plan_time, total_exec_time, wal_bytes)
            SELECT d.oid, 10::oid, r.toplevel, r.queryid, 'fixture statement text', r.calls,
                   r.plans, r.plan_ms, r.plan_mean_ms, r.exec_ms, r.wal
            FROM pg_database d
            JOIN (VALUES ('local', true, 101, 1000, 20, 2000, 100, 1000, 104857600),
                         ('local', true, NULL, 1000, 20, 5000, 250, 1000, 83886080),
                         ('local', true, 102, 1000, 19, 4000, 200, 1000, 1048576),
                         ('local', false, 103, 1000, 20, 4000, 200, 1000, 524288000),
                         ('template1', true, 104, 1000, 20, 4000, 200, 1000, 524288000))
                 AS r(dbname, toplevel, queryid, calls, plans, plan_ms, plan_mean_ms, exec_ms, wal)
              ON d.datname = CASE WHEN r.dbname = 'local' THEN current_database() ELSE r.dbname END
        ''')
        if case == "fresh":
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements_info SET stats_reset = now()")
        elif case == "unknown":
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements_info DROP COLUMN stats_reset")
        elif case in {"reset_during_read", "reset_unavailable_after"}:
            cur.execute('''
                ALTER TABLE workload_fixture_stats.pg_stat_statements_info RENAME TO pss_info_fixture;
                CREATE SEQUENCE workload_fixture_stats.fixture_reset;
                CREATE VIEW workload_fixture_stats.pg_stat_statements_info AS
                  SELECT 3::bigint AS dealloc,
                         CASE WHEN nextval('workload_fixture_stats.fixture_reset') = 1
                              THEN now() - interval '10 minutes'
                              ELSE CASE WHEN %s THEN NULL::timestamptz ELSE now() END END AS stats_reset
            ''', (case == "reset_unavailable_after",))
        elif case == "planning_unmeasured":
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements SET plans = 0, total_plan_time = 0")
        elif case == "planning_absent":
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements DROP COLUMN total_plan_time")
        elif case == "planning_mean_absent":
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements DROP COLUMN mean_plan_time")
        elif case == "wal_below_share":
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements SET wal_bytes = wal_bytes * 8 WHERE queryid IS NULL")
        elif case in {"usable_calls_19", "usable_calls_20"}:
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements ADD COLUMN IF NOT EXISTS stats_since timestamptz")
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements SET stats_since = now()")
            cur.execute('''
                UPDATE workload_fixture_stats.pg_stat_statements
                SET calls = %s, stats_since = now() - interval '10 minutes' WHERE queryid = 101
            ''', (19 if case == "usable_calls_19" else 20,))
        elif case == "young":
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements ADD COLUMN IF NOT EXISTS stats_since timestamptz")
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements SET stats_since = now() WHERE queryid = 101")
        cur.execute((ROOT / installer).read_text())
        cur.execute("SHOW pg_stat_statements.track_planning")
        planning_before = cur.fetchone()
        cur.execute("SELECT check_name, object_name, current_value, issue_description FROM pgfirstaid_pg_stat_statements_checks() WHERE check_name IN ('Query Statistics Coverage', 'High Recorded Planning Cost', 'High Total WAL Contribution')")
        all_rows = cur.fetchall()
        rows = [(name, obj, value) for name, obj, value, _ in all_rows if name != 'Query Statistics Coverage']
        if case in {"reset_during_read", "reset_unavailable_after"}:
            coverage, = all_rows
            assert "global_stats_reset_before:" in coverage[2]
            assert "global_stats_reset_after:" in coverage[2]
            if case == "reset_during_read":
                assert "global statistics reset changed" in coverage[3]
            else:
                assert "global_stats_reset_after: unknown" in coverage[2]
                assert "reset continuity unavailable" in coverage[3]
        findings = {name: (obj, value) for name, obj, value in rows}
        assert len(rows) == len(findings)
        cur.execute("SHOW pg_stat_statements.track_planning")
        assert cur.fetchone() == planning_before
    if case in {"fresh", "unknown", "young", "reset_during_read", "reset_unavailable_after", "usable_calls_19"}:
        assert not findings
        return
    if case in {"observed", "planning_mean_absent", "wal_below_share", "usable_calls_20"}:
        identity, evidence = findings["High Recorded Planning Cost"]
        assert "queryid: 101," in identity
        assert "planning_share_pct: 66.67" in evidence
        assert "mean_plan_time_ms: 100.00" in evidence
        assert "fixture statement text" not in evidence
        if case == "observed":
            by_name = {row["check_name"]: row for row in report_rows(conn, installer)}
            for name in ("High Recorded Planning Cost", "High Total WAL Contribution"):
                assert by_name[name]["severity"] == "LOW"
                assert by_name[name]["agent_prompt"]
    else:
        assert "High Recorded Planning Cost" not in findings
    if case == "wal_below_share":
        assert "High Total WAL Contribution" not in findings
        return
    identity, evidence = findings["High Total WAL Contribution"]
    assert "queryid: 101," in identity
    assert "wal_share_pct: 55.25" in evidence
    assert "fixture statement text" not in evidence


@pytest.mark.parametrize("case", ["observed", "zero_total", "missing_top_level", "reset_extrema", "missing_extrema"])
def test_execution_share_and_variance_range(synthetic_workload: tuple[PgConnection, str], case: str) -> None:
    conn, installer = synthetic_workload
    with conn.cursor() as cur:
        cur.execute('''
            INSERT INTO workload_fixture_stats.pg_stat_statements
              (dbid, userid, toplevel, queryid, query, calls, total_exec_time,
               mean_exec_time, stddev_exec_time, min_exec_time, max_exec_time, rows)
            SELECT d.oid, 10::oid, n <> 14, case when n = 13 then NULL else n end,
                   'fixture query', 20, case when n = 14 then 10000 else 100 end,
                   5, 10, 0.5, 30, 20
            FROM pg_database d CROSS JOIN generate_series(1,14) n
            WHERE d.datname = current_database()
        ''')
        if case == "zero_total":
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements SET total_exec_time = 0")
        elif case == "missing_top_level":
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements DROP COLUMN toplevel")
        elif case == "reset_extrema":
            cur.execute("UPDATE workload_fixture_stats.pg_stat_statements SET min_exec_time = 0, max_exec_time = 0")
        elif case == "missing_extrema":
            cur.execute("ALTER TABLE workload_fixture_stats.pg_stat_statements DROP COLUMN max_exec_time")
        cur.execute((ROOT / installer).read_text())
        cur.execute("SELECT check_name, object_name, current_value FROM pgfirstaid_pg_stat_statements_checks() WHERE check_name IN ('Top 10 Queries by Total Execution Time', 'High Runtime Variance Queries')")
        findings = cur.fetchall()
    assert all("queryid: ," not in identity for _, identity, _ in findings)
    ranked = [(identity, text) for check, identity, text in findings if check.startswith("Top 10 Queries")]
    assert len(ranked) == 10
    if case not in {"zero_total", "missing_top_level"}:
        assert all("tracked_exec_time_share_pct: 7.69" in text for _, text in ranked)
        assert not any("queryid: 14," in identity or "queryid: ," in identity for identity, _ in ranked)
    else:
        assert all("tracked_exec_time_share_pct" not in text for _, text in ranked)
    variance = [text for check, _, text in findings if check == "High Runtime Variance Queries"]
    assert variance
    if case in {"reset_extrema", "missing_extrema"}:
        assert all("observed_min_exec_time_ms" not in text for text in variance)
    else:
        assert all("observed_min_exec_time_ms: 0.50" in text and "observed_max_exec_time_ms: 30.00" in text for text in variance)


@pytest.mark.parametrize("case", ["both", "zero", "missing", "null", "unreadable"])
def test_variance_includes_plan_counts_only_when_available(
    synthetic_workload: tuple[PgConnection, str], case: str,
) -> None:
    conn, installer = synthetic_workload
    counts = (0, 0) if case == "zero" else (7, None if case == "null" else 13)
    with conn.cursor() as cur:
        cur.execute("""
            ALTER TABLE workload_fixture_stats.pg_stat_statements
                ADD COLUMN IF NOT EXISTS generic_plan_calls bigint,
                ADD COLUMN IF NOT EXISTS custom_plan_calls bigint;
        """)
        cur.execute("""
            INSERT INTO workload_fixture_stats.pg_stat_statements
              (dbid, userid, toplevel, queryid, query, calls, total_exec_time,
               mean_exec_time, stddev_exec_time, generic_plan_calls, custom_plan_calls)
            SELECT oid, 10::oid, true, 101, 'variance fixture', 20, 100, 5, 10, %s, %s
            FROM pg_database WHERE datname = current_database()
        """, counts)
        if case == "missing":
            cur.execute("""
                ALTER TABLE workload_fixture_stats.pg_stat_statements
                DROP COLUMN custom_plan_calls
            """)
        cur.execute((ROOT / installer).read_text())
        if case == "unreadable":
            cur.execute("""
                CREATE ROLE plan_counts_reader NOLOGIN;
                GRANT USAGE ON SCHEMA workload_fixture_stats TO plan_counts_reader;
                GRANT SELECT (dbid, userid, toplevel, queryid, query, calls, total_exec_time,
                              mean_exec_time, stddev_exec_time, generic_plan_calls)
                ON workload_fixture_stats.pg_stat_statements TO plan_counts_reader;
                SET LOCAL ROLE plan_counts_reader;
            """)
        cur.execute("""
            SELECT severity, current_value FROM pgfirstaid_pg_stat_statements_checks()
            WHERE check_name = 'High Runtime Variance Queries'
        """)
        (severity, evidence), = cur.fetchall()
    assert severity == "MEDIUM"
    if case in {"both", "zero"}:
        assert f"generic_plan_calls: {counts[0]}, custom_plan_calls: {counts[1]}" in evidence
    else:
        assert "generic_plan_calls:" not in evidence
        assert "custom_plan_calls:" not in evidence


@pytest.mark.parametrize("access", ["no_schema", "column_grants", "no_userid"])
def test_restricted_statement_stats_preserve_compatible_findings(
    synthetic_workload: tuple[PgConnection, str], access: str,
) -> None:
    conn, installer = synthetic_workload
    with conn.cursor() as cur:
        cur.execute('''
            INSERT INTO workload_fixture_stats.pg_stat_statements
              (dbid, userid, toplevel, queryid, query, calls, mean_exec_time, total_exec_time)
            SELECT oid, 10::oid, true, 101, 'fixture', 25, 200, 5000
            FROM pg_database WHERE datname = current_database()
        ''')
        cur.execute((ROOT / installer).read_text())
        cur.execute("CREATE ROLE workload_fixture_reader NOLOGIN")
        if access != "no_schema":
            cur.execute("GRANT USAGE ON SCHEMA workload_fixture_stats TO workload_fixture_reader")
            cur.execute('''
                GRANT SELECT (dbid, toplevel, queryid, query, calls, mean_exec_time, total_exec_time)
                ON workload_fixture_stats.pg_stat_statements TO workload_fixture_reader;
                GRANT SELECT (stats_reset) ON workload_fixture_stats.pg_stat_statements_info TO workload_fixture_reader
            ''')
            if access == "column_grants":
                cur.execute("GRANT SELECT (userid) ON workload_fixture_stats.pg_stat_statements TO workload_fixture_reader")
        cur.execute("SET LOCAL ROLE workload_fixture_reader")
        cur.execute("""
            SELECT check_name, current_value, issue_description
            FROM pgfirstaid_pg_stat_statements_checks() WHERE category = 'Query Health'
        """)
        findings = {name: (value, description) for name, value, description in cur.fetchall()}
    if access != "no_schema":
        coverage, description = findings["Query Statistics Coverage"]
        if access == "column_grants":
            assert "High Mean Execution Time Queries" in findings
        else:
            assert "High Mean Execution Time Queries" not in findings
            assert "Statement attribution unavailable" in description
            assert "hidden_query_ids: 0" in coverage
        assert "observed_calls: 25" in coverage
        assert "global_stats_reset: unknown" not in coverage
        assert "global_deallocation_events: unknown" in coverage
    else:
        assert not findings


def test_execution_ranking_formats_only_limited_previews(synthetic_workload: tuple[PgConnection, str]) -> None:
    conn, installer = synthetic_workload
    source = (ROOT / installer).read_text()
    prefix = source[:source.index("'Top 10 Queries by Total Execution Time' as check_name")]
    start = prefix.rindex("$statement$\n") + len("$statement$\n")
    query = source[start:source.index("\n$statement$", start)]
    query = query.replace("@statement_stats@", "workload_fixture_stats.pg_stat_statements")
    query = query.replace("@optional_toplevel@", "p.toplevel")
    with conn.cursor() as cur:
        cur.execute('''
            INSERT INTO workload_fixture_stats.pg_stat_statements
              (dbid, userid, toplevel, queryid, query, calls, total_exec_time, mean_exec_time, rows)
            SELECT d.oid, 10::oid, true, n, repeat('fixture query ', 600), 20, n * 100, 5, 20
            FROM pg_database d CROSS JOIN generate_series(1,30) n
            WHERE d.datname = current_database()
        ''')
        cur.execute("EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON) " + query)
        root = cur.fetchone()[0][0]["Plan"]
    pending = [root]
    preview_counts = []
    while pending:
        plan = pending.pop()
        if any("regexp_replace" in output for output in plan.get("Output", ())):
            preview_counts.append(plan["Actual Rows"])
        pending.extend(plan.get("Plans", ()))
    assert root["Actual Rows"] == 10
    assert preview_counts and max(preview_counts) == 10


@pytest.mark.parametrize("case", ["eligible", "missing", "restricted"])
def test_autovacuum_priority_report(
    workload_insights_database: tuple[PgConnection, str], case: str,
) -> None:
    conn, installer = workload_insights_database
    with conn.cursor() as cur:
        cur.execute("SELECT NOT EXISTS (SELECT FROM pg_extension WHERE extname = 'pg_stat_statements')")
        assert cur.fetchone() == (True,)
        cur.execute("""
            CREATE SCHEMA priority_fixture;
            CREATE TABLE priority_fixture.pg_stat_autovacuum_scores AS
            SELECT n::oid AS relid, 'fixture'::name AS schemaname,
                   ('table_' || n)::name AS relname,
                   CASE WHEN n = 13 THEN 99 WHEN n = 12 THEN 10 ELSE 5 END::float8 AS score,
                   2::float8 AS xid_score, 3::float8 AS mxid_score,
                   4::float8 AS vacuum_score, 5::float8 AS vacuum_insert_score,
                   6::float8 AS analyze_score,
                   n <= 11 AS do_vacuum, n = 12 AS do_analyze,
                   n = 1 AS for_wraparound
            FROM generate_series(1, 13) n;
        """)
        catalog = "priority_fixture.pg_stat_autovacuum_scores"
        if case == "missing":
            catalog = "priority_fixture.missing_scores"
        cur.execute((ROOT / installer).read_text().replace(
            "pg_catalog.pg_stat_autovacuum_scores", catalog,
        ))
        if case == "restricted":
            cur.execute("""
                CREATE ROLE priority_fixture_reader NOLOGIN;
                GRANT USAGE ON SCHEMA priority_fixture TO priority_fixture_reader;
                GRANT pg_monitor, pg_read_server_files TO priority_fixture_reader;
                GRANT EXECUTE ON FUNCTION pg_catalog.pg_ls_dir(text),
                    pg_catalog.pg_stat_file(text) TO priority_fixture_reader;
            """)
            if installer != "pgFirstAid.sql":
                cur.execute("GRANT SELECT ON v_pgfirstaid TO priority_fixture_reader")
            cur.execute("SET LOCAL ROLE priority_fixture_reader")
    rows = report_rows(conn, installer)
    findings = {row["object_name"]: row for row in rows
                if row["check_name"] == "Autovacuum Priority"}
    assert any(row["check_name"] == "PostgreSQL Version" for row in rows)
    if case != "eligible":
        assert not findings
        return
    assert list(findings) == ["fixture.table_12", *(f"fixture.table_{n}" for n in range(1, 10))]
    assert "do_analyze: true" in findings["fixture.table_12"]["current_value"]
    assert all(row["severity"] == "INFO" for row in findings.values())
    evidence = findings["fixture.table_1"]["current_value"]
    assert "vacuum_insert_score: 5" in evidence
    assert "for_wraparound: true" in evidence


def test_pg19_catalog_checks_run_as_monitor(
    workload_insights_database: tuple[PgConnection, str],
) -> None:
    conn, installer = workload_insights_database
    if conn.server_version < 190000:
        pytest.skip("Requires PostgreSQL 19 catalog signals")
    with conn.cursor() as cur:
        cur.execute((ROOT / installer).read_text())
        cur.execute("""
            CREATE ROLE pgfa_catalog_monitor NOLOGIN;
            GRANT pg_monitor TO pgfa_catalog_monitor;
            SET LOCAL ROLE pgfa_catalog_monitor;
            SELECT count(*) FROM pg_catalog.pg_stat_autovacuum_scores;
        """)
        assert cur.fetchone()[0] > 0
        cur.execute("""
            SELECT count(st.sync_seq_error_count)
            FROM pg_catalog.pg_stat_subscription_stats st
            JOIN pg_catalog.pg_subscription s ON s.oid = st.subid
            WHERE s.subdbid = (SELECT oid FROM pg_database WHERE datname = current_database());
        """)
        cur.execute("""
            SELECT count(*) FROM pgfirstaid_pg_stat_statements_checks()
            WHERE check_name = 'Autovacuum Priority';
        """)
        assert cur.fetchone()[0] <= 10


@pytest.mark.parametrize("case", ["recorded", "missing_column"])
def test_sequence_sync_errors_are_scoped_to_report_database(
    workload_insights_database: tuple[PgConnection, str], case: str,
) -> None:
    conn, installer = workload_insights_database
    with conn.cursor() as cur:
        cur.execute("SELECT NOT EXISTS (SELECT FROM pg_extension WHERE extname = 'pg_stat_statements')")
        assert cur.fetchone() == (True,)
        cur.execute("""
            CREATE SCHEMA sequence_fixture;
            CREATE TABLE sequence_fixture.pg_stat_subscription_stats AS
            SELECT n::oid AS subid, n::bigint AS sync_seq_error_count,
                   '2026-01-03 04:05:06+00'::timestamptz AS stats_reset
            FROM generate_series(0, 2) n;
            CREATE TABLE sequence_fixture.pg_subscription AS
            SELECT n::oid AS oid, ('fixture_' || n)::name AS subname,
                   CASE WHEN n = 2 THEN 0::oid ELSE d.oid END AS subdbid
            FROM pg_database d CROSS JOIN generate_series(0, 2) n
            WHERE d.datname = current_database();
        """)
        if case == "missing_column":
            cur.execute("""
                ALTER TABLE sequence_fixture.pg_stat_subscription_stats
                DROP COLUMN sync_seq_error_count
            """)
        source = (ROOT / installer).read_text()
        for relation in ("pg_stat_subscription_stats", "pg_subscription"):
            source = source.replace(f"pg_catalog.{relation}", f"sequence_fixture.{relation}")
        cur.execute(source)
    findings = [row for row in report_rows(conn, installer)
                if row["check_name"] == "Logical Sequence Synchronization Errors"]
    if case == "missing_column":
        assert not findings
        return
    finding, = findings
    assert finding["category"] == "Replication Health"
    assert finding["object_name"] == "fixture_1"
    assert "sync_seq_error_count: 1" in finding["current_value"]
    assert "stats_reset: 2026-01-03 04:05:06" in finding["current_value"]
    assert finding["agent_prompt"]


def report_rows(conn: PgConnection, installer: str) -> list[dict[str, str]]:
    target = "pg_firstaid()" if installer == "pgFirstAid.sql" else "v_pgfirstaid"
    with conn.cursor() as cur:
        cur.execute(f"SELECT * FROM {target}")
        columns = [column.name for column in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


@pytest.fixture
def query_workload(
    context_database: tuple[PgConnection, str],
) -> tuple[PgConnection, str, int, str, list[tuple[int, str]]]:
    conn, installer = context_database
    roles = []
    with conn.cursor() as cur:
        cur.execute(
            "SELECT oid, quote_ident(datname) FROM pg_database "
            "WHERE datname = current_database()"
        )
        dbid, database = cur.fetchone()
        cur.execute(
            "SELECT oid FROM pg_database WHERE datname <> current_database() LIMIT 1"
        )
        foreign_dbid = cur.fetchone()[0]
        for label in ['Query Role "one"', "Query.Role two"]:
            role = f"{label} {uuid4().hex[:8]}"
            cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
            cur.execute("SELECT oid FROM pg_roles WHERE rolname = %s", (role,))
            roles.append((cur.fetchone()[0], role))
        for userid, _ in roles:
            for profile in (0, 1):
                for foreign in range(13):
                    # Foreign rows fill each top ten unless filtering happens first.
                    scale = 100 + foreign if foreign else 1
                    queryid = (
                        5500551 + profile
                        if foreign <= 1
                        else 5500600 + foreign * 2 + profile
                    )
                    calls = 6000 * scale
                    cur.execute(
                        "INSERT INTO pg_stat_statements "
                        "(dbid, userid, queryid, query, calls, total_exec_time, "
                        "mean_exec_time, stddev_exec_time, rows, temp_blks_read, "
                        "temp_blks_written, shared_blks_hit, "
                        "shared_blks_read, wal_bytes) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, "
                        "%s, %s, %s, %s, %s, %s, %s)",
                        (
                            foreign_dbid if foreign else dbid,
                            userid,
                            queryid,
                            "SELECT 'foreign' WHERE 1 NOT IN (SELECT NULL)"
                            if foreign
                            else "SELECT 'local' WHERE 1 NOT IN (SELECT NULL)",
                            calls,
                            9000000 * scale,
                            200 * scale if profile == 0 else 1,
                            10000 * scale,
                            calls * 20000 * scale if profile == 0 else calls,
                            200 * scale,
                            300 * scale,
                            0 if foreign else 100,
                            calls * 2000 * scale,
                            calls * 2000000 * scale,
                        ),
                    )
        cur.execute((ROOT / installer).read_text())
    return conn, installer, dbid, database, roles


@pytest.mark.parametrize("check_name", QUERY_CHECKS)
def test_query_findings_scope_database_before_ranking(
    query_workload: tuple[PgConnection, str, int, str, list[tuple[int, str]]],
    check_name: str,
) -> None:
    conn, installer, _, _, _ = query_workload
    with conn.cursor() as cur:
        cur.execute(
            "SELECT current_value FROM pgfirstaid_pg_stat_statements_checks() "
            "WHERE check_name = %s",
            (check_name,),
        )
        helper_evidence = [row[0] for row in cur.fetchall()]
    assert helper_evidence, check_name
    assert all(
        "'local'" in value and "'foreign'" not in value for value in helper_evidence
    )
    rows = [
        row for row in report_rows(conn, installer) if row["check_name"] == check_name
    ]
    assert rows, check_name
    assert all("'local'" in row["current_value"] for row in rows)


@pytest.mark.parametrize("check_name", QUERY_CHECKS)
def test_query_findings_distinguish_colliding_user_queryids(
    query_workload: tuple[PgConnection, str, int, str, list[tuple[int, str]]],
    check_name: str,
) -> None:
    conn, installer, dbid, database, roles = query_workload
    rows = [
        row for row in report_rows(conn, installer) if row["check_name"] == check_name
    ]
    for userid, role in roles:
        expected_context = (
            f"dbid: {dbid}, database: {database}, "
            f"userid: {userid}, role: {sql.Identifier(role).as_string(conn)}"
        )
        matches = [row for row in rows if expected_context in row["object_name"]]
        assert matches, (check_name, expected_context, rows)
        for row in matches:
            assert row["object_name"].startswith("queryid: ")
            assert json.dumps(row["object_name"]) in row["agent_prompt"]
    assert len({row["object_name"] for row in rows}) == len(rows)


def test_blocked_and_blocking_findings_keep_both_session_identities(
    context_database: tuple[PgConnection, str],
) -> None:
    conn, installer = context_database
    with conn.cursor() as cur:
        # Catalog shadows avoid creating live locks or cancelling another backend.
        cur.execute("CREATE TABLE pg_stat_activity (LIKE pg_catalog.pg_stat_activity)")
        cur.execute("CREATE TABLE pg_locks (LIKE pg_catalog.pg_locks)")
        cur.execute(
            "SELECT datname FROM pg_database "
            "WHERE datname <> current_database() LIMIT 1"
        )
        foreign_database = cur.fetchone()[0]
        role = f'Blocking "Role" {uuid4().hex[:8]}'
        cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        cur.execute(
            "INSERT INTO pg_stat_activity "
            "(pid, datname, usename, backend_start, query_start, query, state) VALUES "
            "(55001, current_database(), current_user, "
            "'2026-01-01 01:02:03+00', now(), 'SELECT blocked', 'active'), "
            "(55002, %s, %s, '2026-01-02 04:05:06+00', now(), "
            "'SELECT blocking', 'active')",
            (foreign_database, role),
        )
        cur.execute(
            "INSERT INTO pg_locks (pid, transactionid, granted) VALUES "
            "(55001, '12345'::xid, false), (55002, '12345'::xid, true)"
        )
        cur.execute((ROOT / installer).read_text())
        cur.execute("SELECT quote_ident(current_database()), quote_ident(current_user)")
        database, user = cur.fetchone()
    rows = [
        row
        for row in report_rows(conn, installer)
        if row["check_name"] == "Current Blocked/Blocking Queries"
    ]
    assert len(rows) == 1
    row = rows[0]
    for side, evidence, db, username, pid, started in [
        ("Blocked", row["object_name"], database, user, "55001", "2026-01-01 01:02:03"),
        (
            "Blocking",
            row["current_value"],
            foreign_database,
            sql.Identifier(role).as_string(conn),
            "55002",
            "2026-01-02 04:05:06",
        ),
    ]:
        assert f"{side} PID: {pid}" in evidence
        assert f"database: {db}" in evidence
        assert f"role: {username}" in evidence
        assert f"backend_start: {started}" in evidence
        assert json.dumps(evidence) in row["agent_prompt"]


def test_idle_connection_prompt_keeps_its_actual_database_and_backend(
    context_database: tuple[PgConnection, str],
) -> None:
    conn, installer = context_database
    with conn.cursor() as cur:
        cur.execute("CREATE TABLE pg_stat_activity (LIKE pg_catalog.pg_stat_activity)")
        cur.execute(
            "SELECT datname, quote_ident(datname) FROM pg_database "
            "WHERE datname <> current_database() LIMIT 1"
        )
        database, quoted_database = cur.fetchone()
        cur.execute(
            "INSERT INTO pg_stat_activity "
            "(pid, datname, usename, backend_start, state_change, state) VALUES "
            "(55003, %s, 'Idle Role', '2026-01-03 04:05:06+00', "
            "now() - interval '2 hours', 'idle')",
            (database,),
        )
        cur.execute((ROOT / installer).read_text())
    rows = [
        row
        for row in report_rows(conn, installer)
        if row["check_name"] == "Idle Connections Over 1 Hour"
    ]
    assert len(rows) == 1
    row = rows[0]
    assert f"database: {quoted_database}" in row["object_name"]
    assert '"Idle Role"' in row["object_name"]
    assert "backend_start: 2026-01-03 04:05:06" in row["current_value"]
    assert json.dumps(row["object_name"]) in row["agent_prompt"]
    assert json.dumps(row["current_value"]) in row["agent_prompt"]


def _postgres_server_bin_dir() -> Path | None:
    candidates: list[Path] = []
    for name in ("initdb", "pg_ctl"):
        found = shutil.which(name)
        if found is not None:
            candidates.append(Path(found).resolve().parent)
    candidates.extend(sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True))
    for candidate in candidates:
        if (candidate / "initdb").is_file() and (candidate / "pg_ctl").is_file():
            return candidate
    return None


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def log_directory_cluster(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, int, str, Path]]:
    bin_dir = _postgres_server_bin_dir()
    if bin_dir is None:
        pytest.skip("PostgreSQL server binaries (initdb, pg_ctl) are required")
    base = tmp_path_factory.mktemp("pgfa_logdir")
    data_dir = base / "data"
    sock_dir = base / "sock"
    sock_dir.mkdir()
    port = _free_tcp_port()
    user = "pgfa_super"
    subprocess.run(
        [
            str(bin_dir / "initdb"),
            "-D",
            str(data_dir),
            "-U",
            user,
            "--no-locale",
            "--encoding=UTF8",
            "-A",
            "trust",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    options = (
        f"-c listen_addresses='' -k {shlex.quote(str(sock_dir))} "
        f"-p {port} -c timezone=UTC -c logging_collector=off"
    )
    subprocess.run(
        [
            str(bin_dir / "pg_ctl"),
            "-D",
            str(data_dir),
            "-l",
            str(base / "postgres.log"),
            "-o",
            options,
            "-w",
            "start",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        yield str(sock_dir), port, user, data_dir
    finally:
        subprocess.run(
            [str(bin_dir / "pg_ctl"), "-D", str(data_dir), "-m", "fast", "-w", "stop"],
            check=True,
            capture_output=True,
            text=True,
        )


def _connect_isolated_schema(
    cluster: tuple[str, int, str, Path], schema: str
) -> PgConnection:
    host, port, user, _ = cluster
    conn = psycopg2.connect(host=host, port=port, user=user, dbname="postgres")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        cur.execute(
            sql.SQL("SET search_path TO {}, public, pg_catalog").format(
                sql.Identifier(schema)
            )
        )
    return conn


def _assert_unavailable_log_size(
    rows: list[dict[str, str]], collector: str = "off"
) -> None:
    log_rows = [
        row for row in rows if row["check_name"] == "Size of ALL Logfiles combined"
    ]
    assert len(log_rows) == 1
    row = log_rows[0]
    assert row["severity"] == "INFO"
    assert "log directory unavailable" in row["current_value"].lower()
    assert "journalctl" in row["recommended_action"]
    if collector == "off":
        assert "logging_collector = on" in row["recommended_action"]
    else:
        assert "logging_collector = on" not in row["recommended_action"]
        assert "log_directory" in row["recommended_action"]


def _rows_as_role(
    cluster: tuple[str, int, str, Path],
    role: str,
    schema: str,
    installer: str,
) -> list[dict[str, str]]:
    reader_conn = psycopg2.connect(
        host=cluster[0], port=cluster[1], user=cluster[2], dbname="postgres"
    )
    reader_conn.autocommit = True
    try:
        with reader_conn.cursor() as cur:
            cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
            cur.execute(
                sql.SQL("SET search_path TO {}, public, pg_catalog").format(
                    sql.Identifier(schema)
                )
            )
        return report_rows(reader_conn, installer)
    finally:
        reader_conn.close()


def _wait_for_log_directory_setting(conn: PgConnection, expected: str) -> None:
    deadline = time.monotonic() + 10
    with conn.cursor() as cur:
        while time.monotonic() < deadline:
            cur.execute("SELECT pg_reload_conf()")
            cur.execute("SHOW log_directory")
            if cur.fetchone() == (expected,):
                return
            time.sleep(0.1)
    raise AssertionError(f"log_directory did not reload to {expected!r}")


@pytest.mark.parametrize("installer", INSTALLERS)
def test_log_size_check_handles_missing_log_directory(
    log_directory_cluster: tuple[str, int, str, Path], installer: str,
) -> None:
    schema = f"log_missing_{uuid4().hex[:8]}"
    conn = _connect_isolated_schema(log_directory_cluster, schema)
    role = f"log_reader_{uuid4().hex[:8]}"
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW logging_collector")
            assert cur.fetchone() == ("off",)
            assert not (log_directory_cluster[3] / "log").exists()
            cur.execute((ROOT / installer).read_text())
            rows = report_rows(conn, installer)
            assert any(r["check_name"] == "PostgreSQL Version" for r in rows)
            if installer == "view_pgFirstAid_managed.sql":
                log_rows = [
                    r for r in rows
                    if r["check_name"] == "Size of ALL Logfiles combined"
                ]
                assert len(log_rows) == 1
            else:
                _assert_unavailable_log_size(rows)
            cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
            cur.execute(
                sql.SQL("GRANT pg_read_server_files, pg_monitor TO {}").format(
                    sql.Identifier(role)
                )
            )
            cur.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(role)
                )
            )
            cur.execute(
                sql.SQL(
                    "GRANT EXECUTE ON FUNCTION pg_catalog.pg_ls_dir(text), "
                    "pg_catalog.pg_stat_file(text) TO {}"
                ).format(sql.Identifier(role))
            )
            if installer == "pgFirstAid.sql":
                cur.execute(
                    sql.SQL("GRANT EXECUTE ON FUNCTION pg_firstaid() TO {}").format(
                        sql.Identifier(role)
                    )
                )
            else:
                cur.execute(
                    sql.SQL("GRANT SELECT ON v_pgfirstaid TO {}").format(
                        sql.Identifier(role)
                    )
                )
        reader_conn = psycopg2.connect(
            host=log_directory_cluster[0],
            port=log_directory_cluster[1],
            user=log_directory_cluster[2],
            dbname="postgres",
        )
        reader_conn.autocommit = True
        try:
            with reader_conn.cursor() as cur:
                cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
                cur.execute(
                    sql.SQL("SET search_path TO {}, public, pg_catalog").format(
                        sql.Identifier(schema)
                    )
                )
            reader_rows = report_rows(reader_conn, installer)
        finally:
            reader_conn.close()
        if installer != "view_pgFirstAid_managed.sql":
            _assert_unavailable_log_size(reader_rows)
    finally:
        conn.close()


@pytest.mark.parametrize("installer", ["pgFirstAid.sql", "view_pgFirstAid.sql"])
@pytest.mark.parametrize("path_kind", ["regular_file", "parent_regular_file"])
def test_log_size_check_handles_non_directory_log_path(
    log_directory_cluster: tuple[str, int, str, Path],
    installer: str,
    path_kind: str,
) -> None:
    schema = f"log_file_{uuid4().hex[:8]}"
    conn = _connect_isolated_schema(log_directory_cluster, schema)
    file_path = log_directory_cluster[3] / f"not-a-directory-{uuid4().hex[:8]}"
    file_path.write_text("not a directory")
    log_path = (
        str(file_path)
        if path_kind == "regular_file"
        else f"{file_path}/child"
    )
    try:
        with conn.cursor() as cur:
            cur.execute((ROOT / installer).read_text())
            cur.execute(
                sql.SQL("ALTER SYSTEM SET log_directory = {}").format(
                    sql.Literal(log_path)
                )
            )
        _wait_for_log_directory_setting(conn, log_path)
        rows = report_rows(conn, installer)
        assert any(r["check_name"] == "PostgreSQL Version" for r in rows)
        _assert_unavailable_log_size(rows)
    finally:
        with conn.cursor() as cur:
            cur.execute("ALTER SYSTEM RESET log_directory")
        _wait_for_log_directory_setting(conn, "log")
        conn.close()


@pytest.fixture(scope="module")
def log_collector_on_cluster(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, int, str, Path]]:
    bin_dir = _postgres_server_bin_dir()
    if bin_dir is None:
        pytest.skip("PostgreSQL server binaries (initdb, pg_ctl) are required")
    base = tmp_path_factory.mktemp("pgfa_logdir_on")
    data_dir = base / "data"
    sock_dir = base / "sock"
    sock_dir.mkdir()
    port = _free_tcp_port()
    user = "pgfa_super"
    subprocess.run(
        [
            str(bin_dir / "initdb"),
            "-D",
            str(data_dir),
            "-U",
            user,
            "--no-locale",
            "--encoding=UTF8",
            "-A",
            "trust",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    options = (
        f"-c listen_addresses='' -k {shlex.quote(str(sock_dir))} "
        f"-p {port} -c timezone=UTC -c logging_collector=on"
    )
    subprocess.run(
        [
            str(bin_dir / "pg_ctl"),
            "-D",
            str(data_dir),
            "-l",
            str(base / "postgres.log"),
            "-o",
            options,
            "-w",
            "start",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        yield str(sock_dir), port, user, data_dir
    finally:
        subprocess.run(
            [str(bin_dir / "pg_ctl"), "-D", str(data_dir), "-m", "fast", "-w", "stop"],
            check=True,
            capture_output=True,
            text=True,
        )


@pytest.mark.parametrize("installer", ["pgFirstAid.sql", "view_pgFirstAid.sql"])
def test_log_size_check_keeps_previous_grants(
    log_directory_cluster: tuple[str, int, str, Path], installer: str,
) -> None:
    schema = f"log_upgrade_{uuid4().hex[:8]}"
    role = f"legacy_file_reader_{uuid4().hex[:8]}"
    conn = _connect_isolated_schema(log_directory_cluster, schema)
    healthy_dir = (
        log_directory_cluster[3].parent / f"logs_{uuid4().hex[:8]}"
    )
    healthy_dir.mkdir()
    (healthy_dir / "a.log").write_bytes(b"a" * (1024 * 1024))
    (healthy_dir / "b.log").write_bytes(b"b" * (512 * 1024))
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
            cur.execute(
                sql.SQL(
                    "GRANT pg_monitor, pg_read_server_files TO {}"
                ).format(sql.Identifier(role))
            )
            cur.execute(
                sql.SQL(
                    "GRANT EXECUTE ON FUNCTION pg_catalog.pg_ls_dir(text), "
                    "pg_catalog.pg_stat_file(text) TO {}"
                ).format(sql.Identifier(role))
            )
            cur.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                (role, "pg_catalog.pg_stat_file(text, boolean)"),
            )
            assert cur.fetchone() == (False,)
            cur.execute((ROOT / installer).read_text())
            cur.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(role)
                )
            )
            if installer == "pgFirstAid.sql":
                cur.execute(
                    sql.SQL("GRANT EXECUTE ON FUNCTION pg_firstaid() TO {}").format(
                        sql.Identifier(role)
                    )
                )
            else:
                cur.execute(
                    sql.SQL("GRANT SELECT ON v_pgfirstaid TO {}").format(
                        sql.Identifier(role)
                    )
                )
            cur.execute(
                sql.SQL("ALTER SYSTEM SET log_directory = {}").format(
                    sql.Literal(str(healthy_dir))
                )
            )
        _wait_for_log_directory_setting(conn, str(healthy_dir))
        rows = _rows_as_role(log_directory_cluster, role, schema, installer)
        log_rows = [
            r for r in rows if r["check_name"] == "Size of ALL Logfiles combined"
        ]
        assert len(log_rows) == 1
        assert log_rows[0]["current_value"] == "1.50 MB"

        with conn.cursor() as cur:
            cur.execute((ROOT / installer).read_text())
        rows_after_upgrade = _rows_as_role(
            log_directory_cluster, role, schema, installer
        )
        log_rows_upgrade = [
            r
            for r in rows_after_upgrade
            if r["check_name"] == "Size of ALL Logfiles combined"
        ]
        assert len(log_rows_upgrade) == 1
        assert log_rows_upgrade[0]["current_value"] == "1.50 MB"

        missing_path = str(
            log_directory_cluster[3].parent / f"missing_{uuid4().hex[:8]}"
        )
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("ALTER SYSTEM SET log_directory = {}").format(
                    sql.Literal(missing_path)
                )
            )
        _wait_for_log_directory_setting(conn, missing_path)
        missing_rows = _rows_as_role(
            log_directory_cluster, role, schema, installer
        )
        _assert_unavailable_log_size(missing_rows, collector="off")
        assert any(
            r["check_name"] == "PostgreSQL Version" for r in missing_rows
        )
    finally:
        with conn.cursor() as cur:
            cur.execute("ALTER SYSTEM RESET log_directory")
        _wait_for_log_directory_setting(conn, "log")
        conn.close()
        (healthy_dir / "a.log").unlink()
        (healthy_dir / "b.log").unlink()
        healthy_dir.rmdir()


def test_log_size_insufficient_privilege_keeps_existing_row(
    log_directory_cluster: tuple[str, int, str, Path],
) -> None:
    schema = f"log_noperm_{uuid4().hex[:8]}"
    role = f"log_no_files_{uuid4().hex[:8]}"
    conn = _connect_isolated_schema(log_directory_cluster, schema)
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
            cur.execute(
                sql.SQL("GRANT pg_monitor TO {}").format(sql.Identifier(role))
            )
            cur.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(role)
                )
            )
            cur.execute((ROOT / "pgFirstAid.sql").read_text())
            cur.execute(
                sql.SQL(
                    "GRANT EXECUTE ON FUNCTION pg_firstaid() TO {}"
                ).format(sql.Identifier(role))
            )
            cur.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                (role, "pg_catalog.pg_ls_dir(text)"),
            )
            assert cur.fetchone() == (False,)
        rows = _rows_as_role(log_directory_cluster, role, schema, "pgFirstAid.sql")
        log_rows = [
            r for r in rows if r["check_name"] == "Size of ALL Logfiles combined"
        ]
        assert len(log_rows) == 1
        assert log_rows[0]["current_value"] == "Permission denied for pg_ls_dir"
        assert (
            log_rows[0]["issue_description"]
            == "Unable to check log file sizes - insufficient privileges"
        )
        assert any(r["check_name"] == "PostgreSQL Version" for r in rows)
    finally:
        conn.close()


@pytest.mark.parametrize("installer", ["pgFirstAid.sql", "view_pgFirstAid.sql"])
def test_log_size_collector_on_fallback_advises_path_check(
    log_collector_on_cluster: tuple[str, int, str, Path], installer: str,
) -> None:
    schema = f"log_on_{uuid4().hex[:8]}"
    conn = _connect_isolated_schema(log_collector_on_cluster, schema)
    file_path = log_collector_on_cluster[3] / f"plain-{uuid4().hex[:8]}.txt"
    file_path.write_text("regular file")
    bad_path = f"{file_path}/logs"
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW logging_collector")
            assert cur.fetchone() == ("on",)
            cur.execute((ROOT / installer).read_text())
            healthy_rows = report_rows(conn, installer)
        healthy_log_rows = [
            r
            for r in healthy_rows
            if r["check_name"] == "Size of ALL Logfiles combined"
        ]
        assert len(healthy_log_rows) == 1
        assert healthy_log_rows[0]["current_value"].endswith(" MB")
        assert not healthy_log_rows[0]["current_value"].startswith(
            "Log directory unavailable"
        )

        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("ALTER SYSTEM SET log_directory = {}").format(
                    sql.Literal(bad_path)
                )
            )
        _wait_for_log_directory_setting(conn, bad_path)
        rows = report_rows(conn, installer)
        assert any(r["check_name"] == "PostgreSQL Version" for r in rows)
        _assert_unavailable_log_size(rows, collector="on")
    finally:
        with conn.cursor() as cur:
            cur.execute("ALTER SYSTEM RESET log_directory")
        _wait_for_log_directory_setting(conn, "log")
        conn.close()
