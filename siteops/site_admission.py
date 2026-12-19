# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Admit a Site against the selected content's interface before any operation.

Admission checks the settings that the content lists or renamed, in each file
of the Site, carries a renamed setting under its new name only, and requires
the Site to list the feature of every listed setting that content without the
feature would treat differently. Once templates compile, a Site key close to a
declared setting warns as a likely misspelling. The rules name no content.
Their examples come from the interface document.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from siteops import name_matching
from siteops.content_interface import ContentInterface, RenamedSitePath, site_path_segments
from siteops.diagnostics import ContentDiagnostic, ContentError
from siteops.models import (
    SITE_VALUE_ABSENT,
    Site,
    SiteLayer,
    read_site_value,
    remove_site_value,
    site_containers,
    write_site_value,
)
from siteops.workspace_compatibility import (
    FEATURE_NAME_GUIDANCE,
    MAX_REQUIRED_FEATURES,
    SUPPORTED_FEATURES,
    engine_feature_advice,
    feature_suggestion,
    is_content_feature,
    is_feature_name,
)

_KINDS = {bool: ("a boolean", "true or false", "Write true or false without quotes."),
          str: ("a string", "a string", "Quote the value."),
          int: ("a whole number", "a whole number", "Write a whole number without quotes.")}


@dataclass(frozen=True)
class Admission:
    """The outcome of admitting one Site.

    `site` is the admitted Site, or None when a diagnostic refuses it.
    `renamed` holds one local warning for each renamed setting the Site uses.
    `needed` lists the features the Site must add for the settings it uses.
    """

    site: Site | None
    diagnostics: tuple[ContentDiagnostic, ...] = ()
    renamed: tuple[str, ...] = ()
    needed: tuple[str, ...] = ()


def feature_diagnostics(site: Site, provided: frozenset[str]) -> tuple[ContentDiagnostic, ...]:
    """Refuse each feature a Site needs that neither this engine nor the selected content provides.

    Loading already refuses a malformed list and an engine feature this
    engine lacks, naming the file. A Site built in Python reaches this check
    without loading, so it repeats both.
    """
    diagnostics = []
    # A list rather than a set, since a Site built in Python can hold a value that is not hashable.
    features: list[Any] = []
    for feature in site.required_features:
        if feature not in features:
            features.append(feature)
    if len(features) > MAX_REQUIRED_FEATURES:
        diagnostics.append(ContentDiagnostic(
            "content.invalid-type", f"Site '{site.name}' lists more than 64 features. List at most 64.",
            "site", "requiredFeatures",
        ))
    for feature in features:
        if not is_feature_name(feature):
            shown = repr(feature) if isinstance(feature, str) and len(feature) <= 160 else "of another type"
            diagnostics.append(ContentDiagnostic(
                "content.invalid-type",
                f"Site '{site.name}' lists an invalid feature name, {shown}. {FEATURE_NAME_GUIDANCE}",
                "site", "requiredFeatures",
            ))
        elif is_content_feature(feature):
            if feature not in provided:
                diagnostics.append(ContentDiagnostic(
                    "content.site-feature-unsupported",
                    f"Site '{site.name}' needs {feature}, which the selected content does not provide."
                    f"{feature_suggestion(feature, provided)} The refusal keeps content that cannot honor the "
                    "Site's settings from ignoring them. Select a content release that provides it with "
                    "`siteops project pin` or `--source`, or update the local workspace. Remove a feature only "
                    "together with the settings that need it.",
                    "site",
                ))
        elif feature not in SUPPORTED_FEATURES:
            diagnostics.append(ContentDiagnostic(
                "content.site-feature-unsupported",
                f"Site '{site.name}' needs {feature}, which this Site Ops engine does not provide."
                f"{engine_feature_advice([feature])}",
                "site",
            ))
    return tuple(diagnostics)


def _containers(data: Any) -> dict[str, Any]:
    """Return the labels, parameters and properties that one file sets, read in that file's shape.

    A container the file leaves out is missing, so it neither sets nor clears anything. The merge
    replaces a mapping that a later file sets to anything else, `null` included, so a nested file
    whose `spec` or `metadata` is not a mapping clears the containers under it.
    """
    if not isinstance(data, dict):
        return {}
    # A file carries `spec` or `metadata` only in the nested shape, since loading refuses a Site that
    # mixes the shapes, so an overlay that sets only one of them is still read in the nested shape.
    if "spec" in data or "metadata" in data:
        found: dict[str, Any] = {}
        if "spec" in data:
            for key in ("parameters", "properties"):
                if not isinstance(data["spec"], dict):
                    found[key] = None
                elif key in data["spec"]:
                    found[key] = data["spec"][key]
        if "metadata" in data:
            if not isinstance(data["metadata"], dict):
                found["labels"] = None
            elif "labels" in data["metadata"]:
                found["labels"] = data["metadata"]["labels"]
        return found
    return {key: data[key] for key in ("labels", "parameters", "properties") if key in data}


def _same(first: Any, second: Any) -> bool:
    """Compare two values by type as well as value, so `true` never equals 1."""
    return first is second or (type(first) is type(second) and first == second)


def _merged(files: list[dict[str, Any]], segments: tuple[str, ...]) -> tuple[Any, int | None]:
    """Return the value that merging the files in order leaves at a Site path, and the file that set it.

    As in the Site merge, a file that sets a key above the path to anything
    but a mapping, `null` included, removes what earlier files set under it.
    """
    value: Any = SITE_VALUE_ABSENT
    writer: int | None = None
    for index, containers in enumerate(files):
        node: Any = containers
        for depth, part in enumerate(segments, 1):
            if part not in node:
                break
            node = node[part]
            if depth == len(segments):
                value, writer = node, index
            elif not isinstance(node, dict):
                value, writer = SITE_VALUE_ABSENT, None
                break
    return value, writer


def _agrees(replayed: Any, actual: Any) -> bool:
    """Whether a replayed value matches the Site's. Mappings merge, so only their kind is compared."""
    if isinstance(replayed, dict) or isinstance(actual, dict):
        return isinstance(replayed, dict) and isinstance(actual, dict)
    return _same(replayed, actual)


def _templated(node: Any) -> frozenset[str]:
    """Return the names in a mapping that carry a template, which deployment resolves later."""
    if not isinstance(node, dict):
        return frozenset()
    return frozenset(key for key in node if isinstance(key, str) and "{{" in key)


def _merged_templated(files: list[dict[str, Any]], mapping: tuple[str, ...]) -> frozenset[str]:
    """Return the templated names that merging the files in order leaves in a mapping.

    As in the Site merge, a file that sets the mapping, or a key above it, to
    anything but a mapping removes what earlier files set in it.
    """
    names: frozenset[str] = frozenset()
    for containers in files:
        node: Any = containers
        for part in mapping:
            if part not in node:
                break
            node = node[part]
            if not isinstance(node, dict):
                names = frozenset()
                break
        else:
            names |= _templated(node)
    return names


def written_site(site: Site, interface: ContentInterface) -> Site:
    """Return a private copy of a Site as its files wrote it, before admission renamed its settings.

    Admission records what it changed for each setting it carries to a new
    name, and reads an admitted Site through this, so admitting it again, or
    after a change elsewhere, reads what admitting the Site it came from
    reads. A record is undone only when admission in this process wrote it,
    the content still declares the rename, the new name still holds the
    value admission gave it, and the old name can take its value back. The
    copy drops every other record, so admission reads those values as the
    Site's own, with every check.

    The copy holds each mapping and list once at each path, so a write at
    one path never reaches another path that YAML aliases or Python
    references made share it. So does its copy of each file the Site merged,
    which admission also reads.

    Raises:
        ContentError: `content.site-too-large`, when the Site, or a file it
            merged, holds more than 100,000 values, counting each use of a
            YAML alias, or a value that contains itself.
    """
    containers = bounded_site_value(site_containers(site), f"Site '{site.name}'")
    if site._renamed:
        declared = [
            (site_path_segments(item.path), site_path_segments(item.replacement)) for item in interface.renamed
        ]
        for entry in site._renamed:
            if not isinstance(entry, tuple) or len(entry) != 5:
                continue
            old, new, depth, held, seal = entry
            if not any((old, new) == pair for pair in declared):
                continue
            value = read_site_value(containers, new)
            if (
                value is not SITE_VALUE_ABSENT and isinstance(seal, str) and seal.isascii()
                and hmac.compare_digest(seal, _seal(old, new, depth, held, value))
                and read_site_value(containers, old) is SITE_VALUE_ABSENT
            ):
                _undo(containers, old, new, depth, held)
    layers = tuple(
        replace(layer, data=bounded_site_value(layer.data, layer.origin, layer.path)) for layer in site._layers
    )
    return replace(site, **containers, _layers=layers, _renamed=())


# Signs each record that admission writes, so a record that a caller wrote,
# or one whose new name a caller changed since, is never undone. It lives
# only as long as this process.
_RECORD_KEY = secrets.token_bytes(32)


def _seal(old: tuple[str, ...], new: tuple[str, ...], depth: Any, held: Any, value: Any) -> str:
    """Sign a record of one rename together with the value that admission gave the new name."""
    message = repr(_frozen((old, new, depth, held, value))).encode("utf-8")
    return hmac.new(_RECORD_KEY, message, hashlib.sha256).hexdigest()


def _frozen(value: Any) -> Any:
    """Return a value as nested tuples that tell types apart, with each mapping's keys in a fixed order.

    A set's members take a fixed order too, since a copy of a set can iterate in another order, and so print
    another repr, without changing its value.
    """
    if isinstance(value, dict):
        return ("mapping", tuple(sorted(((_frozen(key), _frozen(item)) for key, item in value.items()), key=repr)))
    if isinstance(value, (set, frozenset)):
        return (type(value).__name__, tuple(sorted((_frozen(item) for item in value), key=repr)))
    if isinstance(value, (list, tuple)):
        return (type(value).__name__, tuple(_frozen(item) for item in value))
    return (type(value).__name__, repr(value))


# Far above the values any Site holds, so a value that YAML aliases repeat
# many times over is refused rather than copied without end.
_MAX_SITE_VALUES = 100_000
SITE_TOO_LARGE = "content.site-too-large"
# Every collection the Site loader builds: a mapping, a list, the tuples that
# !!pairs and !!omap hold and the set that !!set loads, and the frozenset that a
# Site built in Python can hold. The walk reads into each, keeping its type, so
# each member counts toward the limit. A test derives the loader's types.
_SITE_COLLECTIONS = (dict, list, tuple, set, frozenset)


def bounded_site_value(value: Any, owner: str, source: Path | None = None) -> Any:
    """Copy a value so that each collection in it sits at one path.

    Loading reads each Site file through this before any merge, provenance
    walk or listing reads it, and admission reads a Site and its files
    through it again, since a Site built in Python was never loaded.

    Raises:
        ContentError: `content.site-too-large`, naming `owner`, when the value
            holds more than 100,000 values, counting each use of a YAML alias,
            or a mapping or list that contains itself.
    """
    count = 0
    # The collections on the path from the top to the node being read. A collection is on it only while the
    # walk reads inside it, so one that YAML aliases repeat elsewhere is read and counted at each use, and one
    # that holds itself is found on the path. Adding on entry and removing on exit costs the same at any depth.
    path: set[int] = set()

    def refused(detail: str) -> ContentError:
        return ContentError(f"{owner} {detail}", code=SITE_TOO_LARGE, subject="site", source=source)

    def copied(node: Any) -> Any:
        nonlocal count
        count += 1
        if count > _MAX_SITE_VALUES:
            raise refused(
                f"holds more than {_MAX_SITE_VALUES:,} values, counting each use of a YAML alias. Write "
                "repeated values with fewer aliases."
            )
        if not isinstance(node, _SITE_COLLECTIONS):
            return copy.deepcopy(node)
        if id(node) in path:
            raise refused(
                "holds a mapping or list that contains itself. Remove the YAML alias that refers back to it."
            )
        path.add(id(node))
        try:
            if isinstance(node, dict):
                return {key: copied(item) for key, item in node.items()}
            items = [copied(item) for item in node]
            if isinstance(node, list):
                return items
            if isinstance(node, tuple):
                return tuple(items)
            return frozenset(items) if isinstance(node, frozenset) else set(items)
        finally:
            path.discard(id(node))

    return copied(value)


def _undo(containers: dict[str, Any], old: tuple[str, ...], new: tuple[str, ...], depth: int, held: Any) -> bool:
    """Undo one rename that `_carry_renamed` recorded, and return False, changing nothing, when it cannot.

    What the Site held at new[:depth] goes back to its own place, so a Site
    read back from its admitted copy keeps the order its files wrote.
    """
    if not depth:
        # The new name kept the value its own file set, beside the old name's value.
        return write_site_value(containers, old, copy.deepcopy(held))
    if not write_site_value(containers, old, read_site_value(containers, new)):
        return False
    if held and depth == len(new):
        write_site_value(containers, new, copy.deepcopy(held[0]))
        return True
    remove_site_value(containers, new)
    # Carrying the value replaced what the Site held at new[:depth], with mappings down to the new name.
    for above in range(len(new) - 1, depth, -1):
        if read_site_value(containers, new[:above]) != {}:
            break
        remove_site_value(containers, new[:above])
    if read_site_value(containers, new[:depth]) == {}:
        if held:
            write_site_value(containers, new[:depth], copy.deepcopy(held[0]))
        else:
            remove_site_value(containers, new[:depth])
    return True


def _layers(
    site: Site, paths: list[tuple[str, ...]], named: list[tuple[str, ...]],
) -> tuple[tuple[SiteLayer, ...], list[dict[str, Any]]]:
    """Return the layers that describe the Site's values for every path admission reads, with their containers.

    Replaying the merge of the Site's files must give the Site's values at
    each path and at each mapping above it, and the templated names in each
    mapping of `named`. A Site built in Python, or one whose values a caller
    changed after it loaded, is read as one layer of its own values, since its
    files no longer say what it holds.
    """
    if site._layers:
        files = [_containers(layer.data) for layer in site._layers]
        merged = site_containers(site)
        if all(
            _agrees(_merged(files, segments[:depth])[0], read_site_value(merged, segments[:depth]))
            for segments in paths for depth in range(2, len(segments) + 1)
        ) and all(
            _merged_templated(files, mapping) == _templated(read_site_value(merged, mapping)) for mapping in named
        ):
            return site._layers, files
    own = SiteLayer(f"Site '{site.name}'", site_containers(site), site.required_features)
    return (own,), [_containers(own.data)]


def _put(containers: dict[str, Any], segments: tuple[str, ...], value: Any) -> None:
    """Set a Site path in admitted values, adding each missing mapping above it.

    A `null` above the path cleared only what earlier files set under it, so
    the value replaces it. Admission has refused any other value there.
    """
    node = containers
    for part in segments[:-1]:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[segments[-1]] = value


def _files(origins: list[str]) -> str:
    return origins[0] if len(origins) == 1 else ", ".join(origins[:-1]) + " and " + origins[-1]


def _renamed_warning(
    layers: list[SiteLayer], item: RenamedSitePath, value: Any, listing: tuple[str, Any] | None,
    features: tuple[str, ...],
) -> str:
    """The local warning for a renamed setting, with when to rename it and what the rename takes.

    The old name keeps its released meaning for any value, while the new name
    takes the listed type and, for a value other than its neutral one, the
    feature. Content from before the rename reads only the old name, and an
    engine from before the feature refuses a Site that lists it, so the advice
    waits for every pipeline that reads the file, or the Site when it has no
    file. Advice that renames the value as it stands would lead to a refusal.
    """
    several = len(layers) > 1
    text = (
        f"{_files([layer.origin for layer in layers])} {'set' if several else 'sets'} {item.path}, renamed "
        f"{item.replacement}. The old name still works, and content from before the rename reads only it."
    )
    where = "that Site" if any(layer.path is None for layer in layers) else "those files" if several else "that file"
    its = "their" if where == "those files" else "its"
    content = f"Once every pipeline that reads {where} uses content with the new name"
    # An engine from before Site features refuses a Site that lists one, whatever its content.
    engine = f"{content} and Site Ops v1.0.0b8 or later"
    # A selector on the new name already selects both, while one on the old name
    # stops selecting a Site once its file uses the new name.
    place = f"in selectors, then in {where}" if item.path.startswith("labels.") else f"in {where}"
    if listing is None:
        return f"{text} {content}, use the new name {place}."
    feature, neutral = listing
    adds = feature not in features
    # Labels are text, and a label's neutral value is too, so only a parameter or property can differ in type.
    if type(value) is not type(neutral):
        phrase = _KINDS[type(neutral)][1]
        needs = f", adding {feature} to {its} requiredFeatures for any value but {json.dumps(neutral)}" if adds else ""
        return (f"{text} The new name takes {phrase}. {engine if adds else content}, set {phrase} under the new "
                f"name in {where}{needs}, or remove the setting.")
    if _same(value, neutral) or not adds:
        return f"{text} {content}, use the new name {place}."
    return f"{text} {engine}, use the new name {place}, and add {feature} to {its} requiredFeatures."

def admit_site(site: Site, interface: ContentInterface, provided: frozenset[str]) -> Admission:
    """Apply the content interface to one Site, in the order the rules depend on.

    1. A file that sets a renamed setting under both names is refused, even
       with equal values. So is a file that names a parameter with a
       template in a mapping that holds, or leads to, a listed or renamed
       setting, or sets a key above a renamed setting to a template, since
       deployment resolves either later and every other rule reads it as
       written.
    2. A listed setting set to null or to a type other than its neutral
       value's is refused in the file that sets it, and so is a key above a
       listed setting set to anything but a mapping or null. Renamed settings
       keep their released meaning for every value, so neither check reads
       them.
    3. For each renamed setting, the last file whose value survives the merge
       under either name gives the value, and the admitted Site carries only
       the new name. A file that clears a mapping clears what earlier files
       set under it, as the merge does.
    4. Every listed feature is an engine feature or one the content provides.
    5. A listed setting whose value differs from what content without its
       feature would use needs that feature. Content without it reads the
       renamed setting as written and leaves the others at their neutral
       values, so a Site that means the same to both stays usable on both.

    An admitted Site is read as `written_site` returns it, as its files
    wrote it, so admitting it again gives the outcome, values and warnings
    that admitting the Site it came from gives.
    """
    site = written_site(site, interface)
    diagnostics = list(feature_diagnostics(site, provided))
    listed = interface.listed_paths
    if not listed and not interface.renamed:
        return Admission(None if diagnostics else site, tuple(diagnostics))
    segments = _segments(interface)
    named = _named(segments)
    layers, files = _layers(site, list(segments.values()), named)

    refused = False
    for layer, containers in zip(layers, files):
        for mapping in named:
            node = read_site_value(containers, mapping)
            templated = _templated(node)
            for key in node if templated else ():
                if key in templated:
                    refused = True
                    diagnostics.append(ContentDiagnostic(
                        "content.site-path-templated",
                        f"{layer.origin} names the parameter '{key}' with a template, under "
                        f"{'.'.join(mapping)}, where the content declares settings that validation checks before "
                        "deployment. Write the name without a template, so validation can see which setting the "
                        "Site sets.",
                        "site", source_path=layer.path,
                    ))
        for item in interface.renamed:
            # A template above an old name resolves only at deployment, so the rename cannot carry what it holds.
            old = segments[item.path]
            for depth in range(2, len(old)):
                value = read_site_value(containers, old[:depth])
                if isinstance(value, str) and "{{" in value:
                    refused = True
                    diagnostics.append(ContentDiagnostic(
                        "content.site-path-templated",
                        f"{layer.origin} sets {'.'.join(old[:depth])} with a template, above {item.path}, which "
                        f"the content renamed {item.replacement}. Write it as a mapping without a template, so "
                        "validation can carry the setting to its new name.",
                        "site", source_path=layer.path,
                    ))
            if (
                read_site_value(containers, segments[item.path]) is not SITE_VALUE_ABSENT
                and read_site_value(containers, segments[item.replacement]) is not SITE_VALUE_ABSENT
            ):
                refused = True
                diagnostics.append(ContentDiagnostic(
                    "content.site-path-conflict",
                    f"{layer.origin} sets {item.path} and {item.replacement}. Keep {item.replacement} and "
                    f"remove {item.path} in that file.",
                    "site", source_path=layer.path,
                ))
        for path, (_, neutral) in listed.items():
            value = read_site_value(containers, segments[path])
            if value is SITE_VALUE_ABSENT or type(value) is type(neutral):
                continue
            refused = True
            name, phrase, remedy = _KINDS[type(neutral)]
            detail = (
                f"{layer.origin} sets {path} to null. Remove it to inherit the value, or set {phrase}."
                if value is None else
                f"{layer.origin} sets {path} to {_kind(value)}. It takes {name}. {remedy}"
            )
            diagnostics.append(ContentDiagnostic("content.invalid-type", detail, "site", source_path=layer.path))
        blocked: set[tuple[str, ...]] = set()
        for path in listed:
            for depth in range(1, len(segments[path])):
                above = segments[path][:depth]
                value = read_site_value(containers, above)
                if value is SITE_VALUE_ABSENT or value is None or isinstance(value, dict) or above in blocked:
                    continue
                refused = True
                blocked.add(above)
                diagnostics.append(ContentDiagnostic(
                    "content.invalid-type",
                    f"{layer.origin} sets {'.'.join(above)} to {_kind(value)}. It contains {path}, so it "
                    "takes a mapping.",
                    "site", source_path=layer.path,
                ))
    if refused:
        return Admission(None, tuple(diagnostics))

    merged = site_containers(site)
    admitted, used, applied = _carry_renamed(merged, files, segments, interface)
    writers = {path: _merged(files, path_segments)[1] for path, path_segments in segments.items()}
    warnings = []
    for item in used:
        old = segments[item.path]
        old_layers = [
            layer for layer, containers in zip(layers, files)
            if read_site_value(containers, old) is not SITE_VALUE_ABSENT
        ]
        warnings.append(_renamed_warning(
            old_layers, item, read_site_value(merged, old), listed.get(item.replacement), site.required_features,
        ))

    replaced = {item.replacement: item.path for item in interface.renamed}
    needed: list[str] = []
    for path, (feature, neutral) in listed.items():
        if feature in site.required_features:
            continue
        new_value = read_site_value(admitted, segments[path])
        new_value = neutral if new_value is SITE_VALUE_ABSENT else new_value
        old_path = replaced.get(path)
        old_value = read_site_value(merged, segments[old_path]) if old_path else SITE_VALUE_ABSENT
        if _same(new_value, neutral if old_value is SITE_VALUE_ABSENT else old_value):
            continue
        if feature not in needed:
            needed.append(feature)
        remedy = (
            f"Add {feature} to the Site's requiredFeatures, so content that cannot honor the setting "
            "refuses the Site."
        )
        if old_value is SITE_VALUE_ABSENT:
            detail = f"Site '{site.name}' sets {path}, which needs {feature}. {remedy}"
        else:
            detail = (
                f"Site '{site.name}' sets {path}, which overrides {old_path} from "
                f"{layers[writers[old_path]].origin} and needs {feature}. {remedy}"
            )
        diagnostics.append(ContentDiagnostic("content.site-feature-undeclared", detail, "site"))

    admitted_site = site if not applied else replace(
        site, labels=admitted["labels"], parameters=admitted["parameters"], properties=admitted["properties"],
        _renamed=applied,
    )
    return Admission(None if diagnostics else admitted_site, tuple(diagnostics), tuple(warnings), tuple(needed))


def changed_settings(site: Site, interface: ContentInterface) -> tuple[tuple[str, Any], ...]:
    """Return each listed setting that an admitted Site sets to a value other than its neutral one.

    The pairs are a path and its value, in the order the interface lists them.
    """
    containers = site_containers(site)
    changed = []
    for path, (_feature, neutral) in interface.listed_paths.items():
        value = read_site_value(containers, site_path_segments(path))
        if value is not SITE_VALUE_ABSENT and not _same(value, neutral):
            changed.append((path, copy.deepcopy(value)))
    return tuple(changed)


def selection_labels(site: Site, interface: ContentInterface) -> dict[str, Any]:
    """Return a Site's labels as a selector reads them, which is as the content reads them.

    A renamed label is read under its new name, and under its old name too
    when the Site sets the old name, as a step condition reads it. The value
    comes from rule 3 of `admit_site`, whether or not the content refuses the
    Site, so a selector reaches a refused Site by the value admission gives
    it, and validation reports why it is refused. An admitted Site is read
    as its files wrote it, as admission reads it, so it is selected as the
    Site it came from. Loading refuses a Site file past the value limit, and
    a Site whose files merge past it, so a Site that loading built is always
    read here. Only a Site built or changed in Python can be past the limit.
    It is read by its labels as written, so it fails no selection, and
    validation refuses it once it is selected.
    """
    if not any(site_path_segments(item.path)[0] == "labels" for item in interface.renamed):
        return site.labels
    try:
        site = written_site(site, interface)
    except ContentError:
        return site.labels
    segments = _segments(interface)
    _, files = _layers(site, list(segments.values()), _named(segments))
    carried, _, applied = _carry_renamed(site_containers(site), files, segments, interface)
    read = replace(
        site, labels=carried["labels"], parameters=carried["parameters"], properties=carried["properties"],
        _renamed=applied,
    )
    return read.reference_view().labels


def _segments(interface: ContentInterface) -> dict[str, tuple[str, ...]]:
    """Return the segments of every path that the interface lists or renamed."""
    return {
        path: site_path_segments(path)
        for path in (*interface.listed_paths, *(item.path for item in interface.renamed))
    }


def _named(segments: dict[str, tuple[str, ...]]) -> list[tuple[str, ...]]:
    """Return each parameter mapping on the way to a listed or renamed setting.

    A templated name in one could resolve to the setting or to a key above it.
    """
    return sorted({
        path_segments[:depth]
        for path_segments in segments.values() if path_segments[0] == "parameters"
        for depth in range(1, len(path_segments))
    })


def _carry_renamed(
    merged: dict[str, Any], files: list[dict[str, Any]], segments: dict[str, tuple[str, ...]],
    interface: ContentInterface,
) -> tuple[dict[str, Any], list[RenamedSitePath], tuple[tuple[Any, ...], ...]]:
    """Carry each renamed setting a Site uses to its new name, as rule 3 of `admit_site` says.

    Returns the Site's containers with each renamed setting under its new
    name only, the renamed settings the Site uses, and the record of each
    that an admitted Site keeps in `_renamed`. A record is the old and new
    segments, then what `written_site` needs to undo the rename: depth 0
    and the old name's value when the new name kept its own value, or else
    the shallowest depth along the new name where the Site held no mapping,
    and what it held there, if anything, as a tuple of one value. Last is
    a seal over the record and the value the new name holds.
    """
    carried = copy.deepcopy(merged)
    used = []
    applied = []
    for item in interface.renamed:
        old, new = segments[item.path], segments[item.replacement]
        old_writer = _merged(files, old)[1]
        if old_writer is None:
            continue
        new_writer = _merged(files, new)[1]
        if new_writer is None or new_writer < old_writer:
            depth = next(
                depth for depth in range(2, len(new) + 1)
                if depth == len(new) or not isinstance(read_site_value(merged, new[:depth]), dict)
            )
            held = read_site_value(merged, new[:depth])
            undo = (depth, () if held is SITE_VALUE_ABSENT else (copy.deepcopy(held),))
            _put(carried, new, copy.deepcopy(read_site_value(merged, old)))
        else:
            undo = (0, copy.deepcopy(read_site_value(merged, old)))
        remove_site_value(carried, old)
        used.append(item)
        applied.append((old, new, *undo))
    sealed = tuple(
        (old, new, depth, held, _seal(old, new, depth, held, read_site_value(carried, new)))
        for old, new, depth, held in applied
    )
    return carried, used, sealed


def _kind(value: Any) -> str:
    return {
        str: "a string", bool: "a boolean", int: "a number", float: "a number", list: "a list", dict: "a mapping",
    }.get(type(value), f"a {type(value).__name__}")


def site_near_misses(
    site: Site, interface: ContentInterface, accepted: frozenset[str] | None,
) -> tuple[str, ...]:
    """Return one local warning for each Site key that looks like a misspelled declared setting.

    A key warns when it sits in the same mapping as a listed or renamed
    setting and misspells its name, as `siteops.name_matching` defines: a
    different case, a trailing `s`, or typing errors that keep every word. A
    key that leaves out or rewords a word does not warn, since it can mean
    another setting. Two to four equally close settings are all named. The
    declared names themselves are quiet, and so is a top level parameter that
    a template in the plan accepts. `accepted` is None when no template in
    the plan runs for the Site, so no top level parameter is checked. A key
    close to a renamed setting suggests the new name.
    """
    candidates: dict[tuple[str, ...], list[tuple[str, str]]] = {}
    for path in interface.listed_paths:
        segments = site_path_segments(path)
        candidates.setdefault(segments[:-1], []).append((segments[-1], path))
    for item in interface.renamed:
        segments = site_path_segments(item.path)
        candidates.setdefault(segments[:-1], []).append((segments[-1], item.replacement))
    containers = site_containers(site)
    messages = []
    for container, names in candidates.items():
        mapping = read_site_value(containers, container)
        if not isinstance(mapping, dict) or (container == ("parameters",) and accepted is None):
            continue
        declared = {name for name, _ in names}
        for key in mapping:
            if not isinstance(key, str) or key in declared or (container == ("parameters",) and key in accepted):
                continue
            closest = set(name_matching.matches(key, [name for name, _ in names]))
            # An old name and its replacement suggest the same path, which is named once.
            suggestions = name_matching.choices(list(dict.fromkeys(
                suggestion for name, suggestion in names if name in closest
            )))
            if not suggestions:
                continue
            reason = (
                "which no template accepts" if container == ("parameters",)
                else "which the selected content does not declare"
            )
            named = suggestions[0] if len(suggestions) == 1 else f"one of: {', '.join(suggestions)}"
            messages.append(
                f"Site '{site.name}' sets {'.'.join((*container, key))}, {reason}. Did you mean {named}?"
            )
    return tuple(messages)


def renamed_path_origin(site: Site, interface: ContentInterface, path: str) -> str | None:
    """Return the file of a Site that gives a renamed setting its value, whichever name `path` uses.

    Returns None when the content renamed no setting at `path`, or no file of
    the Site sets either name.
    """
    item = next((entry for entry in interface.renamed if path in (entry.path, entry.replacement)), None)
    if item is None:
        return None
    written = written_site(site, interface)
    old, new = site_path_segments(item.path), site_path_segments(item.replacement)
    layers, files = _layers(written, [old, new], [])
    writers = [writer for writer in (_merged(files, old)[1], _merged(files, new)[1]) if writer is not None]
    return layers[max(writers)].origin if writers else None


def renamed_parameters(interface: ContentInterface) -> dict[str, str]:
    """Return the new name of each renamed parameter by its old name.

    The content interface lets a parameter rename name only top-level
    parameters, so each name is one key of the merged parameters.
    """
    return {
        site_path_segments(item.path)[1]: site_path_segments(item.replacement)[1]
        for item in interface.renamed if item.path.startswith("parameters.")
    }


def parameter_rename_warning(reference: str, old_name: str, new_name: str, site: str | None = None) -> str:
    """The local warning for a parameter file that sets a renamed parameter under its old name."""
    resolved = "" if site is None else f" once its templates resolve for Site '{site}'"
    return (
        f"Parameter file {reference} sets {old_name}{resolved}, renamed {new_name}. The old name still works, and "
        "content from before the rename reads only it. Once every pipeline that reads that file uses content "
        "with the new name, use the new name in that file."
    )


def renamed_parameter_conflicts(
    names: Iterable[Any], interface: ContentInterface, reference: str, source: Path | None = None,
    site: str | None = None,
) -> tuple[ContentDiagnostic, ...]:
    """Refuse one parameter file whose names give a renamed parameter under both its old and its new name.

    `names` are the file's top-level names, as written, or with `site` as
    they resolve for that Site. A name that is not a string is left to the
    merge, which refuses it with `content.invalid-type`.
    """
    present = {name for name in names if isinstance(name, str)}
    resolved = "" if site is None else f" once its templates resolve for Site '{site}'"
    return tuple(
        ContentDiagnostic(
            "content.site-path-conflict",
            f"Parameter file {reference} sets {old} and its new name {new}{resolved}. Keep {new} and remove {old} "
            "in that file.",
            "parameters", source_path=source,
        )
        for old, new in renamed_parameters(interface).items() if old in present and new in present
    )


def carry_parameter_names(parameters: dict[Any, Any], interface: ContentInterface) -> dict[Any, Any]:
    """Return parameters with each renamed parameter under its new name, in the order they were written.

    Parameter files carry a rename before the tiers merge, as admission
    carries one in a Site's files, so the merge reads one setting under one
    name and keeps its documented precedence. A top-level name survives every
    merge, so carrying it in each file gives what merging under one name
    gives. The merged parameters carry once more after they resolve, for a
    name that only a key with a template gives. The caller first refuses
    parameters that set both names.
    """
    renamed = renamed_parameters(interface)
    if not any(isinstance(key, str) and key in renamed for key in parameters):
        return parameters
    return {renamed.get(key, key) if isinstance(key, str) else key: value for key, value in parameters.items()}
