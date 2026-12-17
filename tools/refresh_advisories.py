from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime
import json
from pathlib import Path
import re
import sys
from typing import TypedDict

if __package__:
    from . import scrape_pgdg as security
    from . import scrape_release_notes as notes
else:
    import scrape_pgdg as security
    import scrape_release_notes as notes

VERSIONS_URL = "https://www.postgresql.org/versions.json"


class Version(TypedDict):
    latest_minor: int
    supported: bool


Release = tuple[str, int]


def parse_versions(body: str, *, today: date) -> dict[str, Version]:
    rows = json.loads(body)
    if not isinstance(rows, list):
        raise ValueError("PostgreSQL version feed must contain a list of versions")
    versions: dict[str, Version] = {}
    for row in rows:
        major = row.get("major") if isinstance(row, dict) else None
        if not isinstance(major, str) or not security.PGDG_MAJOR_RE.fullmatch(major):
            raise ValueError(f"Invalid major in PostgreSQL version feed: {major!r}")
        if "." in major:
            continue
        minor = row.get("latestMinor")
        supported = row.get("supported")
        eol = row.get("eolDate")
        if (
            major in versions
            or not isinstance(minor, str)
            or not re.fullmatch(r"[0-9]{1,4}", minor)
            or not isinstance(supported, bool)
            or not isinstance(eol, str)
        ):
            raise ValueError(f"Invalid or duplicate version feed entry for PostgreSQL {major}")
        eol_date = date.fromisoformat(eol)
        if not supported and eol_date > today:
            raise ValueError(f"PostgreSQL {major} is marked unsupported before its EOL date")
        versions[major] = {"latest_minor": int(minor), "supported": supported}
    if not any(row["supported"] for row in versions.values()):
        raise ValueError("PostgreSQL version feed contains no supported majors")
    return versions


def published_release_minors(release_index: str, majors: set[str]) -> dict[str, set[int]]:
    return notes.parse_release_index(release_index, majors)


def plan_releases(
    previous: dict[str, Version],
    current: dict[str, Version],
    published_minors: dict[str, set[int]],
    patches: dict[Release, notes.Patch],
) -> list[Release]:
    missing = previous.keys() - current.keys()
    if missing:
        raise ValueError(f"Missing tracked PostgreSQL majors: {', '.join(sorted(missing))}")
    releases = []
    for major in sorted(current, key=int):
        row = current[major]
        prior = previous.get(major)
        latest = row["latest_minor"]
        if prior and (latest < prior["latest_minor"] or (not prior["supported"] and row["supported"])):
            raise ValueError(f"PostgreSQL {major} version feed regressed")
        if not row["supported"]:
            continue
        published = published_minors.get(major, set())
        if not published or max(published) != latest:
            raise ValueError(f"Release index disagrees with version feed for PostgreSQL {major}.{latest}")
        last = prior["latest_minor"] if prior else 0
        for minor in sorted(published):
            if minor <= last:
                continue
            release = (major, minor)
            patch = patches.get(release)
            claims = patch.unpublished if patch else set()
            skipped = {(major, n) for n in range(last + 1, minor)}
            if conflict := claims - skipped:
                conflict_major, conflict_minor = min(conflict)
                raise ValueError(
                    f"Conflicting unpublished PostgreSQL release {conflict_major}.{conflict_minor} "
                    f"in PostgreSQL {major}.{minor} release notes"
                )
            if skipped - claims:
                _, gap = min(skipped - claims)
                raise ValueError(f"Unexplained missing PostgreSQL release {major}.{gap}")
            releases.append(release)
            last = minor
    return releases


def parse_patch(html: str | None, release: Release) -> notes.Patch:
    major, minor = release
    url = f"{notes.PGDG_DOCS_BASE}/release/{major}.{minor}/"
    if not html:
        raise ValueError(f"Missing PostgreSQL {major}.{minor} release notes: {url}")
    return notes.parse_release_patch(html, major=major, minor=minor, doc_link=url)


_HIGH_IMPACT = re.compile(
    r"\b(?:data loss|corrupt(?:ion|s|ed|ing)?|(?:wrong|incorrect) results?"
    r"|crash(?:es|ed|ing)?|panics?|use-after-free|buffer (?:overrun|overflow))\b",
    re.IGNORECASE,
)


_COMMIT_ISSUE_ID = re.compile(r"(PG[0-9]+)-([0-9a-f]{6,})")


def _bug_title_key(row: dict) -> tuple[str, int, str]:
    major = row["issue_id"].split("-", 1)[0]
    return major, row["fixed_in_minor"], notes._norm_summary(row["summary"])


def merge_bugs(existing: list[dict], upstream: list[dict]) -> list[dict]:
    result = list(existing)
    catalog_ids = {row["issue_id"] for row in existing}
    full_ids: set[str] = set()
    legacy_ids: set[tuple[str, int]] = set()
    commitless_ids: set[tuple[str, int]] = set()
    title_keys = {_bug_title_key(row) for row in existing}
    legacy_titles: set[tuple[str, int, str]] = set()
    for row in existing:
        key = _bug_title_key(row)
        major, minor, _ = key
        aliases = [value for field in ("issue_id", "source_issue_id") if (value := row.get(field))]
        commitless_ids.update((value, minor) for value in aliases)
        if commit := notes._COMMIT_URL_RE.fullmatch(row.get("commit_url") or ""):
            full_ids.add(f"{major}-{commit[1]}")
            continue
        source_id = row.get("source_issue_id") or row["issue_id"]
        match = _COMMIT_ISSUE_ID.fullmatch(source_id)
        if match is None:
            legacy_titles.add(key)
        elif len(match[2]) > 9:
            full_ids.add(match[0])
        else:
            legacy_ids.add((match[0], minor))

    title_commits: dict[tuple[str, int, str], set[str]] = defaultdict(set)
    prefix_commits: dict[tuple[str, int], set[str]] = defaultdict(set)
    eligible_commit_titles: set[tuple[str, int, str]] = set()
    eligible: list[dict] = []
    for item in upstream:
        include = not item["_cve_refs"] and _HIGH_IMPACT.search(f'{item["summary"]} {item["_details"]}')
        if include:
            eligible.append(item)
        if commit := item["_commit"]:
            key = _bug_title_key(item)
            title_commits[key].add(commit)
            prefix_commits[f"{key[0]}-{commit[:9]}", key[1]].add(commit)
            if include:
                eligible_commit_titles.add(key)

    for item in eligible:
        issue_id = item["issue_id"]
        if issue_id in catalog_ids:
            continue
        key = _bug_title_key(item)
        major, minor, _ = key
        commit = item["_commit"]
        if commit:
            legacy_id = (f"{major}-{commit[:9]}", minor)
            if (issue_id in full_ids
                or (legacy_id in legacy_ids and len(prefix_commits[legacy_id]) == 1)
                or (key in legacy_titles and len(title_commits[key]) == 1)):
                continue
        elif (issue_id, minor) in commitless_ids or key in title_keys or key in eligible_commit_titles:
            continue
        row, = notes.to_json_format([item])
        if commit:
            row["commit_url"] = f"https://postgr.es/c/{commit}"
            full_ids.add(issue_id)
        else:
            commitless_ids.add((issue_id, minor))
        title_keys.add(key)
        catalog_ids.add(issue_id)
        result.append(row)
    return result


def merge_cves(existing: list[dict], upstream: list[dict]) -> list[dict]:
    by_id = {row["cve_id"]: row for row in existing}
    for incoming in upstream:
        cve_id = incoming["cve_id"]
        prior = by_id.get(cve_id)
        proposed = incoming["fixed_in"]
        if prior is None:
            if incoming["cvss"] >= 7.0:
                by_id[cve_id] = {key: value for key, value in incoming.items() if not key.startswith("_")}
            continue
        fixed = prior["fixed_in"]
        for major in fixed.keys() & proposed.keys():
            if fixed[major] != proposed[major]:
                raise ValueError(
                    f"Conflicting fix version for {cve_id}: "
                    f"catalog {major}.{fixed[major]}, upstream {major}.{proposed[major]}"
                )
        if proposed.keys() - fixed.keys():
            by_id[cve_id] = {**prior, "fixed_in": {**fixed, **proposed}}
    return list(by_id.values())


def refresh_catalogs(
    data: Path, *, fetch: Callable[[str], str | None], today: date,
) -> str:
    def require(url: str) -> str:
        body = fetch(url)
        if not body:
            raise ValueError(f"Missing upstream data: {url}")
        return body

    versions_path = data / "postgres_versions.json"
    bugs_path = data / "known_bugs.json"
    cves_path = data / "cves.json"
    previous = json.loads(versions_path.read_text())
    bugs_doc = json.loads(bugs_path.read_text())
    cves_doc = json.loads(cves_path.read_text())
    current = parse_versions(require(VERSIONS_URL), today=today)
    supported = {major for major, version in current.items() if version["supported"]}
    published = published_release_minors(require(notes.PGDG_RELEASE_INDEX), supported)
    patches: dict[Release, notes.Patch] = {}
    for major in sorted(supported, key=int):
        floor = previous.get(major, {}).get("latest_minor", 0)
        latest = current[major]["latest_minor"]
        for minor in sorted(published[major]):
            if floor < minor <= latest:
                url = f"{notes.PGDG_DOCS_BASE}/release/{major}.{minor}/"
                patches[major, minor] = parse_patch(fetch(url), (major, minor))
    releases = plan_releases(previous, current, published, patches)
    bug_entries = [item for release in releases for item in patches[release].entries]
    cve_entries = security.parse_pgdg_table(require(security.PGDG_URL), majors=supported, strict=True)
    for row in cve_entries:
        for major, minor in row["fixed_in"].items():
            if minor not in published[major]:
                raise ValueError(f'{row["cve_id"]} points to unpublished PostgreSQL release {major}.{minor}')
    old_bugs = bugs_doc["bugs"]
    old_cves = cves_doc["cves"]
    summary = ["## PostgreSQL catalog refresh", ""]
    bugs = []
    for row in merge_bugs(old_bugs, bug_entries):
        issue_id = row["issue_id"]
        match = re.fullmatch(r"PG([0-9]+)-.+", issue_id)
        if not match or match[1] not in current:
            raise ValueError(f"Unknown PostgreSQL major for {issue_id}")
        major = match[1]
        minor = row["fixed_in_minor"]
        if type(minor) is not int or not 0 <= minor <= current[major]["latest_minor"]:
            raise ValueError(f"Invalid fixed version for {issue_id}: {major}.{minor}")
        if major in supported:
            bugs.append(row)
        else:
            summary.append(f"- Retired bug {issue_id} (PostgreSQL {major} EOL)")
    cves = []
    for row in merge_cves(old_cves, cve_entries):
        cve_id = row["cve_id"]
        fixed_in = {}
        for major, minor in row["fixed_in"].items():
            version = current.get(major)
            if version is None or type(minor) is not int or not 0 <= minor <= version["latest_minor"]:
                raise ValueError(f"Invalid fixed version for {cve_id}: {major}.{minor}")
            if major in supported:
                fixed_in[major] = minor
            else:
                summary.append(f"- Retired {cve_id} for PostgreSQL {major} (EOL)")
        if fixed_in:
            cves.append({**row, "fixed_in": fixed_in})
    known_ids = {row["issue_id"] for row in old_bugs}
    for row in bugs:
        if row["issue_id"] not in known_ids:
            summary.append(f'- Added bug {row["issue_id"]} ({row["doc_link"]})')
    known_mappings = {row["cve_id"]: row["fixed_in"] for row in old_cves}
    for row in cves:
        cve_id = row["cve_id"]
        for major in sorted(row["fixed_in"].keys() - known_mappings.get(cve_id, {}).keys(), key=int):
            summary.append(f'- Added {cve_id}, fixed in {major}.{row["fixed_in"][major]}')
    for major in sorted(current, key=int):
        old = previous.get(major)
        new = current[major]
        if old != new and (new["supported"] or (old and old["supported"])):
            before = f'{major}.{old["latest_minor"]}' if old else "untracked"
            after = f'{major}.{new["latest_minor"]}' if new["supported"] else "end of life"
            summary.append(f"- PostgreSQL {major} patch target: {before} to {after}")
    updates = {}
    if bugs != old_bugs:
        updates[bugs_path] = {**bugs_doc, "bugs": bugs}
    if cves != old_cves:
        updates[cves_path] = {**cves_doc, "cves": cves}
    if current != previous:
        updates[versions_path] = {major: current[major] for major in sorted(current, key=int)}
    serialized = {path: json.dumps(doc, indent=2, ensure_ascii=False) + "\n" for path, doc in updates.items()}
    for path, content in serialized.items():
        path.write_text(content)
    if not updates:
        summary.append("No catalog or version changes.")
    return "\n".join(summary) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh PostgreSQL advisory catalogs")
    parser.add_argument("--data-dir", type=Path, default=notes.REPO_ROOT / "data")
    args = parser.parse_args()
    try:
        print(refresh_catalogs(args.data_dir, fetch=notes._fetch, today=datetime.now(UTC).date()), end="")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Advisory refresh failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
