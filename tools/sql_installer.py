from __future__ import annotations

import re

MARKER = b"-- pgFirstAid atomic installer"
HEADER = MARKER + b" v1\n"
WRAPPER = re.compile(
    re.escape(HEADER)
    + rb"DO (?P<tag>\$pgfirstaid_install(?:_[0-9]+)?\$)\nBEGIN\n"
    + rb"(?P<body>.*)\nEND;\n(?P=tag);\n\Z",
    re.DOTALL,
)
STAGED_MAIN_DECLARATION = b"\nfunction pg_temp._pgfirstaid_stage2_main()\n"
STAGED_MAIN = re.compile(
    rb"returns table \([^)]*\) as (?P<tag>\$\$|\$pgfirstaid_main(?:_[0-9]+)?\$)\n"
    rb"(?P<body>.*)\n(?P=tag)(?= language plpgsql;\n\n-- GENERATED function_installer BEGIN\n)",
    re.DOTALL,
)


class InstallerWrapperError(ValueError):
    pass


def unwrap_installer(data: bytes) -> bytes:
    if not data.startswith(MARKER):
        return data
    # The final boundary remains authoritative after generated data adds an old tag.
    match = WRAPPER.fullmatch(data)
    if match is None:
        raise InstallerWrapperError(
            "malformed pgFirstAid installer wrapper; restore its generated "
            "header and final END/dollar-tag boundary before regenerating"
        )
    return match["body"]


def _available_dollar_tag(body: bytes, stem: bytes) -> bytes:
    number = 0
    tag = b"$" + stem + b"$"
    while tag in body:
        number += 1
        tag = b"$" + stem + b"_%d$" % number
    return tag


def wrap_installer(body: bytes) -> bytes:
    tag = _available_dollar_tag(body, b"pgfirstaid_install")
    return HEADER + b"DO " + tag + b"\nBEGIN\n" + body + b"\nEND;\n" + tag + b";\n"


def _refresh_staged_main(body: bytes) -> bytes:
    catalog_start = body.find(b"-- GENERATED cves BEGIN")
    start = body.find(STAGED_MAIN_DECLARATION, 0, catalog_start)
    if start == -1:
        return body
    match = STAGED_MAIN.match(body, start + len(STAGED_MAIN_DECLARATION))
    if match is None:
        raise InstallerWrapperError("malformed pgFirstAid staged main function boundary")
    main_body = match["body"]
    tag = b"$$"
    if tag in main_body:
        tag = _available_dollar_tag(main_body, b"pgfirstaid_main")
    return body[:match.start("tag")] + tag + b"\n" + main_body + b"\n" + tag + body[match.end():]


def refresh_installer(data: bytes) -> bytes:
    body = unwrap_installer(data)
    return wrap_installer(_refresh_staged_main(body)) if data.startswith(MARKER) else data
