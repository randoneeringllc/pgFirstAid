from datetime import date
import importlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def refresh():
    assert importlib.util.find_spec("refresh_advisories") is not None
    return importlib.import_module("refresh_advisories")


@pytest.fixture
def versions() -> list[dict]:
    return [
        {"major": "18", "latestMinor": "6", "supported": True, "eolDate": "2030-11-14"},
        {"major": "19", "latestMinor": "0", "supported": True, "eolDate": "2031-11-19"},
        {"major": "14", "latestMinor": "25", "supported": False, "eolDate": "2026-11-12"},
    ]


def index(*releases: str) -> str:
    by_major: dict[str, list[str]] = {}
    for version in releases:
        by_major.setdefault(version.split(".")[0], []).append(version)
    sections = []
    for major, versions in by_major.items():
        rows = "".join(f'<li><a href="/docs/release/{v}/">{v}</a></li>' for v in versions)
        sections.append(f'<details class="release-notes-list"><summary>PostgreSQL {major}</summary><ul>{rows}</ul></details>')
    return '<div id="release-notes">' + "".join(sections) + '</div>'


def test_index_rejects_mislabeled_hosted_release(refresh) -> None:
    html = index("18.4", "18.6").replace('>18.4</a>', '>18.5</a>')
    with pytest.raises(ValueError, match=r"18\.4"):
        refresh.published_release_minors(html, {"18"})


def test_index_excludes_links_outside_the_release_archive(refresh) -> None:
    html = index("18.4", "18.6") + '<a href="/docs/release/18.5/">18.5</a>'
    assert refresh.published_release_minors(html, {"18"}) == {"18": {4, 6}}


def test_index_accepts_realistic_release_archive(refresh) -> None:
    html = (Path(__file__).with_name("fixtures") / "release_index_realistic.html").read_text()
    assert refresh.published_release_minors(html, {"18"}) == {"18": set(range(7))}


def patch_page(version: str, changes: str, *, intro: str = "", migration: str = "") -> str:
    release_id = f"RELEASE-{version.replace('.', '-')}"
    return f'''
    <div class="sect1" id="{release_id}">
      <div class="titlepage"><div><div>
        <h2 class="title">E.2.&nbsp;Release {version} <a href="#{release_id}" class="id_link">#</a></h2>
      </div></div></div>
      <p><strong>Release date:&nbsp;</strong>2026-08-13</p>
      {intro}
      <div class="sect2" id="{release_id}-MIGRATION">
        <div class="titlepage"><div><div><h3 class="title">E.2.1.&nbsp;Migration to Version {version}</h3></div></div></div>
        {migration}
      </div>
      <div class="sect2" id="{release_id}-CHANGES">
        <div class="titlepage"><div><div>
          <h3 class="title">E.2.2.&nbsp;Changes <a href="#{release_id}-CHANGES" class="id_link">#</a></h3>
        </div></div></div>
        <div class="itemizedlist"><ul class="itemizedlist" style="list-style-type: disc;">
          {changes}
        </ul></div>
      </div>
    </div>'''


FIX = '<li class="listitem"><p>Fix assorted planner bugs</p></li>'
SKIPPED_MINOR = '<p>Note: 18.5 was never released, due to a regression discovered post-wrap.</p>'


def test_plans_each_new_patch_without_importing_major_release(refresh, versions) -> None:
    current = refresh.parse_versions(json.dumps(versions), today=date(2026, 12, 17))
    previous = {"18": {"latest_minor": 4, "supported": True}}
    assert refresh.plan_releases(previous, current, {"18": {4, 5, 6}, "19": {0}}, {}) == [
        ("18", 5), ("18", 6),
    ]
    assert current["14"] == {"latest_minor": 25, "supported": False}


@pytest.mark.parametrize("intro", [
    "<p>Fix a different bug.</p>",
    "<p>Reports that 18.5 was never released are false.</p>",
    "<p>18.5 was never released under that name, but was published.</p>",
    "<!-- <p>18.5 was never released.</p> -->",
])
def test_missing_patch_requires_explicit_confirmation(refresh, versions, intro) -> None:
    current = refresh.parse_versions(json.dumps(versions), today=date(2026, 12, 17))
    previous = {"18": {"latest_minor": 4, "supported": True}}
    with pytest.raises(ValueError, match=r"18\.5"):
        refresh.plan_releases(previous, current, {"18": {4, 6}, "19": {0}}, {
            ("18", 6): refresh.parse_patch(patch_page("18.6", FIX, intro=intro, migration=SKIPPED_MINOR), ("18", 6)),
        })


def test_accepts_confirmed_unpublished_patch(refresh, versions) -> None:
    current = refresh.parse_versions(json.dumps(versions), today=date(2026, 12, 17))
    previous = {"18": {"latest_minor": 4, "supported": True}}
    assert refresh.plan_releases(
        previous, current, {"18": {4, 6}, "19": {0}},
        {("18", 6): refresh.parse_patch(patch_page("18.6", FIX, intro=SKIPPED_MINOR), ("18", 6))},
    ) == [("18", 6)]


@pytest.mark.parametrize("floor, published", [(4, {4, 5, 6}), (5, {4, 6})])
def test_rejects_unpublished_claim_conflicting_with_index_or_baseline(refresh, versions, floor, published) -> None:
    current = refresh.parse_versions(json.dumps(versions), today=date(2026, 12, 17))
    previous = {"18": {"latest_minor": floor, "supported": True}}
    with pytest.raises(ValueError, match=r"18\.5"):
        refresh.plan_releases(previous, current, {"18": published, "19": {0}}, {
            ("18", 5): refresh.parse_patch(patch_page("18.5", FIX), ("18", 5)),
            ("18", 6): refresh.parse_patch(patch_page("18.6", FIX, intro=SKIPPED_MINOR), ("18", 6)),
        })


@pytest.mark.parametrize("major, minor", [("17", 1), ("18", 7)])
def test_rejects_missing_or_regressing_major(refresh, versions, major, minor) -> None:
    current = refresh.parse_versions(json.dumps(versions), today=date(2026, 12, 17))
    with pytest.raises(ValueError, match=major):
        refresh.plan_releases(
            {major: {"latest_minor": minor, "supported": True}}, current,
            {"18": {6}, "19": {0}}, {},
        )


@pytest.mark.parametrize("html", [None, "<p>No change entries</p>"])
def test_release_page_requires_changes(refresh, html) -> None:
    with pytest.raises(ValueError, match=r"18\.6"):
        refresh.parse_patch(html, ("18", 6))


@pytest.mark.parametrize("changes", [
    '<li class="listitem"><div><p>Missing direct title</p></div></li>',
    '<li class="listitem"><p>&nbsp;</p><p>Body without a title</p></li>',
    '<li class="listitem"><p>Unclosed record</p>',
    '<li>Unrecognized record</li>',
])
def test_release_page_rejects_mixed_valid_and_malformed_changes(refresh, changes) -> None:
    with pytest.raises(ValueError, match=r"18\.6"):
        refresh.parse_patch(patch_page("18.6", FIX + changes), ("18", 6))


def test_release_page_rejects_unrecognized_direct_change(refresh) -> None:
    html = patch_page("18.6", FIX).replace(
        '<div class="itemizedlist">',
        '<p>Fix a server crash during recovery.</p><div class="itemizedlist">',
        1,
    )
    with pytest.raises(ValueError, match="Changes records"):
        refresh.parse_patch(html, ("18", 6))


def test_parse_patch_only_imports_top_level_changes(refresh) -> None:
    html = patch_page("18.6", '''
      <li class="listitem" data-record="primary"><p>Fix outer behavior</p>
        <div class="itemizedlist"><ul class="itemizedlist">
          <li class="listitem"><p>A nested detail</p></li>
        </ul></div><p>More detail after nested list.</p>
      </li>
    ''' + FIX, migration=f'<div class="itemizedlist"><ul>{FIX}</ul></div>')
    entries = refresh.parse_patch(html, ("18", 6)).entries
    assert [entry["summary"] for entry in entries] == ["Fix outer behavior", "Fix assorted planner bugs"]
    assert entries[0]["_details"].endswith("More detail after nested list.")


def test_parse_patch_rejects_contradictory_heading(refresh) -> None:
    html = patch_page("18.6", FIX).replace("Release 18.6", "Release 18.5")
    with pytest.raises(ValueError, match=r"18\.6"):
        refresh.parse_patch(html, ("18", 6))


def test_parse_patch_rejects_missing_changes_section(refresh) -> None:
    html = patch_page("18.6", FIX).replace('id="RELEASE-18-6-CHANGES"', 'id="RELEASE-18-6-OTHER"')
    with pytest.raises(ValueError, match=r"18\.6"):
        refresh.parse_patch(html, ("18", 6))


def test_parse_patch_accepts_docbook_generated_changes_id(refresh) -> None:
    html = (patch_page("15.20", FIX)
            .replace('id="RELEASE-15-20-CHANGES"', 'id="id-1.11.6.6.5"')
            .replace(' <a href="#RELEASE-15-20" class="id_link">#</a>', '')
            .replace(' <a href="#RELEASE-15-20-CHANGES" class="id_link">#</a>', ''))
    assert len(refresh.parse_patch(html, ("15", 20)).entries) == 1


def test_strict_parsers_accept_source_fixtures(refresh) -> None:
    fixtures = Path(__file__).with_name("fixtures")
    html = (fixtures / "release_notes_synthetic.html").read_text()
    assert len(refresh.parse_patch(html, ("17", 11)).entries) == 6
    with pytest.raises(ValueError, match=r"18\.6"):
        refresh.parse_patch(html, ("18", 6))
    from scrape_pgdg import parse_pgdg_table

    html = (fixtures / "pgdg_index_realistic.html").read_text()
    assert parse_pgdg_table(html, majors={"17"}, strict=True)


def test_strict_cve_parser_rejects_partially_invalid_mapping() -> None:
    from scrape_pgdg import parse_pgdg_table

    html = '''<table class="table table-striped"><thead>
        <tr><th>Reference</th><th>Affected</th><th>Fixed</th><th>Component &amp; CVSS v3 Base Score</th><th>Description</th></tr>
        </thead><tbody><tr>
    <td><a href="/support/security/CVE-2026-12345/">CVE-2026-12345</a></td>
    <td>17, 18</td><td>17.12, 19.1</td>
    <td><a href="https://nvd.nist.gov/vuln-metrics/example">7.5</a></td>
    <td>A verified advisory description</td></tr></tbody></table>'''
    with pytest.raises(ValueError, match="CVE-2026-12345"):
        parse_pgdg_table(html, majors={"17", "18"}, strict=True)


def test_strict_cve_parser_rejects_unrecognizable_row() -> None:
    from scrape_pgdg import parse_pgdg_table

    path = Path(__file__).with_name("fixtures") / "pgdg_index_realistic.html"
    html = path.read_text().replace("</tbody>", "<tr><td>Unexpected row</td></tr></tbody>", 1)
    with pytest.raises(ValueError, match="Malformed PGDG security index row"):
        parse_pgdg_table(html, majors={"17"}, strict=True)


def test_bug_merge_uses_impact_and_preserves_backports(refresh) -> None:
    def patch(major: str) -> list[dict]:
        return refresh.parse_patch(patch_page(f"{major}.6", '''
        <li class="listitem"><p>Fix executor bug</p><p>Can return wrong results.</p>
        <a href="https://postgr.es/c/123456789abc">commit</a></li>
        <li class="listitem"><p>Fix assorted planner bugs</p><p>Fix original block sizing.</p></li>
        <li class="listitem"><p>Fix server crash</p><p>Reported as (<a href="/support/security/CVE-2026-12345/">CVE-2026-12345</a>)</p></li>
        '''), (major, 6)).entries

    curated = {"issue_id": "PG17-CURATED", "source_issue_id": "PG17-123456789",
               "summary": "Curated wording", "fixed_in_minor": 6}
    merged = refresh.merge_bugs([curated], patch("17") + patch("18") * 2)
    assert merged[0] == curated
    assert [row["issue_id"] for row in merged] == ["PG17-CURATED", "PG18-123456789abc"]
    assert merged[1]["commit_url"] == "https://postgr.es/c/123456789abc"


def test_bug_merge_preserves_same_title_for_distinct_commits(refresh) -> None:
    changes = ''.join(
        f'<li class="listitem"><p>Fix startup crash <a href="https://postgr.es/c/{commit}">§</a></p></li>'
        for commit in ("123456789", "abcdef123")
    )
    upstream = refresh.parse_patch(patch_page("18.6", changes), ("18", 6)).entries
    assert [row["issue_id"] for row in refresh.merge_bugs([], upstream + upstream)] == [
        "PG18-123456789", "PG18-abcdef123",
    ]
    for row in (
        {"issue_id": "PG18-123456789"},
        {"issue_id": "PG18-CURATED", "source_issue_id": "PG18-123456789"},
        {"issue_id": "PG18-CURATED", "commit_url": "https://postgr.es/c/123456789"},
    ):
        curated = {**row, "summary": "Fix startup crash", "fixed_in_minor": 6}
        assert [item["issue_id"] for item in refresh.merge_bugs([curated], upstream)] == [
            curated["issue_id"], "PG18-abcdef123",
        ]
    legacy = {"issue_id": "PG18-LEGACY", "summary": "Fix startup crash", "fixed_in_minor": 6}
    assert refresh.merge_bugs([legacy], upstream[:1]) == [legacy]


@pytest.mark.parametrize("legacy", [None, "PG18-123456789", "PG18-LEGACY"])
def test_bug_merge_does_not_collapse_same_prefix_or_ambiguous_legacy_title(refresh, legacy) -> None:
    title = '<li class="listitem"><p>Fix startup crash {}</p></li>'
    changes = title.format("") + ''.join(
        title.format(f'<a href="https://postgr.es/c/{commit}">§</a>')
        for commit in ("123456789abc", "123456789def")
    )
    upstream = refresh.parse_patch(patch_page("18.6", changes), ("18", 6)).entries
    existing = [{"issue_id": legacy, "summary": "Fix startup crash", "fixed_in_minor": 6}] if legacy else []
    result = refresh.merge_bugs(existing, upstream)
    assert [row["issue_id"] for row in result[len(existing):]] == [
        "PG18-123456789abc", "PG18-123456789def",
    ]
    assert refresh.merge_bugs(result, upstream) == result


def test_bug_merge_keeps_exact_catalog_id_when_source_prefix_is_ambiguous(refresh) -> None:
    changes = ''.join(
        f'<li class="listitem"><p>Fix executor crash <a href="https://postgr.es/c/{commit}">§</a></p></li>'
        for commit in ("123456789abc", "123456789def")
    )
    entries = refresh.parse_patch(patch_page("18.6", changes), ("18", 6)).entries
    curated = {
        "issue_id": "PG18-123456789abc", "source_issue_id": "PG18-123456789",
        "summary": "Curated wording", "fixed_in_minor": 6,
    }
    assert [row["issue_id"] for row in refresh.merge_bugs([curated], entries)] == [
        "PG18-123456789abc", "PG18-123456789def",
    ]


def test_bug_merge_counts_ineligible_commits_before_legacy_matching(refresh) -> None:
    entries = refresh.parse_patch(patch_page("18.6", '''
      <li class="listitem"><p>Fix executor crash</p><p>(CVE-2026-12345)</p>
        <a href="https://postgr.es/c/123456789abc">commit</a></li>
      <li class="listitem"><p>Fix executor crash</p>
        <a href="https://postgr.es/c/123456789def">commit</a></li>
    '''), ("18", 6)).entries
    for legacy_id in ("PG18-123456789", "PG18-LEGACY"):
        legacy = {"issue_id": legacy_id, "fixed_in_minor": 6, "summary": "Fix executor crash"}
        assert [row["issue_id"] for row in refresh.merge_bugs([legacy], entries)] == [
            legacy_id, "PG18-123456789def",
        ]


@pytest.mark.parametrize("extra", [
    {"issue_id": "PG18-EXECUTOR-GUARD"},
    {"issue_id": "PG18-deadbeef"},
    {"issue_id": "PG18-EXECUTOR-GUARD", "commit_url": "https://postgr.es/c/123456789abc"},
])
def test_bug_merge_uses_source_id_for_renamed_commitless_advisory(refresh, extra) -> None:
    entries = refresh.parse_patch(patch_page("18.6", '''
      <li class="listitem"><p>Fix executor crash</p></li>
    '''), ("18", 6)).entries
    curated = {
        **extra, "source_issue_id": entries[0]["issue_id"],
        "summary": "Guard execution of a partially initialized plan", "fixed_in_minor": 6,
    }
    assert refresh.merge_bugs([curated], entries) == [curated]


def test_bug_merge_keeps_commitless_fix_when_same_title_commit_is_ineligible(refresh) -> None:
    entries = refresh.parse_patch(patch_page("18.6", '''
      <li class="listitem"><p>Fix executor behavior</p><p>Update routine details.</p>
        <a href="https://postgr.es/c/123456789abc">commit</a></li>
      <li class="listitem"><p>Fix executor behavior</p><p>Can return wrong results.</p></li>
    '''), ("18", 6)).entries
    merged = refresh.merge_bugs([], entries)
    assert [row["issue_id"] for row in merged] == [entries[1]["issue_id"]]


def test_bug_merge_excludes_grouped_linked_cve_attribution(refresh) -> None:
    entries = refresh.parse_patch(patch_page("18.6", '''
      <li class="listitem"><p>Fix server crash
      (<a href="/support/security/CVE-2026-12345/">CVE-2026-12345</a>,
      <a href="/support/security/CVE-2026-12346/">CVE-2026-12346</a>)</p></li>
    '''), ("18", 6)).entries
    assert entries[0]["_cve_refs"] == ["CVE-2026-12345", "CVE-2026-12346"]
    assert refresh.merge_bugs([], entries) == []


def test_bug_merge_keeps_bare_linked_cve_cross_reference(refresh) -> None:
    entries = refresh.parse_patch(patch_page("18.6", '''
      <li class="listitem"><p>Fix server crash</p>
      <p>Similar to <a href="/support/security/CVE-2026-12345/">CVE-2026-12345</a>.</p></li>
    '''), ("18", 6)).entries
    assert len(refresh.merge_bugs([], entries)) == 1


def test_cve_merge_preserves_curated_fields_and_threshold(refresh) -> None:
    existing = {"cve_id": "CVE-2026-12345", "cvss": 8.0, "summary": "Curated",
                "doc_link": "curated", "fixed_in": {"17": 12}}
    upstream = {**existing, "summary": "Upstream", "fixed_in": {"17": 12, "18": 6}}
    low = {**upstream, "cve_id": "CVE-2026-12346", "cvss": 6.9}
    new = {**upstream, "cve_id": "CVE-2026-12347"}
    result = refresh.merge_cves([existing], [upstream, low, new])
    assert result == [{**existing, "fixed_in": {"17": 12, "18": 6}}, new]
    assert existing["fixed_in"] == {"17": 12}
    with pytest.raises(ValueError, match="CVE-2026-12345"):
        refresh.merge_cves([existing], [{**upstream, "fixed_in": {"17": 13}}])


def test_refresh_retires_only_eol_and_is_byte_stable(refresh, tmp_path, versions) -> None:
    data = tmp_path / "data"
    data.mkdir()
    bug = {"issue_id": "PG18-KEEP", "fixed_in_minor": 4, "summary": "Curated",
           "post_upgrade_action": "Take a new backup"}
    eol_bug = {**bug, "issue_id": "PG14-RETIRE"}
    cve = {"cve_id": "CVE-2026-12345", "cvss": 8.0, "summary": "Curated",
           "fixed_in": {"14": 25, "18": 4}}
    eol_cve = {**cve, "cve_id": "CVE-2026-12346", "fixed_in": {"14": 25}}
    initial = {
        "known_bugs.json": {"bugs": [bug, eol_bug]},
        "cves.json": {"cves": [cve, eol_cve]},
        "postgres_versions.json": {"18": {"latest_minor": 4, "supported": True},
                                   "14": {"latest_minor": 25, "supported": True}},
    }
    for name, content in initial.items():
        (data / name).write_text(json.dumps(content))
    sources = {
        refresh.VERSIONS_URL: json.dumps(versions),
        refresh.notes.PGDG_RELEASE_INDEX: index("18.4", "18.6", "19.0"),
        "https://www.postgresql.org/docs/release/18.6/": None,
        "https://www.postgresql.org/support/security/?cve=title": '''
        <table class="table table-striped"><thead>
        <tr><th>Reference</th><th>Affected</th><th>Fixed</th><th>Component &amp; CVSS v3 Base Score</th><th>Description</th></tr>
        </thead><tbody><tr>
        <td><a href="/support/security/CVE-2026-12345/">CVE-2026-12345</a></td>
        <td>18</td><td>18.4</td>
        <td><a href="https://nvd.nist.gov/vuln-metrics/example">8.0</a></td>
        <td>Upstream description</td></tr></tbody></table>''',
    }
    before = {path.name: path.read_bytes() for path in data.iterdir()}
    with pytest.raises(ValueError, match=r"18\.6"):
        refresh.refresh_catalogs(data, fetch=sources.__getitem__, today=date(2026, 12, 17))
    assert {path.name: path.read_bytes() for path in data.iterdir()} == before

    page_url = "https://www.postgresql.org/docs/release/18.6/"
    sources[page_url] = patch_page("18.6", FIX + '<li class="listitem"></li>', intro=SKIPPED_MINOR)
    with pytest.raises(ValueError, match=r"18\.6"):
        refresh.refresh_catalogs(data, fetch=sources.__getitem__, today=date(2026, 12, 17))
    assert {path.name: path.read_bytes() for path in data.iterdir()} == before

    sources[page_url] = patch_page("18.6", FIX, intro=SKIPPED_MINOR)
    summary = refresh.refresh_catalogs(data, fetch=sources.__getitem__, today=date(2026, 12, 17))
    assert "18.4" in summary and "18.6" in summary and "PG14-RETIRE" in summary
    assert json.loads((data / "known_bugs.json").read_text())["bugs"] == [bug]
    assert json.loads((data / "cves.json").read_text())["cves"] == [
        {**cve, "fixed_in": {"18": 4}},
    ]
    after = {path.name: path.read_bytes() for path in data.iterdir()}
    refresh.refresh_catalogs(data, fetch=sources.__getitem__, today=date(2026, 12, 24))
    assert {path.name: path.read_bytes() for path in data.iterdir()} == after


@pytest.mark.parametrize("minor", [5, 7])
def test_refresh_rejects_unpublished_cve_boundary_before_score_filter(refresh, tmp_path, versions, minor) -> None:
    (tmp_path / "postgres_versions.json").write_text(json.dumps({"18": {"latest_minor": 4, "supported": True}}))
    (tmp_path / "known_bugs.json").write_text('{"bugs": []}')
    (tmp_path / "cves.json").write_text('{"cves": []}')
    sources = {
        refresh.VERSIONS_URL: json.dumps(versions),
        refresh.notes.PGDG_RELEASE_INDEX: index("18.4", "18.6", "19.0"),
        "https://www.postgresql.org/docs/release/18.6/": patch_page("18.6", FIX, intro=SKIPPED_MINOR),
        refresh.security.PGDG_URL: f'''
        <table class="table table-striped"><thead>
        <tr><th>Reference</th><th>Affected</th><th>Fixed</th><th>Component &amp; CVSS v3 Base Score</th><th>Description</th></tr>
        </thead><tbody><tr>
        <td><a href="/support/security/CVE-2026-12345/">CVE-2026-12345</a></td>
        <td>18</td><td>18.{minor}</td>
        <td>client<br/><a href="https://nvd.nist.gov/vuln-metrics/example">4.0</a></td>
        <td>Upstream description</td></tr></tbody></table>''',
    }
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    with pytest.raises(ValueError, match=rf"CVE-2026-12345.*18\.{minor}"):
        refresh.refresh_catalogs(tmp_path, fetch=sources.__getitem__, today=date(2026, 12, 17))
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize("major", ["18", "018", "18.0"])
def test_rejects_duplicate_or_noncanonical_major(refresh, versions, major) -> None:
    versions.append(dict(versions[0], major=major, latestMinor="7"))
    with pytest.raises(ValueError, match="18"):
        refresh.parse_versions(json.dumps(versions), today=date(2026, 12, 17))
