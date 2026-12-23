# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read the content interface: the features content provides and the Site settings it renamed.

The document is `contracts/content-interface.yaml` in the workspace. Absent
means the content provides no features. A malformed document refuses the
content rather than reading as absent, so an older engine's view and this
engine's view of a Site cannot silently differ.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

import yaml

from siteops import yamlio
from siteops.artifacts import ArtifactError, is_link, open_regular_file
from siteops.diagnostics import ContentError
from siteops.workspace_compatibility import (
    CONTENT_FEATURE_PATTERN,
    CONTENT_INTERFACE_PATH,
    MAX_FEATURE_LENGTH,
)

MAX_INTERFACE_BYTES = 256 * 1024
MAX_FEATURES = 64
MAX_FEATURE_PATHS = 64
MAX_LISTED_PATHS = 256
MAX_RENAMED_PATHS = 64
_API_VERSION = "siteops/v1"
_KIND = "ContentInterface"
_TOP_KEYS = frozenset({"apiVersion", "kind", "features", "deprecatedSitePaths"})
_SEGMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z", re.ASCII)
_PATH_BYTES = 256
_PATH_SEGMENTS = 8
_SEGMENT_LENGTH = 64
# A neutral value is what a listed setting means when a Site leaves it out.
# The type is exact, so `true` is never read as the number 1.
NEUTRAL_TYPES = (bool, str, int)


@dataclass(frozen=True)
class InterfaceFeature:
    """A content feature and the Site settings that need it, each with its neutral value."""

    name: str
    site_paths: tuple[tuple[str, bool | str | int], ...]


@dataclass(frozen=True)
class RenamedSitePath:
    """A Site setting that the content renamed. The old name keeps its released meaning."""

    path: str
    replacement: str


@dataclass(frozen=True)
class ContentInterface:
    """What the selected content declares about the Sites it reads."""

    features: tuple[InterfaceFeature, ...] = ()
    renamed: tuple[RenamedSitePath, ...] = ()

    @property
    def feature_names(self) -> frozenset[str]:
        return frozenset(feature.name for feature in self.features)

    @property
    def listed_paths(self) -> Mapping[str, tuple[str, bool | str | int]]:
        """Map each listed Site path to its feature and neutral value."""
        return MappingProxyType({
            path: (feature.name, neutral)
            for feature in self.features
            for path, neutral in feature.site_paths
        })


EMPTY_INTERFACE = ContentInterface()


class ContentInterfaceError(ContentError):
    """The content interface could not be read or does not match its schema."""

    diagnostic_code = "content.invalid-type"
    diagnostic_subject = "workspace"


def _invalid(reason: str, source: Path | None = None) -> ContentInterfaceError:
    return ContentInterfaceError(
        f"The content interface {CONTENT_INTERFACE_PATH} is invalid: {reason}. Correct it. Content with an "
        "invalid interface is refused, never read as having none.",
        source=source,
    )


def site_path_segments(value: Any) -> tuple[str, ...] | None:
    """Return a Site path's segments, or None when it is not a supported path.

    A path names a key under `parameters` or `properties`, with at most 8
    segments, or one label under `labels`. Each segment is an identifier of
    at most 64 ASCII characters, without indexes or wildcards.
    """
    if not isinstance(value, str) or not value.isascii() or len(value) > _PATH_BYTES:
        return None
    segments = tuple(value.split("."))
    if not (
        segments[0] in {"parameters", "properties"} and 2 <= len(segments) <= _PATH_SEGMENTS
        or segments[0] == "labels" and len(segments) == 2
    ):
        return None
    if not all(len(part) <= _SEGMENT_LENGTH and _SEGMENT.fullmatch(part) for part in segments):
        return None
    return segments


def _shown_fields(fields: list[str]) -> str:
    """Name at most five unknown fields, each quoted and shortened, since the document chooses them."""
    shown = [repr(field if len(field) <= 64 else field[:64] + "...") for field in fields[:5]]
    if len(fields) > 5:
        shown.append(f"{len(fields) - 5} more")
    return ", ".join(shown)


def parse_content_interface(document: Any, source: Path | None = None) -> ContentInterface:
    """Check a parsed interface document against its closed schema.

    Raises:
        ContentInterfaceError: The document does not match the schema.
    """
    if not isinstance(document, dict) or any(not isinstance(key, str) for key in document):
        raise _invalid("it must be a mapping with text keys", source)
    unknown = sorted(set(document) - _TOP_KEYS)
    if unknown:
        raise _invalid(f"it has unknown fields {_shown_fields(unknown)}", source)
    if document.get("apiVersion") != _API_VERSION or document.get("kind") != _KIND:
        raise _invalid(f"it must declare apiVersion {_API_VERSION} and kind {_KIND}", source)
    entries = _bounded_list(document, "features", MAX_FEATURES, source)
    renames = _bounded_list(document, "deprecatedSitePaths", MAX_RENAMED_PATHS, source)
    features, listed = _parse_features(entries, source)
    renamed, old_paths = _parse_renamed(renames, listed, source)
    _refuse_nested_paths({**listed, **old_paths}, source)
    return ContentInterface(features, renamed)


def _parse_features(
    entries: list[Any], source: Path | None,
) -> tuple[tuple[InterfaceFeature, ...], dict[str, tuple[str, ...]]]:
    """Return the features, and the segments of each Site path they list."""
    parsed: list[InterfaceFeature] = []
    listed: dict[str, tuple[str, ...]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"name", "sitePaths"}:
            raise _invalid("each feature must have exactly the fields name and sitePaths", source)
        name = entry["name"]
        if (
            not isinstance(name, str) or len(name) > MAX_FEATURE_LENGTH
            or not CONTENT_FEATURE_PATTERN.fullmatch(name)
        ):
            raise _invalid(
                "a feature name must be a content feature name with a dotted namespace, such as "
                "example.widget-control/v1", source,
            )
        if any(feature.name == name for feature in parsed):
            raise _invalid(f"feature {name} is declared more than once", source)
        paths = entry["sitePaths"]
        if not isinstance(paths, dict) or len(paths) > MAX_FEATURE_PATHS:
            raise _invalid(f"sitePaths of {name} must be a mapping of at most 64 Site paths", source)
        site_paths = []
        for path, neutral in paths.items():
            segments = _site_path(path, source)
            if path in listed:
                raise _invalid(f"{path} is listed by more than one feature", source)
            if type(neutral) not in NEUTRAL_TYPES:
                raise _invalid(f"the neutral value of {path} must be a boolean, a string or an integer", source)
            if segments[0] == "labels" and type(neutral) is not str:
                raise _invalid(f"the neutral value of {path} must be a string, since labels are text", source)
            listed[path] = segments
            site_paths.append((path, neutral))
        parsed.append(InterfaceFeature(name, tuple(site_paths)))
    if len(listed) > MAX_LISTED_PATHS:
        raise _invalid("it lists more than 256 Site paths", source)
    return tuple(parsed), listed


def _parse_renamed(
    entries: list[Any], listed: dict[str, tuple[str, ...]], source: Path | None,
) -> tuple[tuple[RenamedSitePath, ...], dict[str, tuple[str, ...]]]:
    """Return the renames, and the segments of each old path. Each replacement is a path that `listed` holds."""
    parsed: list[RenamedSitePath] = []
    old_paths: dict[str, tuple[str, ...]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"path", "replacement"}:
            raise _invalid("each deprecated Site path must have exactly the fields path and replacement", source)
        path, replacement = entry["path"], entry["replacement"]
        segments = _site_path(path, source)
        _site_path(replacement, source)
        if path in listed:
            raise _invalid(f"{path} is both listed and deprecated", source)
        if replacement not in listed:
            raise _invalid(f"the replacement of {path} must be a Site path that a feature lists", source)
        if path in old_paths:
            raise _invalid(f"{path} is deprecated more than once", source)
        if any(item.replacement == replacement for item in parsed):
            raise _invalid(f"{replacement} replaces more than one deprecated Site path", source)
        if segments[0] != listed[replacement][0]:
            raise _invalid(f"{path} and its replacement must be in the same Site container", source)
        if segments[0] != "parameters" or len(segments) != 2 or len(listed[replacement]) != 2:
            # Only top-level parameters have an unobserved key order and map one-to-one across parameter tiers.
            raise ContentInterfaceError(
                f"The content interface {CONTENT_INTERFACE_PATH} is invalid: deprecatedSitePaths supports only "
                f"top-level parameters, such as parameters.oldName to parameters.newName, not {path} to "
                f"{replacement}. Use top-level parameters, or install a newer Site Ops engine if this content "
                "needs one.",
                source=source,
            )
        old_paths[path] = segments
        parsed.append(RenamedSitePath(path, replacement))
    return tuple(parsed), old_paths


def _refuse_nested_paths(paths: dict[str, tuple[str, ...]], source: Path | None) -> None:
    """Refuse a path that contains another. Sorted by segments, a path comes right before the ones it contains."""
    every_path = sorted(paths.values())
    for first, second in zip(every_path, every_path[1:]):
        if second[:len(first)] == first:
            raise _invalid(f"{'.'.join(first)} contains {'.'.join(second)}. Site paths must not nest", source)


def _bounded_list(document: dict[str, Any], key: str, limit: int, source: Path | None) -> list[Any]:
    if key not in document:
        return []
    value = document[key]
    if not isinstance(value, list) or len(value) > limit:
        raise _invalid(f"{key} must be a list of at most {limit} entries", source)
    return value


def _site_path(value: Any, source: Path | None) -> tuple[str, ...]:
    segments = site_path_segments(value)
    if segments is None:
        raise _invalid(
            "a Site path must name a key under parameters or properties, with at most 8 segments, or one "
            "label under labels, each segment an identifier of at most 64 ASCII characters",
            source,
        )
    return segments


def read_content_interface(path: Path | None) -> ContentInterface:
    """Read and check the interface document at `path`, or none when `path` is None.

    Raises:
        ContentInterfaceError: The document is unreadable, too large, not
            YAML or does not match its schema.
    """
    if path is None:
        return EMPTY_INTERFACE
    try:
        with open_regular_file(path) as stream:
            raw = stream.read(MAX_INTERFACE_BYTES + 1)
    except (ArtifactError, OSError):
        raise _invalid("it must be a regular file that can be read, not a link or a directory", path) from None
    if len(raw) > MAX_INTERFACE_BYTES:
        raise _invalid("it exceeds 256 KiB", path)
    try:
        document = yamlio.load_bounded(raw.decode("utf-8"), max_nodes=20000, max_depth=8)
    except UnicodeDecodeError:
        raise _invalid("it is not UTF-8 text", path) from None
    except yaml.YAMLError:
        raise _invalid("it is not a single valid YAML document within the size limits", path) from None
    return parse_content_interface(document, path)


def local_interface_path(workspace: Path) -> Path | None:
    """Return a local workspace's interface document, or None when it has none.

    A file or directory whose name differs from the canonical one only in
    case is refused, since a file system that ignores case would read it
    while a package build on another platform would leave it out. A link in
    place of the directory is refused too, even a broken one, so the document
    is always read from inside the workspace.
    """
    directory_name, file_name = CONTENT_INTERFACE_PATH.split("/")
    found: Path | None = None
    try:
        directories = [entry for entry in os.listdir(workspace) if entry.casefold() == directory_name]
        for directory in directories:
            info = (workspace / directory).lstat()
            if is_link(info):
                raise _invalid(
                    f"{directory} is a link. Use a directory inside the workspace", workspace / directory,
                )
            if not stat.S_ISDIR(info.st_mode):
                continue
            for entry in os.listdir(workspace / directory):
                if entry.casefold() != file_name:
                    continue
                if (directory, entry) != (directory_name, file_name):
                    raise _invalid(
                        f"its file is named {directory}/{entry}. Use the canonical name {CONTENT_INTERFACE_PATH}",
                        workspace / directory / entry,
                    )
                found = workspace / directory / entry
    except OSError:
        raise _invalid("its directory could not be read", workspace / directory_name) from None
    return found
