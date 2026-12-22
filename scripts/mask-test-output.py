#!/usr/bin/env python3
"""Mask identifiers and secrets in live test output before it is published.

`stream` copies standard input to standard output one line at a time, so a job
log stays live. `junit` writes a masked copy of a raw JUnit XML report to a
separate published path, and writes nothing there when masking fails. Each GUID
and each configured resource group becomes a placeholder numbered within one
stream or report, so equal and differing values stay visible. Tokens,
credentials, SAS signatures, account keys and Site override values are hidden.

Configured values come from the environment, never the command line:
`MASK_RESOURCE_GROUPS` lists group names separated by commas, `MASK_VALUES`
lists other names the same way, such as the Arc cluster name, `SITE_OVERRIDES`
holds the override JSON, whose Site names and string values are masked, and
`INTEGRATION_SELECTOR` holds the Site selector. The selector is masked whole,
and so is each `name=` value in it, with a Site file's name also without its
folder and YAML suffix, since pytest can print a selected Site's name bare.
A Site selected by other keys alone is not known here. `MASK_VALUES_FILE` names
a file of more values, one a line, that the tests add as they read private
names, such as a storage account's. The stream also masks each value added to
it while it runs, from the next line it reads.

Guaranteed: configured values are masked in their plain form under full Unicode
case folding, so `ß` matches `SS` and the ligature `ﬁ` matches `fi`. GUIDs
match without regard to case. Both are also masked in each of these
single-layer encodings: URL encoding (`quote` with `safe=""` and with the
default), form encoding (`quote_plus`, also keeping slashes), JSON escaping
(ASCII or not, with an escaped slash, with HTML-safe escapes) and Python
escaping (`repr`, and backslash-escaped quotes with or without doubled
backslashes). One two-layer form is also covered: the Python `repr` of a JSON
string, as pytest prints it, in either quote style. In an encoded form, ASCII
letters match in any case, and a value written entirely in upper case, lower
case or case-folded form is covered. Matching is per line, after terminal
escape codes are removed, and takes time linear in the length of the line. A
JUnit report is published only after masking succeeds. Its count, duration,
line and timestamp attributes stay as written when they hold only such a value,
so the report stays valid.

Best effort: common credential formats (Authorization headers, bearer tokens,
SharedKey signatures, JWTs, SAS signatures and account keys) are masked in
their plain, URL encoded and JSON escaped forms, also where quotes, colons and
spaces are written as `\\u` escapes. Credentials, configured values, groups and
GUIDs are all found in the same text and replaced once, so a credential and a
configured value cannot split each other. An overlap that includes a credential
takes that credential's placeholder, `<token>` or `<secret>`.

Not covered: encodings not listed here, such as base64 or HTML entities, other
nested or repeated encodings, composed versus decomposed forms and other
canonical or compatibility normalizations, full-width letters, mixed case of
non-ASCII letters inside an encoded form, values split across lines, and
numbers and booleans in Site overrides.

A value that overlaps a GUID, a credential or another value is hidden together
with it. Logging commands in the output are made inert, so test output cannot
drive the CI host.
"""

import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from urllib.parse import quote, quote_plus

# A canonical GUID, also inside a compound identifier such as `name_<guid>`.
GUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# pytest shortens a long value around `...`, which can cut a GUID. A part before `...` starts where a
# hexadecimal run starts, so a long run is read once and the time stays linear.
GUID_PART = re.compile(r"(?<![0-9a-fA-F-])[0-9a-fA-F-]{4,}(?=\.\.\.)|(?<=\.\.\.)[0-9a-fA-F-]{4,}")
# pytest writes an escape character into a JUnit report as the text `#x1B`, and a bell as `#x07`.
ESCAPE, BELL = r"(?:\x1b|#x1B)", r"(?:\x07|#x07)"
# Control sequences (CSI), operating system commands (OSC) that end with a bell or ESC \ or at the
# line end, and the other escapes.
ANSI = re.compile(
    ESCAPE + r"(?:\[[0-?]*[ -/]*[@-~]"
    r"|\](?:(?!" + BELL + "|" + ESCAPE + r").)*(?:" + BELL + "|" + ESCAPE + r"\\)?"
    r"|[ -/]*[0-~])"
)
# A credential can be URL encoded, form encoded or JSON escaped, so each separator and token character
# also matches in those forms, and the whole credential is replaced. Group 1 of each pattern is the
# prefix that stays visible, such as `bearer ` or `sig=`, and the rest becomes the placeholder.
EQUALS = r"(?:=|%3D|\\u003d)"
COLON = r"(?::|%3A|\\u003a)"
QUOTE = r"(?:\\?[\"']|%2[27]|\\u002[27])"
SPACE = r"(?:\s|%20|\+|\\u0020)"
# A keyword starts after a character that is not part of a word, or after an encoded character.
START = r"(?:(?<!\w)|(?<=%[0-9a-f]{2})|(?<=\\u[0-9a-f]{4}))"
TOKEN = r"(?:[\w.~+/=-]|\\/|%(?:2B|2F|3D)|\\u00(?:2b|2f|3d))+"
SECRETS = (
    (re.compile(r"(" + START + "authorization" + QUOTE + "?" + SPACE + "*(?:" + COLON + "|" + EQUALS + ")" + SPACE
                + "*" + QUOTE + r"?)(?:(?!" + QUOTE + r")[^\"'\r\n])+", re.IGNORECASE), "<secret>"),
    (re.compile(r"(" + START + "bearer" + SPACE + "+)" + TOKEN, re.IGNORECASE), "<token>"),
    (re.compile(r"(" + START + "sharedkey" + SPACE + r"+)[\w.-]+" + COLON + TOKEN, re.IGNORECASE), "<secret>"),
    # A token starts at the first `eyJ` of a run, so a long run is read once and the time stays linear.
    (re.compile(r"(?<![\w-])((?:(?!eyJ)[\w-])*)eyJ[\w-]{8,}\.[\w-]+\.[\w-]*"), "<token>"),
    (re.compile(r"(sig" + EQUALS + r")(?:(?!%26|\\u0026)[^&\s'\"])+", re.IGNORECASE), "<secret>"),
    (re.compile(r"(AccountKey" + EQUALS + r")(?:(?!%3B|\\u003b)[^;\s'\"])+", re.IGNORECASE), "<secret>"),
)
# Azure Pipelines runs `##vso[` and `##[` commands anywhere in a line, and GitHub also runs the `##[`
# form. GitHub runs `::name::` workflow commands at the start of a line. A space after the prefix keeps
# each one readable but inert.
AGENT_COMMANDS = re.compile(r"(##(?:vso)?)\[", re.IGNORECASE)
WORKFLOW_COMMANDS = re.compile(r"^([^\S\r\n]*::)(?=[^\s:])", re.MULTILINE)
# Encoders that keep JSON safe inside HTML also escape these characters.
HTML_ESCAPES = str.maketrans({"<": "\\u003c", ">": "\\u003e", "&": "\\u0026", "'": "\\u0027"})
# The JUnit schema defines these attributes as counts, durations, line numbers or a timestamp. They stay as
# written when they hold only such a value, so a configured value such as `1` cannot make the report invalid.
SCHEMA_ATTRIBUTES = {"tests", "failures", "errors", "skipped", "disabled", "assertions", "time", "line", "timestamp"}
SCHEMA_VALUE = re.compile(r"\d+(?:\.\d+)?|\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?")


def _credentials(text: str):
    """Yield the span of each credential after its visible prefix, with the credential's placeholder."""
    for pattern, placeholder in SECRETS:
        for match in pattern.finditer(text):
            if match.end(1) < match.end():
                yield match.end(1), match.end(), placeholder, 0, ""


def _encoded(value: str) -> set[str]:
    """The value and its URL and form encoded forms."""
    return {value, quote(value, safe=""), quote(value), quote_plus(value), quote_plus(value, safe="/")}


def _python(value: str, mark: str) -> str:
    """The value as Python writes it inside a string literal quoted with the given mark."""
    return "".join("\\" + char if char in (mark, "\\") else char if char in "'\"" else repr(char)[1:-1]
                   for char in value)


def _escaped(value: str) -> set[str]:
    """The value and its escaped forms."""
    # Python escapes a quote with a backslash, and doubles a backslash, in either quoting style.
    doubled = value.replace("\\", "\\\\")
    forms = _encoded(value) | {repr(value)[1:-1], doubled.replace("'", "\\'"), doubled.replace('"', '\\"'),
                               value.replace("'", "\\'"), value.replace('"', '\\"')}
    escaped_json = set()
    for ascii_only in (True, False):
        escaped = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
        for form in (escaped, escaped.replace("/", "\\/")):
            escaped_json.update({form, form.translate(HTML_ESCAPES)})
    # pytest prints a string that holds JSON with repr, which escapes each JSON form once more.
    return forms | escaped_json | {_python(form, mark) for form in escaped_json for mark in "'\""}


def _forms(value: str) -> set[str]:
    """The value in each uniform case, and its escaped forms."""
    # Matching ignores case, but a non-ASCII letter encodes to other bytes or escapes in another case, so a
    # value that holds one is also encoded in upper and lower case. An ASCII letter matches in any case.
    cases = {value} if value.isascii() else {value, value.upper(), value.lower(), value.casefold()}
    return {form for cased in cases for form in _escaped(cased)}


def _folded(text: str) -> tuple[str, list[int] | None, list[int] | None]:
    """The text under full Unicode case folding, the index in the text of each folded character, and the
    index in the folded text where each character of the text starts, with the folded length last.

    Each character folds on its own and in place. Text whose characters each fold to one character,
    such as ASCII, needs neither list.
    """
    folded = text.casefold()
    if len(folded) == len(text):
        return folded, None, None
    offsets, starts = [], []
    for index, character in enumerate(text):
        starts.append(len(offsets))
        offsets.extend([index] * len(character.casefold()))
    starts.append(len(offsets))
    return folded, offsets, starts


def _literals(values, *, ignore_case: bool) -> re.Pattern[str] | None:
    """A pattern that finds every occurrence of the values, also where occurrences overlap.

    The longest value goes first, so a value that contains another is found whole. A value that is
    empty or only whitespace is ignored. A value shaped like a GUID stays, and the overlap rule lets a
    GUID match keep its numbered placeholder.
    """
    values = sorted({value for value in values if value.strip()}, key=len, reverse=True)
    if not values:
        return None
    return re.compile("(?=(" + "|".join(map(re.escape, values)) + "))", re.IGNORECASE if ignore_case else 0)


def _selected_names(selector: str) -> set[str]:
    """Each `name=` value of a Site selector, and a Site file's name without its folder and YAML suffix."""
    names = set()
    for term in selector.split(","):
        key, _, value = term.partition("=")
        value = value.strip()
        if key.strip() != "name" or not value:
            continue
        stem = re.sub(r"\.ya?ml$", "", re.split(r"[\\/]", value)[-1], flags=re.IGNORECASE)
        names.update(name for name in (value, stem) if name)
    return names


def configured(environ=os.environ) -> tuple[list[str], list[str]]:
    """Return the configured group names, and the other configured values with the lines of each."""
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
    # A selector that matches no Site appears in the fixture error, and a selected name anywhere.
    selector = environ.get("INTEGRATION_SELECTOR", "").strip()
    strings.add(selector)
    strings.update(_selected_names(selector))
    strings.update(re.split(r"[\s,]+", environ.get("MASK_VALUES", "")))
    strings.update(file_values(environ))
    strings.update(line.strip() for value in list(strings) for line in value.splitlines())
    return groups, sorted(strings)


def _values_file(environ=os.environ) -> Path | None:
    name = environ.get("MASK_VALUES_FILE", "")
    return Path(name) if name.strip() else None


def file_values(environ=os.environ) -> list[str]:
    """The values in the file that `MASK_VALUES_FILE` names, one a line. A file not written yet holds none.

    A file that cannot be read raises `OSError`, or `UnicodeDecodeError` for text that is not UTF-8, so a
    caller refuses to publish rather than miss a value. The test helpers read it at each call.
    """
    path = _values_file(environ)
    if path is None:
        return []
    try:
        return [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    except FileNotFoundError:
        return []


class Masker:
    """Mask text, numbering each distinct GUID and group in the order it first appears.

    A caller can add `rules`, patterns whose matches are found in the same pass as everything else,
    and `rewrite`, which replaces an overlap of rule matches and GUIDs that holds no credential and no
    configured value. The test helpers pass the engine's scrub rules and its scrub this way. A masker
    with a rewrite numbers nothing, so an overlap with a configured value reads `<secret>` and the
    masker holds no state that a later call or another masker's numbers could meet.
    """

    def __init__(self, groups=(), secrets=(), rules=(), rewrite=None) -> None:
        self.rules, self.rewrite = rules, rewrite
        self.guids: dict[str, str] = {}
        self.groups: dict[str, str] = {}
        # A group also matches in its encoded forms, and shares one placeholder with them. Each folded form
        # names its configured group, so a match carries that group to its placeholder.
        forms = {form: name for name in groups for form in _forms(name)}
        self.group_keys = {form.casefold(): name.casefold() for form, name in forms.items()}
        self.secrets: set[str] = set()
        # Exact matching finds what simple case folding equates, as before. Folded matching adds what only
        # full case folding equates, such as `ß` and `SS`. Both sets of matches are kept.
        self.exact = ((None, "secret"), (_literals(forms, ignore_case=True), "group"))
        self.folded = ((None, "secret"), (_literals(self.group_keys, ignore_case=False), "group"))
        self.add(secrets)

    def add(self, secrets) -> None:
        """Mask more configured values from the next text on, keeping each placeholder number given so far."""
        added = {form for value in secrets for form in _forms(value)} - self.secrets
        if not added:
            return
        self.secrets |= added
        self.exact = ((_literals(self.secrets, ignore_case=True), "secret"), self.exact[1])
        self.folded = ((_literals({value.casefold() for value in self.secrets}, ignore_case=False), "secret"),
                       self.folded[1])

    def _key(self, kind: str, folded: str) -> str:
        """The configured group that a group match names, found from the folded text it matched."""
        return self.group_keys.get(folded, folded) if kind == "group" else ""

    def _placeholder(self, value: str, start: int, end: int, spans: list) -> str:
        # An overlap that includes a credential takes the placeholder of the credential that starts first.
        credentials = [span for span in spans if span[2].startswith("<")]
        if credentials:
            return min(credentials, key=lambda span: (span[0], -span[1]))[2]
        if self.rewrite and all(span[2] in ("guid", "rule") for span in spans):
            return self.rewrite(value)
        # A GUID or group that covers the whole overlap keeps its numbered placeholder.
        whole = [span for span in spans if span[:2] == (start, end)]
        if any(span[2] == "guid" for span in whole) and not self.rewrite:
            # One GUID keeps one placeholder in either case.
            return self.guids.setdefault(value.casefold(), f"<guid-{len(self.guids) + 1}>")
        # An exact match names the group first, then a folded match of the whole fold of its characters, and
        # a match of part of a character's fold only when nothing else matched.
        groups = [span[3:] for span in whole if span[2] == "group"]
        if groups and not self.rewrite:
            return self.groups.setdefault(min(groups)[1], f"<resource-group-{len(self.groups) + 1}>")
        return "<secret>"

    def __call__(self, text: str) -> str:
        # Every match is found in the same text, so a credential and a configured value cannot split each other.
        text = ANSI.sub("", text)
        # Configured values match in the text and in its folded copy, where each match maps back to the
        # original characters it came from. Credentials and GUIDs match in the text.
        folded, offsets, starts = _folded(text)

        def original(start: int, end: int) -> tuple[int, int, int]:
            """The original span of a folded span, ranked 1 when it covers whole folds and 2 when it covers part."""
            if offsets is None:
                return start, end, 1
            first, last = offsets[start], offsets[end - 1] + 1
            return first, last, 1 if (starts[first], starts[last]) == (start, end) else 2

        spans = sorted([
            *_credentials(text),
            *((match.start(), match.end(), "guid", 0, "") for match in GUID.finditer(text)),
            *((match.start(), match.end(), "rule", 0, "") for rule in self.rules for match in rule.finditer(text)),
            *((match.start(), match.start() + len(match[1]), kind, 0, self._key(kind, match[1].casefold()))
              for pattern, kind in self.exact if pattern for match in pattern.finditer(text)),
            *((first, last, kind, rank, self._key(kind, match[1]))
              for pattern, kind in self.folded if pattern for match in pattern.finditer(folded)
              for first, last, rank in (original(match.start(), match.start() + len(match[1])),)),
        ])
        # Overlapping matches are hidden together, so no part of either stays visible.
        pieces, position, index = [], 0, 0
        while index < len(spans):
            start, end = spans[index][:2]
            overlap = [spans[index]]
            index += 1
            while index < len(spans) and spans[index][0] < end:
                end = max(end, spans[index][1])
                overlap.append(spans[index])
                index += 1
            pieces += [text[position:start], self._placeholder(text[start:end], start, end, overlap)]
            position = end
        text = GUID_PART.sub("<guid-part>", "".join(pieces) + text[position:])
        return WORKFLOW_COMMANDS.sub(r"\1 ", AGENT_COMMANDS.sub(r"\1 [", text))


def mask_stream(source, target, mask: Masker, values: Path | None = None) -> None:
    """Mask each line, first adding the values that the values file gained since the last line.

    A value is written to the file before any output that can hold it, so the
    line that holds it is masked. A partial last line waits for its newline.
    """
    read, pending = 0, b""
    for line in iter(source.readline, ""):
        if values is not None:
            try:
                size = values.stat().st_size
            except FileNotFoundError:
                size = read
            if size > read:
                with values.open("rb") as handle:
                    handle.seek(read)
                    pending += handle.read(size - read)
                read = size
                *complete, pending = pending.split(b"\n")
                mask.add(item.decode("utf-8", errors="replace").strip() for item in complete)
        target.write(mask(line))
        target.flush()


def mask_junit(source: Path, target: Path, mask: Masker) -> None:
    """Mask every text and attribute value into the target, which appears only once it is complete."""
    tree = ElementTree.parse(source)
    for element in tree.iter():
        element.text = element.text and mask(element.text)
        element.tail = element.tail and mask(element.tail)
        for key, value in list(element.attrib.items()):
            if not (key in SCHEMA_ATTRIBUTES and SCHEMA_VALUE.fullmatch(value)):
                element.attrib[key] = mask(value)
    partial = target.with_name(target.name + ".partial")
    tree.write(partial, encoding="utf-8", xml_declaration=True)
    os.replace(partial, target)


def _remove(*paths: Path) -> bool:
    """Remove each path, and return whether every one is gone."""
    removed = True
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            removed = False
    return removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mask identifiers and secrets in live test output.")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("stream", help="Mask standard input to standard output.")
    junit = modes.add_parser("junit", help="Write a masked copy of a JUnit XML report. A missing report is skipped.")
    junit.add_argument("source", type=Path, help="The raw report, which is never published.")
    junit.add_argument("target", type=Path, help="The published report.")
    arguments = parser.parse_args(argv)
    if arguments.mode == "junit":
        source, target = arguments.source, arguments.target
        if source.resolve() == target.resolve():
            print("The published report must be a separate path from the raw report.", file=sys.stderr)
            return 1
        # An earlier report at the published path is removed before anything can fail. A report that cannot
        # be removed fails the step, so its upload does not run.
        if not _remove(target, target.with_name(target.name + ".partial")):
            print("An earlier report could not be removed, so nothing was published.", file=sys.stderr)
            return 1
    try:
        mask = Masker(*configured())
    except Exception:  # Without the configured values, nothing is masked or published.
        print("The configured values to mask could not be read, so nothing was published.", file=sys.stderr)
        return 1
    if arguments.mode == "stream":
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
        mask_stream(sys.stdin, sys.stdout, mask, _values_file())
        return 0
    if not source.exists():
        print(f"The JUnit report {source.name} does not exist, so nothing was published.")
        return 0
    try:
        mask_junit(source, target, mask)
    except Exception:  # Any failure publishes nothing, whatever its cause, and a failed removal keeps this message.
        _remove(target, target.with_name(target.name + ".partial"))
        print(f"The JUnit report {source.name} could not be masked, so nothing was published.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
