#!/usr/bin/env python3
"""Scrape the PostgreSQL security index and propose new CVE entries for data/cves.json.

Source of truth for the live CVE catalog:
    https://www.postgresql.org/support/security/?cve=title

Workflow:
  Default --propose    Fetch the index, parse out CVEs, print the proposed
                       additions vs. data/cves.json as a JSON snippet. No
                       files are modified.
  --check              CI mode: exit non-zero when any additions are
                       pending (the GitHub Action uses this to decide
                       whether to open a PR).
  --write --yes        Patch data/cves.json with the proposed additions.
                       Use --yes to skip the confirmation prompt.

Inclusion rule (project policy):
  - CVE must affect at least one of PG 15, 16, 17, 18 (--majors 15,16,17,18).
  - CVSS v3 base score must be >= 7.0 (--min-cvss 7.0).
  - Skip CVEs already in data/cves.json.

No external dependencies: uses urllib.request and the standard HTML parser.
"""

from __future__ import annotations

import argparse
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

PGDG_URL = "https://www.postgresql.org/support/security/?cve=title"
PGDG_BASE = "https://www.postgresql.org"

REPO_ROOT = Path(__file__).resolve().parent.parent
CVES_JSON = REPO_ROOT / "data" / "cves.json"

DEFAULT_MIN_CVSS = 7.0
DEFAULT_MAJORS = ["15", "16", "17", "18"]
DEFAULT_USER_AGENT = "pgFirstAid-scraper/0.1 (+https://github.com/bringnow/pgFirstAid)"


# ---------- Parsing ----------

PGDG_MAJOR_RE = re.compile(r"[1-9][0-9]+|[1-9]\.(?:0|[1-9][0-9]*)")
_CVE_LINK_RE = re.compile(r"/support/security/(CVE-[0-9]{4}-[0-9]+)/")
_CVSS_LINK_PREFIX = "https://nvd.nist.gov/vuln-metrics/"
_SECURITY_HEADERS = ["Reference", "Affected", "Fixed", "Component & CVSS v3 Base Score", "Description"]


def parse_pgdg_table(
    html_text: str, *, majors: set[str] | None = None, strict: bool = False,
) -> list[dict]:
    """Parse PGDG advisories, returning fixed-version mappings for the requested majors."""
    table = next((node for node in pgdg_html.parse(html_text).descendants("table")
                  if node.has_class("table") and node.has_class("table-striped")), None)
    if table is None:
        raise RuntimeError("PGDG index table not found; markup may have changed")
    bodies = list(table.children("tbody"))
    if strict:
        malformed = "Malformed PGDG security index table"
        if [child.tag for child in table.children()] != ["thead", "tbody"]:
            raise ValueError(malformed)
        head, body = table.children()
        header_rows = list(head.children())
        if (
            not table.closed or table.has_direct_text()
            or not head.complete() or head.has_direct_text()
            or not body.closed or body.has_direct_text()
            or len(header_rows) != 1 or header_rows[0].tag != "tr" or header_rows[0].has_direct_text()
        ):
            raise ValueError(malformed)
        headers = list(header_rows[0].children())
        if any(cell.tag != "th" for cell in headers) or [cell.text() for cell in headers] != _SECURITY_HEADERS:
            raise ValueError(malformed)

    entries: list[dict] = []
    seen: set[str] = set()
    for row in (row for body in bodies for row in body.children()):
        cells = list(row.children())
        if (row.tag != "tr" or len(cells) != 5 or any(cell.tag != "td" for cell in cells)
                or (strict and (not row.complete() or row.has_direct_text() or any(row.descendants("tr"))))):
            if strict:
                raise ValueError("Malformed PGDG security index row: expected five cells")
            continue
        references = [(anchor, match) for anchor in cells[0].descendants("a")
                      if (match := _CVE_LINK_RE.fullmatch(anchor.attrs.get("href") or ""))]
        if strict and (len(references) != 1 or references[0][0].text() != references[0][1][1]):
            raise ValueError("Malformed PGDG security index row: missing or contradictory CVE reference")
        if not references:
            continue
        _, ref = references[0]
        cve_id = ref[1]
        if strict and any(
            match[1] != cve_id for anchor in cells[4].descendants("a")
            if (match := _CVE_LINK_RE.fullmatch(anchor.attrs.get("href") or ""))
            and anchor.text().casefold() == "more details"
        ):
            raise ValueError(f"Contradictory CVE reference in details for {cve_id}")
        if strict and cve_id in seen:
            raise ValueError(f"Duplicate PGDG advisory for {cve_id}")
        seen.add(cve_id)

        affected = [value.strip() for value in cells[1].text().split(",")]
        fixed = [value.strip() for value in cells[2].text().split(",")]
        if strict:
            if (any(not PGDG_MAJOR_RE.fullmatch(major) for major in affected)
                    or len(set(affected)) != len(affected)):
                raise ValueError(f"Invalid affected majors for {cve_id}")
            if len(affected) != len(fixed):
                raise ValueError(f"Mismatched affected and fixed columns for {cve_id}")
        else:
            affected = [major for major in affected if major]
            fixed = [version for version in fixed if version]
            if len(affected) != len(fixed):
                continue

        fixed_in: dict[str, int] = {}
        for major, version in zip(affected, fixed):
            prefix, _, minor = version.rpartition(".")
            if prefix != major or not re.fullmatch(r"0|[1-9][0-9]*", minor):
                if strict:
                    raise ValueError(f"Invalid fixed version for {cve_id}: {version!r} (affected major {major})")
                continue
            if majors is None or major in majors:
                fixed_in[major] = int(minor)

        score = next((anchor.text() for anchor in cells[3].descendants("a")
                      if (anchor.attrs.get("href") or "").startswith(_CVSS_LINK_PREFIX)), "")
        cvss = float(score) if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", score) else -1.0
        summary = re.sub(r"\s*more details\s*$", "", cells[4].text(), flags=re.IGNORECASE)
        if not summary or not 0.0 <= cvss <= 10.0:
            if strict:
                raise ValueError(f"Incomplete PGDG advisory for {cve_id}: missing description or invalid score")
            continue
        if fixed_in:
            entries.append({
                "cve_id": cve_id,
                "cvss": cvss,
                "summary": summary,
                "doc_link": PGDG_BASE + ref[0],
                "fixed_in": fixed_in,
                "_affected": affected,
                "_fixed_raw": fixed,
            })
    if strict and not entries:
        raise ValueError("PGDG security index contains no in-scope advisories")
    return entries


# ---------- Filtering ----------

def filter_proposed(
    entries: list[dict],
    existing: list[dict],
    *,
    min_cvss: float,
    majors: list[str],
) -> list[dict]:
    """Return entries that should be ADDED to data/cves.json.

    Rule: must affect at least one of `majors`, must be at least `min_cvss`,
    must not already be present by cve_id.
    """
    majors_set = set(majors)
    existing_ids = {row["cve_id"] for row in existing}
    additions: list[dict] = []
    for entry in entries:
        if entry["cve_id"] in existing_ids:
            continue  # already curated
        if entry["cvss"] < min_cvss:
            continue  # below severity threshold
        if not (set(entry["fixed_in"]) & majors_set):
            continue  # doesn't affect any of our majors
        additions.append(entry)
    # Highest CVSS first; deterministic tiebreaker on id.
    additions.sort(key=lambda e: (-e["cvss"], e["cve_id"]))
    return additions


def to_json_format(proposed: list[dict]) -> list[dict]:
    """Strip internal fields; return only the keys the JSON schema uses."""
    return [
        {
            "cve_id": p["cve_id"],
            "cvss": p["cvss"],
            "summary": p["summary"],
            "doc_link": p["doc_link"],
            "fixed_in": p["fixed_in"],
        }
        for p in proposed
    ]


# ---------- File IO ----------

def load_existing() -> list[dict]:
    if not CVES_JSON.exists():
        return []
    return json.loads(CVES_JSON.read_text()).get("cves", [])


def merge_into_data(proposed: list[dict]) -> None:
    """Patch data/cves.json in place with the proposed additions."""
    doc = json.loads(CVES_JSON.read_text())
    doc.setdefault("cves", [])
    by_id = {row["cve_id"]: row for row in doc["cves"]}
    for row in to_json_format(proposed):
        if row["cve_id"] in by_id:
            continue
        doc["cves"].append(row)
    # Bump last_reviewed.
    from datetime import date
    doc["last_reviewed"] = date.today().isoformat()
    # Re-sort: by CVSS desc, then cve_id, for stable diffs.
    doc["cves"].sort(key=lambda r: (-float(r["cvss"]), r["cve_id"]))
    CVES_JSON.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")


# ---------- HTTP ----------

def _resolve_cafile() -> str | None:
    """Find a usable CA bundle, or None to fall back to system default.

    Some Python builds (notably Python 3.14 on Nix) ship with ssl.get_default_verify_paths()
    pointing at /etc/ssl/cert.pem that doesn't exist, which makes urllib
    fail with CERTIFICATE_VERIFY_FAILED. We try a few well-known paths.
    """
    import ssl
    import os
    candidates = [
        os.environ.get("SSL_CERT_FILE"),
        os.environ.get("CURL_CA_BUNDLE"),
        "/etc/ssl/certs/ca-certificates.crt",      # Debian/Ubuntu/GitHub Actions
        "/etc/ssl/certs/ca-bundle.crt",             # RHEL/CentOS
        "/etc/pki/tls/certs/ca-bundle.crt",         # older RHEL
        "/etc/ssl/cert.pem",                         # macOS / some Python distros
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    # Fall back to whatever Python's ssl layer thinks is correct.
    default = ssl.get_default_verify_paths()
    return default.cafile or (default.capath if os.path.isdir(default.capath or "") else None)


def fetch_pgdg_index(url: str = PGDG_URL, user_agent: str = DEFAULT_USER_AGENT, timeout: float = 30.0) -> str:
    import ssl
    ctx = ssl.create_default_context()
    cafile = _resolve_cafile()
    if cafile and os.path.isfile(cafile):
        ctx.load_verify_locations(cafile)
    elif cafile and os.path.isdir(cafile):
        ctx.load_verify_locations(capath=cafile)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read().decode("utf-8", "replace")


# ---------- CLI ----------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--propose", action="store_true", default=True,
                      help="print proposed additions as JSON (default)")
    mode.add_argument("--check", action="store_true",
                      help="CI mode: exit non-zero when additions are pending")
    mode.add_argument("--write", action="store_true",
                      help="patch data/cves.json with proposed additions (use with --yes)")
    p.add_argument("--yes", action="store_true",
                   help="skip confirmation prompt for --write")
    p.add_argument("--min-cvss", type=float, default=DEFAULT_MIN_CVSS,
                   help=f"include CVEs at or above this CVSS v3 score (default {DEFAULT_MIN_CVSS})")
    p.add_argument("--majors", default=",".join(DEFAULT_MAJORS),
                   help=f"comma-separated PG major versions to consider (default {','.join(DEFAULT_MAJORS)})")
    p.add_argument("--url", default=PGDG_URL, help="PGDG URL (override for testing)")
    p.add_argument("--user-agent", default=DEFAULT_USER_AGENT,
                   help="User-Agent header for the HTTP request")
    args = p.parse_args(argv)

    majors = [m.strip() for m in args.majors.split(",") if m.strip()]

    # ---- Fetch + parse ----
    try:
        html = fetch_pgdg_index(url=args.url, user_agent=args.user_agent)
    except Exception as exc:
        print(f"scraper: HTTP fetch failed: {exc}", file=sys.stderr)
        return 2

    try:
        entries = parse_pgdg_table(html, majors=set(majors))
    except RuntimeError as exc:
        print(f"scraper: parse failed: {exc}", file=sys.stderr)
        return 2

    # ---- Filter + propose ----
    existing = load_existing()
    proposed = filter_proposed(entries, existing, min_cvss=args.min_cvss, majors=majors)
    cleaned = to_json_format(proposed)

    # ---- Mode dispatch ----
    if args.check:
        if cleaned:
            print(f"FAIL: {len(cleaned)} new CVE(s) pending for review "
                  f"(see data/cves.json and propose output)", file=sys.stderr)
            print(json.dumps(cleaned, indent=2, ensure_ascii=False))
            return 1
        print("ok: no new CVEs pending")
        return 0

    if args.write:
        if not cleaned:
            print("scraper: --write invoked but no new CVEs to add", file=sys.stderr)
            return 0
        if not args.yes:
            print("scraper: --write requires --yes to confirm overwrite of data/cves.json", file=sys.stderr)
            return 2
        merge_into_data(proposed)
        print(f"scraper: wrote {len(cleaned)} entry/entries into {CVES_JSON.relative_to(REPO_ROOT)}")
        return 0

    # Default: print proposed as JSON
    print(json.dumps(cleaned, indent=2, ensure_ascii=False))
    if cleaned:
        print(f"\n# ({len(cleaned)} proposed addition(s); threshold CVSS >= {args.min_cvss}, majors {majors})",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
