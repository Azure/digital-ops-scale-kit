# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read the record of files copied from other repositories and render each copy.

`upstream-files.yaml` at the repository root lists every copied file. This
module parses and writes that record and renders a copy from upstream bytes
without network access, so `refresh-upstream-file.py` and the offline tests
share one definition of the convention.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

import yaml

RECORD_NAME = "upstream-files.yaml"
REFRESH_COMMAND = "scripts/refresh-upstream-file.py"
# Comment syntax for each supported file type. The header must stay a comment.
COMMENT_PREFIXES = {".k8s": "#", ".yaml": "#", ".yml": "#"}

RECORD_COMMENT = """\
# Files copied into this repository from other repositories.
#
# Each entry pins the upstream commit and SHA-256 of one file, its license and
# the local changes applied to it. scripts/refresh-upstream-file.py writes the
# copy and its entry, and tests/test_upstream_files.py checks both offline.
# upstream.sha256 hashes the upstream bytes. sha256 hashes the copy with LF
# line endings, so it also holds in a checkout that converts them.
"""

_ENTRY_KEYS = {"path", "sha256", "upstream", "license", "copyright", "modifications"}
_UPSTREAM_KEYS = {"repository", "commit", "path", "sha256"}
_IMAGE_KEYS = {"from", "to", "reason"}
_MODIFICATION_KEYS = {"images", "edits"}
_COMMIT = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GITHUB_REPOSITORY = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})"
)
_SPDX = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]*")
_IMAGE_LINE = re.compile(
    r"(?P<lead>[ \t]*(?:-[ \t]+)?image:[ \t]+)(?P<quote>[\"']?)(?P<image>[^\s\"'#]+)(?P=quote)"
    r"(?P<tail>(?:[ \t]+#.*)?[ \t]*)"
)
_IMAGE_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_IMAGE_NAME = re.compile(rf"{_IMAGE_COMPONENT}(?:/{_IMAGE_COMPONENT})*")
_REGISTRY = re.compile(r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_RELATIVE_PATH = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")


class UpstreamFileError(Exception):
    """The record or a copy does not follow the upstream file convention."""


@dataclass(frozen=True)
class ImageReference:
    """A parsed container image reference."""

    registry: str | None
    repository: str
    tag: str | None
    digest: str | None

    @property
    def name(self) -> str:
        return self.repository if self.registry is None else f"{self.registry}/{self.repository}"


@dataclass(frozen=True)
class ImageChange:
    """One recorded replacement of an upstream image reference."""

    source: str
    target: str
    reason: str


@dataclass(frozen=True)
class Upstream:
    """The exact upstream file a copy comes from."""

    repository: str
    commit: str
    path: str
    sha256: str | None

    @property
    def download_url(self) -> str:
        owner, name = _GITHUB_REPOSITORY.fullmatch(self.repository).groups()
        return f"https://raw.githubusercontent.com/{owner}/{name}/{self.commit}/{self.path}"

    @property
    def permalink(self) -> str:
        return f"{self.repository}/blob/{self.commit}/{self.path}"


@dataclass(frozen=True)
class UpstreamFile:
    """One record entry: a local copy and where it comes from.

    `edits` describes changes beyond the image changes. A copy with edits is
    kept as it is on disk rather than rendered from the upstream file.
    """

    path: str
    sha256: str | None
    upstream: Upstream
    license: str
    copyright: str
    images: tuple[ImageChange, ...] = ()
    edits: str | None = None


def parse_image(reference: str) -> ImageReference:
    """Parse `[registry/]repository[:tag][@sha256:digest]`.

    Raises:
        UpstreamFileError: the reference is not a well formed image reference.
    """
    name, separator, digest = reference.partition("@")
    if separator and not _DIGEST.fullmatch(digest):
        raise UpstreamFileError(
            f"Image '{reference}' has an invalid digest. Use sha256:<64 hex digits>."
        )
    tag = None
    slash = name.rfind("/")
    colon = name.rfind(":")
    if colon > slash:
        name, tag = name[:colon], name[colon + 1:]
        if not _TAG.fullmatch(tag):
            raise UpstreamFileError(f"Image '{reference}' has an invalid tag.")
    registry, _, repository = name.partition("/")
    if not repository or not ("." in registry or ":" in registry or registry == "localhost"):
        registry, repository = None, name
    if registry is not None and not _REGISTRY.fullmatch(registry):
        raise UpstreamFileError(f"Image '{reference}' has an invalid registry.")
    if not _IMAGE_NAME.fullmatch(repository):
        raise UpstreamFileError(f"Image '{reference}' has an invalid name.")
    return ImageReference(registry, repository, tag, digest or None)


def lf_text(data: bytes, label: str) -> str:
    """Decode UTF-8 text with uniform LF or CRLF line endings and return it with LF endings.

    Raises:
        UpstreamFileError: the bytes are not UTF-8 or mix line ending styles.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise UpstreamFileError(f"{label} is not UTF-8 text.") from None
    normalized = text.replace("\r\n", "\n")
    if "\r" in normalized or (normalized != text and text.count("\r\n") != text.count("\n")):
        raise UpstreamFileError(f"{label} mixes line ending styles.")
    return normalized


def text_sha256(data: bytes, label: str) -> str:
    """SHA-256 of the text with LF line endings, as the record stores it for a copy."""
    return hashlib.sha256(lf_text(data, label).encode("utf-8")).hexdigest()


def image_references(text: str) -> list[str]:
    """Every value of an `image:` key in YAML text, in order."""
    return [
        match["image"]
        for line in text.split("\n")
        if (match := _IMAGE_LINE.fullmatch(line)) is not None
    ]


def is_floating(reference: str) -> bool:
    """Whether an image reference can point to other content without a change to the copy.

    A reference is fixed when it has a digest or a version tag. A version tag
    contains a digit and does not start with `latest`.
    """
    image = parse_image(reference)
    if image.digest is not None:
        return False
    tag = image.tag or ""
    return not re.search(r"[0-9]", tag) or tag == "latest" or tag.startswith("latest-")


def comment_prefix(path: str) -> str:
    """The comment marker for a copy's header, chosen by its file suffix."""
    suffix = PurePosixPath(path).suffix.casefold()
    try:
        return COMMENT_PREFIXES[suffix]
    except KeyError:
        raise UpstreamFileError(
            f"'{path}' has no known comment syntax for its header. "
            f"Add its suffix to COMMENT_PREFIXES in scripts/upstream_files.py."
        ) from None


def render_header(entry: UpstreamFile) -> str:
    """The comment block that opens a copy and names its source, commit and license."""
    prefix = comment_prefix(entry.path)
    edited = entry.edits is not None
    lines = (
        f"{'Adapted' if edited else 'Copied'} from {entry.upstream.permalink}",
        entry.copyright,
        f"SPDX-License-Identifier: {entry.license}",
        f"Source, license and local changes are recorded in {RECORD_NAME}.",
        f"To change this file, edit it and run {REFRESH_COMMAND} to record it."
        if edited
        else f"To change this file, edit that record and run {REFRESH_COMMAND}.",
    )
    return "".join(f"{prefix} {line}\n" for line in lines) + "\n"


def apply_image_changes(text: str, changes: tuple[ImageChange, ...]) -> str:
    """Replace each recorded upstream image with its target.

    Raises:
        UpstreamFileError: an upstream image named by the record is absent.
    """
    targets = {change.source: change.target for change in changes}
    applied = dict.fromkeys(targets, 0)
    lines = text.split("\n")
    for index, line in enumerate(lines):
        match = _IMAGE_LINE.fullmatch(line)
        if match is None or match["image"] not in targets:
            continue
        applied[match["image"]] += 1
        quote = match["quote"]
        lines[index] = f"{match['lead']}{quote}{targets[match['image']]}{quote}{match['tail']}"
    missing = [image for image, count in applied.items() if count == 0]
    if missing:
        raise UpstreamFileError(
            f"The upstream file no longer references {', '.join(missing)}. "
            f"Update the image changes in {RECORD_NAME}."
        )
    return "\n".join(lines)


def render_copy(entry: UpstreamFile, upstream: bytes) -> bytes:
    """Render a copy from upstream bytes, checking them against the recorded SHA-256.

    Raises:
        UpstreamFileError: the upstream bytes, or the changes the record applies, do not match.
    """
    digest = hashlib.sha256(upstream).hexdigest()
    if entry.upstream.sha256 is not None and digest != entry.upstream.sha256:
        raise UpstreamFileError(
            f"{entry.upstream.download_url} has SHA-256 {digest}, "
            f"but {RECORD_NAME} records {entry.upstream.sha256}."
        )
    text = apply_image_changes(lf_text(upstream, "The upstream file"), entry.images)
    return (render_header(entry) + text).encode("utf-8")


def _mapping(value: object, label: str, required: set[str], allowed: set[str]) -> dict:
    if not isinstance(value, dict):
        raise UpstreamFileError(f"{label} must be a mapping.")
    unknown = sorted(set(value) - allowed)
    missing = sorted(required - set(value))
    if unknown or missing:
        detail = ", ".join(
            [f"unknown key '{key}'" for key in unknown] + [f"missing key '{key}'" for key in missing]
        )
        raise UpstreamFileError(f"{label} has {detail}.")
    return value


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise UpstreamFileError(f"{label} must be text on one line.")
    return value


def _relative_path(value: object, label: str) -> str:
    path = _text(value, label)
    if not _RELATIVE_PATH.fullmatch(path) or any(part in {".", ".."} for part in path.split("/")):
        raise UpstreamFileError(
            f"{label} '{path}' must be a relative path of letters, digits, '.', '_', '-' and "
            f"forward slashes."
        )
    return path


def _digest(value: object, label: str, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise UpstreamFileError(f"{label} must be a SHA-256 of 64 lowercase hex digits.")
    return value


def _image_change(value: object, label: str, *, complete: bool) -> ImageChange:
    row = _mapping(value, label, _IMAGE_KEYS, _IMAGE_KEYS)
    source = _text(row["from"], f"{label} from")
    target = _text(row["to"], f"{label} to")
    parse_image(source)
    image = parse_image(target)
    if image.tag is None:
        raise UpstreamFileError(f"{label} to '{target}' must name a tag, so the pin stays readable.")
    if complete and image.digest is None:
        raise UpstreamFileError(
            f"{label} to '{target}' must be pinned by digest. Run {REFRESH_COMMAND} to resolve it."
        )
    if source == target and image.digest is not None:
        raise UpstreamFileError(f"{label} replaces '{source}' with itself.")
    return ImageChange(source, target, _text(row["reason"], f"{label} reason"))


def _entry(value: object, label: str, *, complete: bool) -> UpstreamFile:
    required = {"path", "upstream", "license", "copyright"} | ({"sha256"} if complete else set())
    row = _mapping(value, label, required, _ENTRY_KEYS)
    path = _relative_path(row["path"], f"{label} path")
    comment_prefix(path)
    upstream_row = _mapping(
        row["upstream"],
        f"{label} upstream",
        _UPSTREAM_KEYS if complete else _UPSTREAM_KEYS - {"sha256"},
        _UPSTREAM_KEYS,
    )
    repository = _text(upstream_row["repository"], f"{label} upstream repository")
    if not _GITHUB_REPOSITORY.fullmatch(repository):
        raise UpstreamFileError(
            f"{label} upstream repository must be https://github.com/<owner>/<name>."
        )
    commit = upstream_row["commit"]
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise UpstreamFileError(
            f"{label} upstream commit must be a full 40 character lowercase commit SHA."
        )
    upstream = Upstream(
        repository,
        commit,
        _relative_path(upstream_row["path"], f"{label} upstream path"),
        _digest(upstream_row.get("sha256"), f"{label} upstream sha256", required=complete),
    )
    license_id = _text(row["license"], f"{label} license")
    if not _SPDX.fullmatch(license_id):
        raise UpstreamFileError(f"{label} license must be an SPDX license identifier, such as MIT.")
    copyright_line = _text(row["copyright"], f"{label} copyright")
    if not copyright_line.startswith("Copyright"):
        raise UpstreamFileError(f"{label} copyright must be the upstream copyright line.")
    images: tuple[ImageChange, ...] = ()
    edits = None
    if "modifications" in row:
        modifications = _mapping(
            row["modifications"], f"{label} modifications", set(), _MODIFICATION_KEYS
        )
        if not modifications:
            raise UpstreamFileError(f"{label} modifications must list images, edits or both.")
        if "images" in modifications:
            rows = modifications["images"]
            if not isinstance(rows, list) or not rows:
                raise UpstreamFileError(f"{label} modifications images must be a list of changes.")
            images = tuple(
                _image_change(item, f"{label} image change {index + 1}", complete=complete)
                for index, item in enumerate(rows)
            )
            sources = [change.source for change in images]
            if len(sources) != len(set(sources)):
                raise UpstreamFileError(f"{label} changes one upstream image more than once.")
        if "edits" in modifications:
            edits = _text(modifications["edits"], f"{label} modifications edits")
    return UpstreamFile(
        path,
        _digest(row.get("sha256"), f"{label} sha256", required=complete),
        upstream,
        license_id,
        copyright_line,
        images,
        edits,
    )


def parse_record(text: str, *, complete: bool = True) -> tuple[UpstreamFile, ...]:
    """Parse the record.

    `complete=False` accepts entries that still need the refresh script, which
    fills missing SHA-256 values and resolves image tags to digests.

    Raises:
        UpstreamFileError: the record does not follow the convention.
    """
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise UpstreamFileError(f"{RECORD_NAME} is not valid YAML: {error}") from None
    row = _mapping(document, RECORD_NAME, {"files"}, {"files"})
    if not isinstance(row["files"], list):
        raise UpstreamFileError(f"{RECORD_NAME} files must be a list.")
    entries = tuple(
        _entry(item, f"{RECORD_NAME} entry {index + 1}", complete=complete)
        for index, item in enumerate(row["files"])
    )
    paths = [entry.path.casefold() for entry in entries]
    if len(paths) != len(set(paths)):
        raise UpstreamFileError(f"{RECORD_NAME} lists one path more than once.")
    return entries


class _IndentedDumper(yaml.SafeDumper):
    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)


def render_record(entries: tuple[UpstreamFile, ...]) -> str:
    """The canonical record text for these entries."""
    rows = []
    for entry in entries:
        upstream = {
            "repository": entry.upstream.repository,
            "commit": entry.upstream.commit,
            "path": entry.upstream.path,
        }
        if entry.upstream.sha256 is not None:
            upstream["sha256"] = entry.upstream.sha256
        row: dict = {"path": entry.path}
        if entry.sha256 is not None:
            row["sha256"] = entry.sha256
        row.update(upstream=upstream, license=entry.license, copyright=entry.copyright)
        modifications: dict = {}
        if entry.images:
            modifications["images"] = [
                {"from": change.source, "to": change.target, "reason": change.reason}
                for change in entry.images
            ]
        if entry.edits is not None:
            modifications["edits"] = entry.edits
        if modifications:
            row["modifications"] = modifications
        rows.append(row)
    body = yaml.dump(
        {"files": rows},
        Dumper=_IndentedDumper,
        sort_keys=False,
        default_flow_style=False,
        width=4096,
    )
    return RECORD_COMMENT + "\n" + body
