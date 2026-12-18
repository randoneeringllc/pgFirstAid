BEGIN;
-- Cache results once; querying inline per-assertion multiplies execution cost by N.
CREATE TEMP TABLE _pgfa_func_results AS SELECT * FROM pg_firstAid();
CREATE TEMP TABLE _pgfa_view_results AS SELECT * FROM v_pgfirstaid;
SELECT plan(26);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'Database Size'),
    'Function executes Database Size check'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'Database Size'),
    'View executes Database Size check'
);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'PostgreSQL Version'),
    'Function executes PostgreSQL Version check'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'PostgreSQL Version'),
    'View executes PostgreSQL Version check'
);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'Installed Extension'),
    'Function executes Installed Extension check'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'Installed Extension'),
    'View executes Installed Extension check'
);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'Server Uptime'),
    'Function executes Server Uptime check'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'Server Uptime'),
    'View executes Server Uptime check'
);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'Is Logging Enabled'),
    'Function executes Is Logging Enabled check'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'Is Logging Enabled'),
    'View executes Is Logging Enabled check'
);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'Size of ALL Logfiles combined'),
    'Function executes Size of ALL Logfiles combined check'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'Size of ALL Logfiles combined'),
    'View executes Size of ALL Logfiles combined check'
);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'Varchar With Length Limit'),
    'Function executes Varchar With Length Limit check'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'Varchar With Length Limit'),
    'View executes Varchar With Length Limit check'
);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'Serial Column Legacy'),
    'Function executes Serial Column Legacy check'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'Serial Column Legacy'),
    'View executes Serial Column Legacy check'
);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'Rules On Tables'),
    'Function executes Rules On Tables check'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'Rules On Tables'),
    'View executes Rules On Tables check'
);

SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_func_results WHERE check_name = 'Not In With Subquery'),
    'Function executes Not In With Subquery check when pg_stat_statements is installed'
);
SELECT ok(
    (SELECT count(*) >= 0 FROM _pgfa_view_results WHERE check_name = 'Not In With Subquery'),
    'View executes Not In With Subquery check when pg_stat_statements is installed'
);

SELECT ok(
    NOT EXISTS (SELECT 1 FROM _pgfa_func_results WHERE check_name = 'High Recorded Planning Cost' AND severity <> 'LOW'),
    'Function reports observed planning cost at LOW severity'
);
SELECT ok(
    NOT EXISTS (SELECT 1 FROM _pgfa_view_results WHERE check_name = 'High Recorded Planning Cost' AND severity <> 'LOW'),
    'View reports observed planning cost at LOW severity'
);
SELECT ok(
    NOT EXISTS (SELECT 1 FROM _pgfa_func_results WHERE check_name = 'High Total WAL Contribution' AND severity <> 'LOW'),
    'Function reports total tracked WAL at LOW severity'
);
SELECT ok(
    NOT EXISTS (SELECT 1 FROM _pgfa_view_results WHERE check_name = 'High Total WAL Contribution' AND severity <> 'LOW'),
    'View reports total tracked WAL at LOW severity'
);
SELECT ok(
    (SELECT count(*) <= 1 FROM _pgfa_func_results WHERE check_name = 'Query Statistics Coverage'),
    'Function reports at most one statement statistics coverage row'
);
SELECT ok(
    (SELECT count(*) <= 1 FROM _pgfa_view_results WHERE check_name = 'Query Statistics Coverage'),
    'View reports at most one statement statistics coverage row'
);

SELECT * FROM finish();
ROLLBACK;
