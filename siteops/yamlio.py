"""Load the YAML the engine reads, rejecting a mapping key written twice.

Sites, manifests, and parameter files are all operator-authored YAML, and YAML
keeps the last of a repeated key. A parameter file that declares `devices:`
in two places therefore deploys only the second block, and a site that sets
`properties:` twice loses the first. Nothing downstream can detect that, since
the discarded content is gone by the time the engine sees the document.

Every engine YAML read goes through `load`, so the guard covers each surface
once rather than per caller. `DuplicateKeyError` derives from `yaml.YAMLError`,
so a caller that already tolerates a parse error keeps its behavior.

`load` also bounds the work a document can cause, from the parser's events and
before any node or value is built: at most 4 MiB of input, at most 100 levels
of nesting as written, and the alias rule of Go's yaml.v3. Each limit counts
work, not decoded values, so a reader's own value and depth limits still apply
after decoding and keep their messages. A refusal is a `YamlStructureLimitError`
whose `limit` names the rule, so each reader reports it in its own words.
`load_bounded` keeps the budgets that inspection readers already use.
"""

import collections.abc
import io
from typing import Any, cast

import yaml
from yaml.composer import ComposerError
from yaml.parser import ParserError

# Input size, nesting as written and alias expansion that `load` admits.
MAX_BYTES = 4 * 1024 * 1024
MAX_DEPTH = 100
# yaml.v3 (`allowedAliasRatio` in decode.go) lets aliases supply 99 percent of
# the decoded nodes up to 400,000 of them, falling linearly to 10 percent at
# 4,000,000, once more than 100 nodes come from aliases and more than 1,000 are
# decoded in all.
_ALIAS_RATIO_LOW = 400_000
_ALIAS_RATIO_HIGH = 4_000_000
_ALIAS_MIN_ALIASED = 100
_ALIAS_MIN_DECODED = 1_000
_UNREADABLE_VALUE = "found a value that its type cannot hold. Correct it, or remove any type tag, such as !!int, and quote it to keep it as text."
_UNKNOWN_TAG = "found a tag that Site Ops does not read. Quote a value that begins with !."


class DuplicateKeyError(yaml.constructor.ConstructorError):
    """A mapping key appeared twice in one document."""


class YamlStructureLimitError(yaml.YAMLError):
    """YAML exceeds an inspection budget, or a parser limit of `load` that `limit` names.

    `limit` is `bytes`, `depth` or `aliases` for a parser limit, and `None` for
    an inspection budget of `load_bounded`.
    """

    def __init__(self, message: str, limit: str | None = None, mark: yaml.Mark | None = None):
        super().__init__(message)
        self.limit = limit
        self.problem_mark = mark


def size_limit_text() -> str:
    """The input size limit of `load`, as a message names it."""
    mib = 1024 * 1024
    return f"{MAX_BYTES // mib} MiB" if MAX_BYTES % mib == 0 else f"{MAX_BYTES:,} bytes"


def limit_predicate(error: YamlStructureLimitError) -> str:
    """Say which parser limit stopped a file, as the predicate of a sentence about it."""
    if error.limit == "bytes":
        return f"is larger than {size_limit_text()}"
    if error.limit == "depth":
        return f"nests more than {MAX_DEPTH} levels deep as written"
    return "repeats YAML aliases more than Site Ops reads"


def limit_sentence(label: str, error: YamlStructureLimitError, split: str) -> str:
    """Say which parser limit stopped the file that `label` names, and what to change.

    `split` is the reader's advice for a file larger than the size limit.
    """
    remedies: dict[str | None, str] = {"bytes": split, "depth": "Write it with fewer levels."}
    remedy = remedies.get(error.limit, "Write repeated values with fewer aliases.")
    return f"{label} {limit_predicate(error)}. {remedy}"


def allowed_alias_share(decoded: int) -> float:
    """The share of `decoded` nodes that aliases may supply, as yaml.v3 allows it."""
    if decoded <= _ALIAS_RATIO_LOW:
        return 0.99
    if decoded >= _ALIAS_RATIO_HIGH:
        return 0.10
    return 0.99 - 0.89 * (decoded - _ALIAS_RATIO_LOW) / (_ALIAS_RATIO_HIGH - _ALIAS_RATIO_LOW)


class _EventBudget:
    """Count the work a document's events will cause, as the composer takes each one.

    Nodes are counted as yaml.v3 decodes them: the document, each scalar,
    collection and alias, and for an alias the whole node it names again, which
    also counts as decoded through an alias. The anchored node's size includes
    the aliases inside it. An alias to a node still open, which only a value
    that contains itself has, adds nothing more, so the reader's own check
    reports that value.
    """

    def __init__(self) -> None:
        self.depth = 0
        self.decoded = 0
        self.aliased = 0
        self.sizes: dict[str, int] = {}
        self.open: list[list] = []

    def take(self, event: yaml.Event) -> None:
        if isinstance(event, yaml.CollectionStartEvent):
            self.depth += 1
            if self.depth > MAX_DEPTH:
                raise YamlStructureLimitError(
                    f"YAML nests more than {MAX_DEPTH} levels deep as written.", "depth", event.start_mark,
                )
            self.decoded += 1
            self.open.append([event.anchor, 1])
        elif isinstance(event, yaml.CollectionEndEvent):
            self.depth -= 1
            anchor, size = self.open.pop()
            if anchor is not None:
                self.sizes[anchor] = size
            self._add(size)
        elif isinstance(event, yaml.ScalarEvent):
            self.decoded += 1
            if event.anchor is not None:
                self.sizes[event.anchor] = 1
            self._add(1)
        elif isinstance(event, yaml.AliasEvent):
            named = self.sizes.get(event.anchor, 0)
            self.decoded += 1 + named
            self.aliased += named
            self._add(1 + named)
            self._check_aliases(event.start_mark)
        elif isinstance(event, yaml.DocumentStartEvent):
            self.decoded += 1
        elif isinstance(event, yaml.DocumentEndEvent):
            self._check_aliases(event.start_mark)

    def _add(self, size: int) -> None:
        if self.open:
            self.open[-1][1] += size

    def _check_aliases(self, mark: yaml.Mark) -> None:
        if (
            self.aliased > _ALIAS_MIN_ALIASED
            and self.decoded > _ALIAS_MIN_DECODED
            and self.aliased / self.decoded > allowed_alias_share(self.decoded)
        ):
            raise YamlStructureLimitError("YAML repeats aliases more than Site Ops reads.", "aliases", mark)


class _StrictLoader(yaml.SafeLoader):
    """`SafeLoader` that fails on a duplicate mapping key rather than dropping one.

    It also applies the parser limits of `load` to each event as the composer
    takes it, before the composer opens a deeper level or builds a node.
    """

    def __init__(self, stream) -> None:
        super().__init__(stream)
        self._budget: _EventBudget | None = _EventBudget()

    def get_event(self):
        event = super().get_event()
        if self._budget is not None:
            self._budget.take(event)
        return event

    # PyYAML repeats an unknown alias or tag in its message. Each is often a value, such as a password, that
    # begins with `*` or `!` and needs quotes, so these messages give its place and the remedy instead.

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent) and self.peek_event().anchor not in self.anchors:
            raise ComposerError(
                None, None, "found an alias that no anchor defines. Quote a value that begins with *.",
                self.peek_event().start_mark,
            )
        return super().compose_node(parent, index)

    def parse_node(self, block=False, indentless_sequence=False):
        try:
            return super().parse_node(block, indentless_sequence)
        except ParserError as error:
            if not str(error.problem).startswith("found undefined tag handle"):
                raise
            raise ParserError(None, None, _UNKNOWN_TAG, error.problem_mark) from None

    def construct_object(self, node, deep=False):
        """Report a value that its type cannot hold, such as the date 2026-02-30, at its line and without the value."""
        try:
            return super().construct_object(node, deep)
        except (ValueError, OverflowError, LookupError, AttributeError):
            pass
        except yaml.constructor.ConstructorError as error:
            # The `!!binary` constructor's own error, which can hold part of the value.
            if "base64" not in str(error.problem):
                raise
        raise yaml.constructor.ConstructorError(None, None, _UNREADABLE_VALUE, node.start_mark)

    def construct_undefined(self, node):
        raise yaml.constructor.ConstructorError(None, None, _UNKNOWN_TAG, node.start_mark)


def _construct_mapping(loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False):
    # A generator, matching the constructor it replaces. PyYAML yields the
    # empty mapping first so an anchor can refer to it before it is filled,
    # which is what lets a recursive structure load, and defers the rest
    # through its own state machine rather than the Python stack.
    data: dict = {}
    yield data

    seen: set = set()
    for key_node, _ in node.value:
        # The parent constructor flattens `<<` into the mapping after this
        # pre-pass, so it is not a key to compare. It also turns a bare `=`,
        # tagged as a YAML value key, into the string "=", so compare it as
        # that string rather than constructing it, which would fail.
        if key_node.tag == "tag:yaml.org,2002:merge":
            continue
        if key_node.tag == "tag:yaml.org,2002:value":
            key = key_node.value
        else:
            key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, collections.abc.Hashable):
            # The predicate the standard constructor uses, so the two cannot
            # disagree. It reports the unhashable key with its own message.
            continue
        if key in seen:
            raise DuplicateKeyError(
                "while constructing a mapping",
                node.start_mark,
                (
                    f"found a duplicate key {key!r}. YAML keeps the last one, so "
                    f"the first is discarded. Merge them or rename one."
                ),
                key_node.start_mark,
            )
        seen.add(key)

    data.update(yaml.SafeLoader.construct_mapping(loader, node, deep=deep))


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)
# PyYAML reads None as any other tag, which its type stub leaves out.
_StrictLoader.add_constructor(cast(Any, None), _StrictLoader.construct_undefined)


class _NamedText(io.StringIO):
    """Text read from a file, keeping the file's name for the marks of an error."""

    def __init__(self, text: str, name: str) -> None:
        super().__init__(text)
        self.name = name


def _at_start(stream: io.TextIOBase) -> bool:
    try:
        return stream.tell() == 0
    except OSError:
        return False


def _within_bytes(stream: Any) -> str | bytes | _NamedText:
    """Return `stream` as text or bytes within the size limit, reading at most one byte past it from a file.

    A text file at its start is measured in the bytes it holds, read from its
    binary buffer before decoding, so newline translation and multibyte
    characters change neither the limit nor how much is read. One that was read
    in part holds decoded text that its buffer has passed, so the rest is read
    as text. The text keeps the file's name for the marks of an error.
    """
    name = getattr(stream, "name", None)
    buffer = getattr(stream, "buffer", None) if isinstance(stream, io.TextIOBase) and _at_start(stream) else None
    content: Any
    if buffer is not None:
        content = buffer.read(MAX_BYTES + 1)
    elif hasattr(stream, "read"):
        content = stream.read(MAX_BYTES + 1)
    else:
        name, content = None, stream
    if isinstance(content, str):
        size = len(content) if len(content) > MAX_BYTES else len(content.encode("utf-8", "surrogatepass"))
    else:
        size = len(content)
    if size > MAX_BYTES:
        raise YamlStructureLimitError(f"YAML input is larger than {size_limit_text()}.", "bytes")
    if buffer is not None:
        content = cast(bytes, content).decode(stream.encoding, stream.errors or "strict")
    if isinstance(name, str) and isinstance(content, str):
        return _NamedText(content, name)
    return content


def load(stream):
    """Parse one YAML document from `stream`, which may be text or a file object.

    Returns:
        The parsed document, or `None` for an empty one, matching
        `yaml.safe_load`.

    Raises:
        YamlStructureLimitError: The input is larger than 4 MiB, nests more
            than 100 levels as written, or repeats aliases past yaml.v3's
            rule. `limit` names which, and no node has been built.
        DuplicateKeyError: A mapping key appeared twice. The message names the
            key and both positions.
        yaml.YAMLError: The document is not well-formed.
    """
    return yaml.load(_within_bytes(stream), Loader=_StrictLoader)


def load_bounded(text: str, *, max_nodes: int = 10000, max_depth: int = 40) -> Any:
    """Use the engine's YAML rules within explicit inspection budgets.

    `max_nodes` bounds expanded scalar and collection nodes, including repeated
    alias references. Parsing admits at most three times that many events to
    account for collection start/end markers. `max_depth` bounds collection
    nesting and expanded alias depth. Unbounded execution loading is unchanged.

    Raises:
        YamlStructureLimitError: A parsing or expanded-structure budget is exceeded.
        DuplicateKeyError: A mapping declares a key more than once.
        yaml.YAMLError: The document is otherwise malformed.
    """
    depth = 0
    events = 0

    # Both passes use the strict loader, so that an error of either leaves out the text of an unknown tag. Inspection
    # keeps its own budget, with no alias rule.
    reader, loader = _StrictLoader(text), _StrictLoader(text)
    reader._budget = loader._budget = None
    while reader.check_event():
        event = reader.get_event()
        events += 1
        if isinstance(event, yaml.events.CollectionStartEvent):
            depth += 1
        elif isinstance(event, yaml.events.CollectionEndEvent):
            depth -= 1
        if events > max_nodes * 3 or depth > max_depth:
            raise YamlStructureLimitError("YAML structure exceeds the inspection limit.")

    try:
        root = loader.get_single_node()
        if root is None:
            return None
        pending = [(root, 0)]
        expanded = 0
        while pending:
            node, depth = pending.pop()
            expanded += 1
            if expanded > max_nodes or depth > max_depth:
                raise YamlStructureLimitError("Expanded YAML exceeds the inspection limit.")
            if isinstance(node, yaml.MappingNode):
                for key, value in node.value:
                    pending.extend(((key, depth + 1), (value, depth + 1)))
            elif isinstance(node, yaml.SequenceNode):
                pending.extend((value, depth + 1) for value in node.value)
        return loader.construct_document(root)
    finally:
        loader.dispose()
