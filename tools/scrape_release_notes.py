#!/usr/bin/env python3
"""Scrape PostgreSQL release notes and propose notable bug fixes.

Source of truth for the live catalog:
    https://www.postgresql.org/docs/release/         (release index, lists all minors)
    https://www.postgresql.org/docs/release/X.Y/    (per-minor change list)

Workflow:
  Default --propose     Fetch latest releases, extract bug-fix listitems, classify
                        severity, dedupe against data/known_bugs.json, print the
                        top-N proposals as JSON. No files are modified.
  --check               CI mode: exit non-zero when proposals are non-empty.
  --write --yes         Patch data/known_bugs.json with the proposals.

Inclusion rule (project policy, matches the prior conversation):
  - Limit to the last `revisions-back` releases per major in {15,16,17,18}.
  - Each proposal needs a stable identifier. We use the upstream commit hash
    when available (`https://postgr.es/c/<HASH>`); otherwise a content hash.
  - Dedupe against data/known_bugs.json by issue_id OR (summary, major), so
    curator-renamed IDs don't get re-proposed. Items whose parenthesized CVE
    attribution is already in data/cves.json are skipped (CVE lane).
  - Output is sorted by severity (highest first), then by major, then by id.

Caveats: the release-notes catalog is fundamentally noisier than the CVE
catalog: each minor has ~50-200 listitems. We rely on keyword severity
filtering plus a per-major top-N cap to keep the proposal list reviewable.

No external dependencies. Same SSL-CA resolution as
tools/scrape_pgdg.py.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
from html import unescape
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

if __package__:
    from . import pgdg_html
else:
    import pgdg_html

PGDG_RELEASE_INDEX = "https://www.postgresql.org/docs/release/"
PGDG_DOCS_BASE = "https://www.postgresql.org/docs"

REPO_ROOT = Path(__file__).resolve().parent.parent
BUGS_JSON = REPO_ROOT / "data" / "known_bugs.json"
CVES_JSON = REPO_ROOT / "data" / "cves.json"

DEFAULT_MAJORS = ["15", "16", "17", "18"]
DEFAULT_REVISIONS_BACK = 2  # how many recent minors per major to scan
DEFAULT_TOP_PER_MAJOR = 5   # output cap per major
DEFAULT_USER_AGENT = "pgFirstAid-scout/0.1 (+https://github.com/bringnow/pgFirstAid)"


# ---------- Severity keywords ----------

# Each listitem's first <p> summarizes the fix. These keyword lists classify.
# "high" = data integrity / crash / wrong results.
# "medium" = replication / vacuum / partition / pl/* / catalog / planner.
# "low" = everything else. (Default omits low unless --include-low.)

HIGH_KEYWORDS = (
    "data corruption",
    "data loss",
    "wrong results",
    "incorrect results",
    "crash",
    "panicked",
    "panic",
    "server crash",
    "stack overflow",
    "memory corruption",
    "memory-safety",
    "use-after-free",
    "buffer overrun",
    "buffer overflow",
    "integer overflow",
    "integer underflow",
    "diverg",
    "divergence",
    "silent",
    "leaks data",
    "data leak",
    "discloses",
    "could result in",
)

MEDIUM_KEYWORDS = (
    "leaks memory",
    "memory leak",
    "replication",
    "replica",
    "standby",
    "failover",
    "subtransact",
    "subtransaction",
    "partition",
    "vacuum",
    "analyze",
    "autovacuum",
    "trigger",
    "foreign key",
    "foreign keys",
    "alter table",
    "catalog",
    "pl/pgsql",
    "pl/perl",
    "pl/python",
    "pl/tcl",
    "extension",
    "index",
    "btree",
    "gin",
    "gist",
    "brin",
    "hash index",
    "sequence",
    "serial",
    "identity column",
    "subquery",
    "join order",
    "planner",
    "statistics",
    "pg_upgrade",
    "pg_dump",
    "pg_restore",
    "wal",
    "checkpoint",
    "logical replication",
    "subscription",
    "publication",
    "deadlock",
    "lock",
    "parallel",
    "cte",
    "recursive",
    "upsert",
    "merge",
    "json",
    "jsonb",
    "tsvector",
    "tsquery",
)


# ---------- SSL ---------- (mirrors scrape_pgdg.py)

def _resolve_cafile() -> str | None:
    """Best-effort CA bundle discovery. Returns None if nothing usable is found."""
    candidates = [
        os.environ.get("SSL_CERT_FILE"),
        os.environ.get("CURL_CA_BUNDLE"),
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/ssl/certs/ca-bundle.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
        "/etc/ssl/cert.pem",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def _fetch(url: str, timeout: float = 30.0, user_agent: str = DEFAULT_USER_AGENT) -> str | None:
    """Fetch a URL. Returns None on 404/410; any other HTTPError re-raises.

    PGDG occasionally has indexing gaps (a release is announced and indexed
    but the per-minor page hasn't been uploaded yet). We treat that as
    "skip this revision and continue" rather than a hard error. Anything
    else (5xx, network error, etc.) propagates so the caller can decide.
    """
    import ssl
    ctx = ssl.create_default_context()
    cafile = _resolve_cafile()
    if cafile:
        ctx.load_verify_locations(cafile)
    req = urllib.request.Request(
        url, headers={"User-Agent": user_agent, "Accept": "text/html,*/*"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            return None
        raise


# ---------- Release index ----------

_VERSION_LINK_RE = re.compile(r"/docs/release/([1-9][0-9]*)\.(0|[1-9][0-9]*)/?")


def list_recent_releases(
    html: str, *,
    majors: list[str],
    revisions_back: int,
) -> dict[str, list[str]]:
    """Return {major: [minor1, minor2, ...]} for the most recent `revisions_back`.

    Each major's list is sorted ascending so callers can slice off the top
    `revisions_back` newest entries (the rightmost end of the list).
    """
    found: dict[str, list[str]] = {m: [] for m in majors}
    majors_set = set(majors)
    for anchor in pgdg_html.parse(html).descendants("a"):
        match = _VERSION_LINK_RE.fullmatch(anchor.attrs.get("href") or "")
        if not match:
            continue
        major, minor = match.groups()
        if major not in majors_set:
            continue
        if minor not in found[major]:
            found[major].append(minor)
    for entries in found.values():
        entries.sort(key=lambda m: int(m))
    return found


def parse_release_index(html: str, majors: set[str]) -> dict[str, set[int]]:
    archives = [node for node in pgdg_html.parse(html).descendants("div")
                if node.attrs.get("id") == "release-notes"]
    if len(archives) != 1 or not archives[0].closed:
        raise ValueError("Missing or incomplete PostgreSQL release archive")
    published: dict[str, set[int]] = {}
    for section in archives[0].descendants("details"):
        if not section.has_class("release-notes-list"):
            continue
        children = list(section.children())
        if not children or children[0].tag != "summary":
            raise ValueError("Missing PostgreSQL release archive version heading")
        heading = children[0].text()
        if heading == "Postgres95":
            continue
        match = re.fullmatch(r"PostgreSQL ([1-9][0-9]*(?:\.[0-9]+)?)", heading)
        if not match:
            raise ValueError(f"Unexpected PostgreSQL release archive heading: {heading!r}")
        major = match[1]
        if major not in majors:
            continue
        if (major in published or [node.tag for node in children] != ["summary", "ul"]
                or not section.complete() or section.has_direct_text()
                or children[1].has_direct_text()):
            raise ValueError(f"Malformed PostgreSQL {major} release archive section")
        minors: set[int] = set()
        for row in children[1].children():
            anchors = list(row.children())
            if (row.tag != "li" or row.has_direct_text() or len(anchors) != 1
                    or anchors[0].tag != "a"):
                raise ValueError(f"Malformed PostgreSQL {major} release archive row")
            anchor = anchors[0]
            href = anchor.attrs.get("href") or ""
            target = _VERSION_LINK_RE.fullmatch(href)
            if not target or target[1] != major or anchor.text() != f"{target[1]}.{target[2]}":
                raise ValueError(f"Contradictory PostgreSQL {major} release link: {anchor.text()!r} to {href!r}")
            minor = int(target[2])
            if minor in minors:
                raise ValueError(f"Duplicate PostgreSQL release {major}.{minor}")
            minors.add(minor)
        published[major] = minors
    if missing := majors - published.keys():
        raise ValueError(f"Missing PostgreSQL release archive sections: {', '.join(sorted(missing))}")
    return published


# ---------- Per-release page parsing ----------

_LISTITEM_RE = re.compile(
    r'<li class="listitem">(.*?)</li>',
    re.DOTALL,
)
_FIRST_P_RE = re.compile(r"<p>(.*?)</p>", re.DOTALL)
_COMMIT_LINK_RE = re.compile(r'href="https://postgr\.es/c/([0-9a-f]{6,})"')
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
# Only parenthesized CVE refs count as an item's own CVE attribution; bare
# inline mentions ("same type of problem as CVE-XXXX") are cross-references.
_CVE_ID = r"CVE-\d{4}-\d{4,7}"
_CVE_ATTRIBUTION_RE = re.compile(
    rf"\(\s*({_CVE_ID}(?:(?:\s*[,;]\s*(?:and\s+)?|\s+and\s+){_CVE_ID})*)\s*\)"
)
_ISSUE_MAJOR_RE = re.compile(r"^PG(\d+)-")


# Release notes use the same parentheses for credits and technical qualifiers.
# Keep the whole parenthetical if any credit is unknown: a qualifier such as
# (Windows) can distinguish two fixes. To strip a new credit, confirm it in the
# upstream release notes and add its exact name here, one entry per contributor.
_KNOWN_CREDITS = frozenset({
    "Andrey Chernyy", "Andrey Rachitskiy", "Anthropic OSS program", "Ayush Tiwari",
    "Heikki Linnakangas", "Kirill Reshke", "Masahiko Sawada", "Michael Paquier",
    "Richard Guo", "Robert Haas", "Sami Imseih", "Tom Lane", "Tomas Vondra",
    "Xing Guo", "Yuelin Wang", "Álvaro Herrera",
})


def _clean_summary(summary: str) -> str:
    text = _WHITESPACE_RE.sub(" ", summary).rstrip(" §").strip()
    credit = re.search(r"\s+\(([^()]+)\)$", text)
    if credit and all(name.strip() in _KNOWN_CREDITS for name in credit[1].split(",")):
        return text[:credit.start()]
    return text


def _norm_summary(summary: str) -> str:
    return _clean_summary(unescape(summary)).lower()


def _strip_tags(html_text: str) -> str:
    text = _TAG_STRIP_RE.sub("", html_text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def _classify(text: str) -> str:
    lower = text.lower()
    for kw in HIGH_KEYWORDS:
        if kw in lower:
            return "high"
    for kw in MEDIUM_KEYWORDS:
        if kw in lower:
            return "medium"
    return "low"


def parse_release_page(html: str, *, major: str, minor: str, doc_link: str) -> list[dict]:
    """Return listitems from a release-notes page as proposed-addition dicts."""
    entries: list[dict] = []
    for li_m in _LISTITEM_RE.finditer(html):
        body = li_m.group(1)
        # Use the FIRST <p> as the summary title; usually "Fix ... (Author Name)".
        first_p = _FIRST_P_RE.search(body)
        if not first_p:
            continue
        summary = _clean_summary(unescape(_strip_tags(first_p.group(1))))
        if not summary:
            continue

        commit_match = _COMMIT_LINK_RE.search(body)
        details = unescape(_strip_tags(body))
        entries.append(_release_entry(summary, details, commit_match[1] if commit_match else None,
                                      major=major, minor=int(minor), doc_link=doc_link))
    return entries


def _release_entry(
    summary: str, details: str, commit: str | None, *, major: str, minor: int, doc_link: str,
) -> dict:
    if commit:
        issue_id = f"PG{major}-{commit[:9]}"
    else:
        digest = hashlib.sha1(summary.encode("utf-8")).hexdigest()[:8]
        issue_id = f"PG{major}-FIX-{digest}"
    return {
        "issue_id": issue_id,
        "summary": summary,
        "doc_link": doc_link,
        "fixed_in_minor": minor,
        "_severity": _classify(summary),
        "_details": details,
        "_commit": commit,
        "_cve_refs": [cve for group in _CVE_ATTRIBUTION_RE.findall(details)
                      for cve in re.findall(_CVE_ID, group)],
    }


_COMMIT_URL_RE = re.compile(r"https://postgr\.es/c/([0-9a-f]{6,})")
_CHANGES_TITLE_RE = re.compile(r"(?:[A-Z]\.[0-9]+\.[0-9]+\. )?Changes(?: #)?")
_DOCBOOK_ID_RE = re.compile(r"id-1(?:\.[0-9]+)+")
_UNPUBLISHED_RE = re.compile(
    r"(?:Note: )?(?:PostgreSQL )?([1-9][0-9]*)\.(0|[1-9][0-9]*) was never released"
    r"(?:, due to a regression discovered post-wrap)?\.", re.IGNORECASE,
)


@dataclass
class Patch:
    entries: list[dict]
    unpublished: set[tuple[str, int]]


def parse_release_patch(html: str, *, major: str, minor: int, doc_link: str) -> Patch:
    version = f"{major}.{minor}"
    release_id = f"RELEASE-{major}-{minor}"
    sections = [node for node in pgdg_html.parse(html).descendants("div")
                if node.has_class("sect1") and re.fullmatch(r"RELEASE-[0-9-]+", node.attrs.get("id") or "")]
    if len(sections) != 1 or sections[0].attrs.get("id") != release_id:
        raise ValueError(f"Unexpected PostgreSQL {version} release identity: {doc_link}")
    section = sections[0]
    titles = list(section.descendants("h2"))
    if (len(titles) != 1 or not titles[0].complete()
            or not re.fullmatch(rf"(?:[A-Z]\.[0-9]+\. )?Release {re.escape(version)}(?: #)?", titles[0].text())):
        raise ValueError(f"Unexpected PostgreSQL {version} release title: {doc_link}")

    changes = [node for node in section.children("div") if node.has_class("sect2")
               for titlepage in node.children("div") if titlepage.has_class("titlepage")
               for heading in titlepage.descendants("h3") if _CHANGES_TITLE_RE.fullmatch(heading.text())]
    if len(changes) != 1 or not section.closed or not changes[0].complete():
        raise ValueError(f"Missing or incomplete PostgreSQL {version} Changes section: {doc_link}")
    changes_section = changes[0]
    changes_id = changes_section.attrs.get("id") or ""
    if changes_id != f"{release_id}-CHANGES" and not _DOCBOOK_ID_RE.fullmatch(changes_id):
        raise ValueError(f"Unexpected PostgreSQL {version} Changes identity: {doc_link}")

    entries: list[dict] = []
    covered_items = 0
    malformed = f"Malformed PostgreSQL {version} Changes records: {doc_link}"
    if changes_section.has_direct_text():
        raise ValueError(malformed)
    blocks = list(changes_section.children())
    if (not blocks or blocks[0].tag != "div" or not blocks[0].has_class("titlepage")
            or any(block.tag != "div" or not block.has_class("itemizedlist") for block in blocks[1:])):
        raise ValueError(malformed)
    for block in blocks[1:]:
        lists = list(block.children())
        if (len(lists) != 1 or lists[0].tag != "ul" or not lists[0].has_class("itemizedlist")
                or block.has_direct_text() or lists[0].has_direct_text()):
            raise ValueError(malformed)
        items = list(lists[0].children())
        if not items:
            raise ValueError(malformed)
        for item in items:
            title = next(item.children(), None)
            if (item.tag != "li" or not item.has_class("listitem") or item.has_direct_text()
                    or title is None or title.tag != "p" or not (summary := _clean_summary(title.text()))):
                raise ValueError(malformed)
            commit = next((match[1] for anchor in item.descendants("a")
                           if (match := _COMMIT_URL_RE.fullmatch(anchor.attrs.get("href") or ""))), None)
            entry = _release_entry(summary, item.text(), commit, major=major, minor=minor, doc_link=doc_link)
            if commit:
                entry["issue_id"] = f"PG{major}-{commit}"
            entries.append(entry)
            covered_items += 1 + sum(1 for _ in item.descendants("li"))
    if not entries or covered_items != sum(1 for _ in changes_section.descendants("li")):
        raise ValueError(malformed)
    claims = {(match[1], int(match[2])) for p in section.children("p")
              if p.complete() and (match := _UNPUBLISHED_RE.fullmatch(p.text()))}
    return Patch(entries, claims)


# ---------- Filtering ----------

def _known_issue_ids(entries: list[dict]) -> set[str]:
    return {
        row[key]
        for row in entries
        for key in ("issue_id", "source_issue_id")
        if row.get(key)
    }


def filter_proposed(
    entries: list[dict],
    existing: list[dict],
    *,
    majors: list[str],
    min_severity: str = "medium",
    top_per_major: int = DEFAULT_TOP_PER_MAJOR,
    existing_cves: set[str] | None = None,
) -> list[dict]:
    """Reduce scraped listitems to a human-reviewable proposal set.

    - Skip fixes matching a catalog ID, original source ID, or (summary, major).
    - Skip items whose CVE attribution is already curated in data/cves.json.
    - Keep only entries whose severity is >= min_severity.
    - Limit to N entries per major, highest severity first.
    """
    sev_rank = {"low": 0, "medium": 1, "high": 2}
    threshold = sev_rank[min_severity]

    existing_ids = _known_issue_ids(existing)
    existing_keys = {
        (_norm_summary(row["summary"]), m.group(1))
        for row in existing
        if row.get("summary") and (m := _ISSUE_MAJOR_RE.match(row["issue_id"]))
    }

    # Filter + score.
    qualifying = []
    for entry in entries:
        major = doc_link_major(entry["doc_link"])
        if major not in majors:
            continue
        if entry["issue_id"] in existing_ids:
            continue
        if (_norm_summary(entry["summary"]), major) in existing_keys:
            continue
        if existing_cves and set(entry.get("_cve_refs", ())) & existing_cves:
            continue
        sev = entry["_severity"]
        if sev_rank[sev] < threshold:
            continue
        qualifying.append(entry)

    # Group by major; sort each group by severity desc, then by minor desc, then by id.
    by_major: dict[str, list[dict]] = {m: [] for m in majors}
    for entry in qualifying:
        major = doc_link_major(entry["doc_link"])
        by_major.setdefault(major, []).append(entry)
    result: list[dict] = []
    for major in majors:
        items = by_major.get(major, [])
        items.sort(key=lambda e: (-sev_rank[e["_severity"]], -e["fixed_in_minor"], e["issue_id"]))
        result.extend(items[:top_per_major])
    return result


_DOC_LINK_MAJOR_RE = re.compile(r"/release/(\d+)\.(\d+)/?")


def doc_link_major(doc_link: str) -> str:
    m = _DOC_LINK_MAJOR_RE.search(doc_link)
    return m.group(1) if m else ""


def to_json_format(proposed: list[dict]) -> list[dict]:
    """Strip internal fields; return only the keys the JSON schema uses."""
    return [
        {
            "issue_id": p["issue_id"],
            "summary": p["summary"],
            "doc_link": p["doc_link"],
            "fixed_in_minor": p["fixed_in_minor"],
        }
        for p in proposed
    ]


# ---------- File IO ----------

def load_existing() -> list[dict]:
    if not BUGS_JSON.exists():
        return []
    return json.loads(BUGS_JSON.read_text()).get("bugs", [])


def load_existing_cves() -> set[str]:
    if not CVES_JSON.exists():
        return set()
    return {row["cve_id"] for row in json.loads(CVES_JSON.read_text()).get("cves", [])}


def merge_into_data(proposed: list[dict]) -> None:
    """Patch data/known_bugs.json in place with the proposed additions."""
    doc = json.loads(BUGS_JSON.read_text())
    doc.setdefault("bugs", [])
    existing_ids = _known_issue_ids(doc["bugs"])
    existing_keys = {
        (_norm_summary(row["summary"]), m.group(1))
        for row in doc["bugs"]
        if row.get("summary") and (m := _ISSUE_MAJOR_RE.match(row["issue_id"]))
    }
    for row in to_json_format(proposed):
        if row["issue_id"] in existing_ids:
            continue
        m = _ISSUE_MAJOR_RE.match(row["issue_id"])
        if m and (_norm_summary(row["summary"]), m.group(1)) in existing_keys:
            continue
        doc["bugs"].append(row)
    from datetime import date
    doc["last_reviewed"] = date.today().isoformat()
    # Stable sort: by major, then minor desc, then id.
    doc["bugs"].sort(key=lambda r: (r["issue_id"].split("-")[0], -int(r["fixed_in_minor"]), r["issue_id"]))
    BUGS_JSON.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")


# ---------- CLI ----------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--propose", action="store_true", default=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--majors", default=",".join(DEFAULT_MAJORS))
    p.add_argument("--revisions-back", type=int, default=DEFAULT_REVISIONS_BACK)
    p.add_argument("--top-per-major", type=int, default=DEFAULT_TOP_PER_MAJOR)
    p.add_argument(
        "--min-severity", choices=["low", "medium", "high"], default="medium",
        help="drop entries below this severity band (default medium)",
    )
    p.add_argument(
        "--index-url", default=PGDG_RELEASE_INDEX,
        help="release-notes index URL (override for testing)",
    )
    p.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    args = p.parse_args(argv)

    majors = [m.strip() for m in args.majors.split(",") if m.strip()]

    # ---- Fetch release index ----
    try:
        index_html = _fetch(args.index_url, user_agent=args.user_agent)
    except Exception as exc:
        print(f"scout: index fetch failed: {exc}", file=sys.stderr)
        return 2

    if index_html is None:
        print("scout: index returned 404/410", file=sys.stderr)
        return 2

    recent = list_recent_releases(index_html, majors=majors, revisions_back=args.revisions_back)
    if not any(recent.values()):
        print("scout: index returned no recent releases for our majors", file=sys.stderr)
        return 2

    # ---- Fetch each candidate release page ----
    all_entries: list[dict] = []
    skipped: list[str] = []
    for major in majors:
        minors = recent.get(major, [])
        # Take the most recent N releases per major.
        for minor in minors[-args.revisions_back:]:
            url = f"{PGDG_DOCS_BASE}/release/{major}.{minor}/"
            try:
                html = _fetch(url, user_agent=args.user_agent)
            except Exception as exc:
                print(f"scout: page fetch failed {major}.{minor}: {exc}", file=sys.stderr)
                continue
            if html is None:
                # 404 / 410: PGDG indexing gap. Skip and continue.
                skipped.append(f"{major}.{minor}")
                continue
            all_entries.extend(parse_release_page(
                html, major=major, minor=minor, doc_link=url,
            ))

    if skipped and args.check:
        for s in skipped:
            print(f"scout: skipped {s} (404/410 from PGDG)", file=sys.stderr)

    # ---- Filter + propose ----
    existing = load_existing()
    proposed = filter_proposed(
        all_entries, existing,
        majors=majors,
        min_severity=args.min_severity,
        top_per_major=args.top_per_major,
        existing_cves=load_existing_cves(),
    )
    cleaned = to_json_format(proposed)

    # ---- Mode dispatch ----
    if args.check:
        if cleaned:
            print(f"FAIL: {len(cleaned)} new bug-fix proposal(s) pending review", file=sys.stderr)
            print(json.dumps(cleaned, indent=2, ensure_ascii=False))
            return 1
        print("ok: no new bug-fix proposals pending")
        return 0

    if args.write:
        if not cleaned:
            print("scout: --write invoked but no new proposals", file=sys.stderr)
            return 0
        if not args.yes:
            print("scout: --write requires --yes to confirm overwrite of data/known_bugs.json", file=sys.stderr)
            return 2
        merge_into_data(proposed)
        print(f"scout: wrote {len(cleaned)} entry/entries into {BUGS_JSON.relative_to(REPO_ROOT)}")
        return 0

    print(json.dumps(cleaned, indent=2, ensure_ascii=False))
    if cleaned:
        majors_repr = ",".join(majors)
        print(
            f"\n# ({len(cleaned)} proposal(s); min severity {args.min_severity}; majors {majors_repr}; "
            f"top {args.top_per_major}/major)",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
