#!/usr/bin/env python3
"""Mask identifiers and secrets in live test output before it is published.

`stream` copies standard input to standard output one line at a time, so a job
log stays live. `junit` writes a masked copy of a raw JUnit XML report to a
separate published path, and writes nothing there when masking fails. Each GUID
and each configured resource group becomes a placeholder numbered within one
stream or report, so equal and differing values stay visible. Tokens,
credentials, SAS signatures, account keys and Site override values are hidden.

Configured values come from the environment, never the command line:
`MASK_RESOURCE_GROUPS` lists group names separated by commas, and
`SITE_OVERRIDES` holds the override JSON. Both match without regard to case.
Credentials are masked first, so a configured value inside a token cannot
split it. An override value is also masked in its JSON and Python escaped
forms.
"""

import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path

# A canonical GUID, also inside a compound identifier such as `name_<guid>`.
GUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# pytest shortens a long value around `...`, which can cut a GUID.
GUID_PART = re.compile(r"[0-9a-fA-F-]{4,}(?=\.\.\.)|(?<=\.\.\.)[0-9a-fA-F-]{4,}")
SECRETS = (
    (re.compile(r"""(\bauthorization["']?\s*[:=]\s*["']?)[^"'\r\n]+""", re.IGNORECASE), r"\1<secret>"),
    (re.compile(r"(\bbearer\s+)[\w.~+/-]+=*", re.IGNORECASE), r"\1<token>"),
    (re.compile(r"eyJ[\w-]{8,}\.[\w-]+\.[\w-]*"), "<token>"),
    (re.compile(r"(sig=)[^&\s'\"]+", re.IGNORECASE), r"\1<secret>"),
    (re.compile(r"(AccountKey=)[^;\s'\"]+", re.IGNORECASE), r"\1<secret>"),
)


# Encoders that keep JSON safe inside HTML also escape these characters.
HTML_ESCAPES = str.maketrans({"<": "\\u003c", ">": "\\u003e", "&": "\\u0026", "'": "\\u0027"})


def _credentials(text: str) -> str:
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
    return text


def _forms(value: str) -> set[str]:
    """The value, its JSON and Python escaped forms, and each form after credential masking."""
    forms = {value, repr(value)[1:-1]}
    for ascii_only in (True, False):
        escaped = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
        for form in (escaped, escaped.replace("/", "\\/")):
            forms.update({form, form.translate(HTML_ESCAPES)})
    return forms | {_credentials(form) for form in forms}


def _literals(values) -> re.Pattern[str] | None:
    # The longest value goes first, so a value that contains another is hidden whole.
    values = sorted({value for value in values if value and not GUID.fullmatch(value)}, key=len, reverse=True)
    return re.compile("|".join(map(re.escape, values)), re.IGNORECASE) if values else None


def configured(environ=os.environ) -> tuple[list[str], list[str]]:
    """Return the configured group names and the Site override strings with their lines."""
    groups = [name for name in re.split(r"[\s,]+", environ.get("MASK_RESOURCE_GROUPS", "")) if name]
    raw = environ.get("SITE_OVERRIDES", "")
    document = json.loads(raw) if raw.strip() else {}
    if not isinstance(document, dict):
        raise ValueError("Overrides must map Site names to field mappings.")
    # The Site names and every string value, as the job log masks them.
    strings = set(document)

    def collect(value: object) -> None:
        if isinstance(value, str):
            strings.add(value)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(document)
    strings.update(line.strip() for value in list(strings) for line in value.splitlines())
    return groups, sorted(strings)


class Masker:
    """Mask text, numbering each distinct GUID and group in the order it first appears."""

    def __init__(self, groups=(), secrets=()) -> None:
        self.guids: dict[str, str] = {}
        self.groups: dict[str, str] = {}
        self.group_names = _literals(groups)
        self.secret_values = _literals(form for value in secrets for form in _forms(value))

    def _number(self, match: re.Match[str]) -> str:
        return self.guids.setdefault(match[0], f"<guid-{len(self.guids) + 1}>")

    def _group(self, match: re.Match[str]) -> str:
        return self.groups.setdefault(match[0].casefold(), f"<resource-group-{len(self.groups) + 1}>")

    def __call__(self, text: str) -> str:
        text = _credentials(text)
        if self.secret_values:
            text = self.secret_values.sub("<secret>", text)
        if self.group_names:
            text = self.group_names.sub(self._group, text)
        return GUID_PART.sub("<guid-part>", GUID.sub(self._number, text))


def mask_stream(source, target, mask: Masker) -> None:
    for line in iter(source.readline, ""):
        target.write(mask(line))
        target.flush()


def mask_junit(source: Path, target: Path, mask: Masker) -> None:
    """Mask every text and attribute value into the target, which appears only once it is complete."""
    tree = ElementTree.parse(source)
    for element in tree.iter():
        element.text = element.text and mask(element.text)
        element.tail = element.tail and mask(element.tail)
        for key, value in list(element.attrib.items()):
            element.attrib[key] = mask(value)
    partial = target.with_name(target.name + ".partial")
    tree.write(partial, encoding="utf-8", xml_declaration=True)
    os.replace(partial, target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mask identifiers and secrets in live test output.")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("stream", help="Mask standard input to standard output.")
    junit = modes.add_parser("junit", help="Write a masked copy of a JUnit XML report. A missing report is skipped.")
    junit.add_argument("source", type=Path, help="The raw report, which is never published.")
    junit.add_argument("target", type=Path, help="The published report.")
    arguments = parser.parse_args(argv)
    try:
        mask = Masker(*configured())
    except (ValueError, RecursionError):
        print("The configured values to mask could not be read.", file=sys.stderr)
        return 1
    if arguments.mode == "stream":
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
        mask_stream(sys.stdin, sys.stdout, mask)
        return 0
    source, target = arguments.source, arguments.target
    if source.resolve() == target.resolve():
        print("The published report must be a separate path from the raw report.", file=sys.stderr)
        return 1
    target.unlink(missing_ok=True)
    if not source.exists():
        print(f"The JUnit report {source.name} does not exist, so nothing was published.")
        return 0
    try:
        mask_junit(source, target, mask)
    except Exception:  # Any failure publishes nothing, whatever its cause.
        target.unlink(missing_ok=True)
        target.with_name(target.name + ".partial").unlink(missing_ok=True)
        print(f"The JUnit report {source.name} could not be masked, so nothing was published.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
