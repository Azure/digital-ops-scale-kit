"""Tests for the engine's YAML loader.

A duplicate mapping key is the failure this loader exists to stop. YAML keeps
the last one, so the operator's first block is discarded before anything
downstream can see it, and the deploy reports success having written something
other than what was authored.
"""


from typing import Any, cast

import pytest
import yaml

from siteops import yamlio


@pytest.mark.parametrize("value,remedy", [
    pytest.param("*hunter2", "Quote a value that begins with *.", id="alias"),
    pytest.param("!hunter2", "Quote a value that begins with !.", id="tag"),
    pytest.param("!hunter2!x", "Quote a value that begins with !.", id="tag handle"),
])
@pytest.mark.parametrize("place", ["password: {}\n", "list:\n  - {}\n", "{} : 1\n"])
def test_an_unquoted_value_that_yaml_reads_as_an_alias_or_tag_stays_out_of_the_message(tmp_path, place, value, remedy):
    """The message gives the line and the remedy. PyYAML's own text would repeat the value."""
    path = tmp_path / "site.yaml"
    path.write_text("name: a\n" + place.format(value), encoding="utf-8")
    with open(path, encoding="utf-8") as stream, pytest.raises(yaml.YAMLError) as refused:
        yamlio.load(stream)
    message = str(refused.value)
    assert remedy in message and "line " in message and "hunter2" not in message
    assert refused.value.__suppress_context__ or refused.value.__context__ is None


def test_known_aliases_and_tags_still_load():
    assert yamlio.load("a: &x [1]\nb: *x\nc: !!str 2\nd: &r {self: *r}\n")["c"] == "2"


class TestDuplicateKeys:
    def test_a_duplicated_key_is_rejected(self):
        with pytest.raises(yamlio.DuplicateKeyError):
            yamlio.load("name: first\nname: second\n")

    def test_the_message_names_the_key_and_the_consequence(self):
        with pytest.raises(yamlio.DuplicateKeyError) as excinfo:
            yamlio.load("properties:\n  a: 1\nproperties:\n  b: 2\n")
        message = str(excinfo.value)
        assert "'properties'" in message
        assert "discarded" in message

    def test_a_duplicate_nested_in_a_mapping_is_rejected(self):
        """The guard applies at every depth, not only at the document root."""
        document = "site:\n  properties:\n    dataflows: a\n    dataflows: b\n"
        assert yaml.safe_load(document)["site"]["properties"] == {"dataflows": "b"}
        with pytest.raises(yamlio.DuplicateKeyError):
            yamlio.load(document)

    def test_a_duplicate_inside_a_sequence_entry_is_rejected(self):
        """Declaration entries are sequence items, so the guard has to reach them."""
        with pytest.raises(yamlio.DuplicateKeyError):
            yamlio.load("dataflows:\n  - name: a\n    name: b\n")

    def test_the_same_key_in_sibling_mappings_is_allowed(self):
        """Two entries may each carry `name`. Only a repeat within one mapping is wrong."""
        loaded = yamlio.load("dataflows:\n  - name: a\n  - name: b\n")
        assert [entry["name"] for entry in loaded["dataflows"]] == ["a", "b"]

    @pytest.mark.parametrize("document", [
        "=: first\n=: second\n",
        '=: first\n"=": second\n',
        '"=": first\n=: second\n',
    ])
    def test_a_repeated_equals_key_is_rejected(self, document):
        """YAML tags a bare `=` key as a value key, then loads it as the string "=".

        The bare and quoted spellings are therefore the same key, in either order.
        """
        assert yaml.safe_load(document) == {"=": "second"}
        with pytest.raises(yamlio.DuplicateKeyError, match="duplicate key '='"):
            yamlio.load(document)

    def test_the_error_is_a_yaml_error(self):
        """A caller that already tolerates a parse error keeps its behavior.

        Two engine call sites deliberately swallow `yaml.YAMLError`, one to
        defer reporting to a path with more context and one to answer a
        yes-or-no question about a file. Neither should start raising.
        """
        assert issubclass(yamlio.DuplicateKeyError, yaml.YAMLError)


class TestOrdinaryDocuments:
    def test_a_well_formed_document_loads(self):
        loaded = yamlio.load("kind: Site\nproperties:\n  resourceSets:\n    dataflows: none\n")
        assert loaded["properties"]["resourceSets"]["dataflows"] == "none"

    def test_an_empty_document_loads_as_none(self):
        """Matches `yaml.safe_load`, since callers apply `or {}` to the result."""
        assert yamlio.load("") is None

    def test_malformed_yaml_still_raises(self):
        with pytest.raises(yaml.YAMLError):
            yamlio.load("a:\n  b: 1\n    c: 2\n")

    def test_an_equals_key_and_keys_containing_equals_load(self):
        assert yamlio.load("=: bare\nx=y: pair\n") == {"=": "bare", "x=y": "pair"}
        assert yamlio.load('"=": quoted\n') == {"=": "quoted"}

    def test_a_merge_key_still_resolves(self):
        """`<<` appears once per mapping, so the guard must not break inheritance."""
        loaded = yamlio.load(
            "base: &base\n  a: 1\nchild:\n  <<: *base\n  b: 2\n"
        )
        assert loaded["child"] == {"a": 1, "b": 2}

    def test_a_merge_key_override_is_allowed(self):
        """An explicit key wins over one pulled in by `<<`, which is not a duplicate.

        Checking for duplicates after the merge is applied would reject this,
        since the merged key and the explicit one both land in the same mapping.
        """
        loaded = yamlio.load(
            "base: &base\n  a: 1\n  b: 2\nchild:\n  <<: *base\n  a: 99\n"
        )
        assert loaded["child"] == {"a": 99, "b": 2}

    def test_competing_merge_sources_resolve_as_the_installed_pyyaml_does(self):
        """Which of two merged sources wins a shared key differs across PyYAML 6.0 releases.

        6.0.4 keeps the second source for some keys where 6.0.3 keeps the first,
        so the engine's loader is held to the installed version's own result,
        and an explicit key still wins over both.
        """
        document = (
            "first: &first\n  shared: one\n  label: alpha\n"
            "second: &second\n  shared: two\n  region: beta\n"
            "child:\n  <<: [*first, *second]\n  label: own\n"
        )
        loaded = yamlio.load(document)
        assert loaded == yaml.load(document, Loader=yaml.SafeLoader)
        assert loaded["child"]["label"] == "own"
        assert loaded["child"]["region"] == "beta"

def _laughs(levels, width=10):
    """Anchors that each repeat the one before `width` times, from `width` written scalars."""
    lines = ["a0: &a0 [" + ", ".join(["x"] * width) + "]"]
    lines += [f"a{n}: &a{n} [" + ", ".join([f"*a{n - 1}"] * width) + "]" for n in range(1, levels + 1)]
    return "\n".join(lines) + "\n"


class TestParserLimits:
    """`load` bounds the work a document causes from the parser's events, before it builds a node."""

    @pytest.mark.parametrize("style", ["flow", "block"])
    def test_nesting_is_read_to_the_limit_and_refused_one_level_past_it(self, style):
        def nested(depth):
            if style == "flow":
                return "[" * depth + "1" + "]" * depth
            return "".join("  " * level + "k:\n" for level in range(depth - 1)) + "  " * (depth - 1) + "k: 1\n"

        assert yamlio.load(nested(yamlio.MAX_DEPTH)) is not None
        with pytest.raises(yamlio.YamlStructureLimitError) as refused:
            yamlio.load(nested(yamlio.MAX_DEPTH + 1))
        assert refused.value.limit == "depth"
        assert refused.value.problem_mark is not None

    def test_a_document_nested_far_past_the_limit_is_refused_before_anything_is_built(self, monkeypatch):
        """Composition recursed once per level, so 5,000 levels raised `RecursionError`. The limit stops first."""
        monkeypatch.setattr(yamlio._StrictLoader, "construct_document", lambda *a: pytest.fail("constructed"))
        with pytest.raises(yamlio.YamlStructureLimitError, match="as written"):
            yamlio.load("[" * 5000 + "1" + "]" * 5000)

    def test_the_input_size_is_read_to_the_limit_and_refused_one_byte_past_it(self, monkeypatch):
        monkeypatch.setattr(yamlio, "MAX_BYTES", 64)
        assert yamlio.load("k: " + "v" * 61) == {"k": "v" * 61}
        with pytest.raises(yamlio.YamlStructureLimitError, match="larger than 64 bytes") as refused:
            yamlio.load("k: " + "v" * 62)
        assert refused.value.limit == "bytes"
        # The limit counts encoded bytes, so 64 characters with a two-byte character are past it.
        with pytest.raises(yamlio.YamlStructureLimitError):
            yamlio.load("k: " + "\u00e9" + "v" * 60)

    @pytest.mark.parametrize("text", ["k: " + "v" * 10_000, "k: " + "\u00e9" * 10_000], ids=["ascii", "multibyte"])
    def test_a_file_is_read_no_further_than_one_byte_past_the_limit(self, monkeypatch, tmp_path, text):
        monkeypatch.setattr(yamlio, "MAX_BYTES", 64)
        path = tmp_path / "large.yaml"
        path.write_text(text, encoding="utf-8")
        with open(path, "r", encoding="utf-8") as stream:
            with pytest.raises(yamlio.YamlStructureLimitError):
                yamlio.load(stream)
            assert cast(Any, stream.buffer).tell() == 65

    def test_a_file_is_measured_in_the_bytes_it_holds_before_newlines_are_translated(self, monkeypatch, tmp_path):
        """A text stream reads CRLF as one character, so counting what it returns let a larger file through."""
        monkeypatch.setattr(yamlio, "MAX_BYTES", 64)
        path = tmp_path / "crlf.yaml"
        def lines(count):
            return b"".join(f"k{index}: 1\r\n".encode() for index in range(count))

        path.write_bytes(lines(10))  # 70 bytes, 60 characters once read as text
        with open(path, "r", encoding="utf-8") as stream:
            with pytest.raises(yamlio.YamlStructureLimitError) as refused:
                yamlio.load(stream)
        assert refused.value.limit == "bytes"
        path.write_bytes(lines(9))  # 63 bytes
        with open(path, "r", encoding="utf-8") as stream:
            assert yamlio.load(stream) == {f"k{index}": 1 for index in range(9)}

    def test_the_size_limit_is_four_mebibytes(self):
        assert (yamlio.MAX_BYTES, yamlio.size_limit_text()) == (4 * 1024 * 1024, "4 MiB")

    @pytest.mark.parametrize("decoded,share", [
        (1_001, 0.99), (400_000, 0.99), (2_200_000, 0.545), (4_000_000, 0.10), (9_000_000, 0.10),
    ])
    def test_aliases_may_supply_the_share_that_yaml_v3_allows(self, decoded, share):
        assert yamlio.allowed_alias_share(decoded) == pytest.approx(share)

    def test_repeated_aliases_are_refused_before_anything_is_built(self, monkeypatch):
        monkeypatch.setattr(yamlio._StrictLoader, "construct_document", lambda *a: pytest.fail("constructed"))
        with pytest.raises(yamlio.YamlStructureLimitError, match="repeats aliases") as refused:
            yamlio.load(_laughs(8))
        assert refused.value.limit == "aliases"

    def test_ordinary_alias_reuse_loads(self):
        """Twenty anchored mappings used thirty times each come mostly, but not almost wholly, from aliases."""
        anchors = "".join(
            f"m{n}: &m{n} {{host: h{n}, port: {n}, tls: true, zone: z{n}, tier: t{n}}}\n" for n in range(20))
        uses = "uses:\n" + "".join(f"  - {{site: s{use}, endpoint: *m{use % 20}}}\n" for use in range(600))
        loaded = yamlio.load(anchors + uses)
        assert loaded["uses"][599]["endpoint"] == loaded["m19"]

    def test_a_small_document_may_come_almost_wholly_from_aliases(self):
        """The rule waits for more than 1,000 decoded nodes, as yaml.v3 does."""
        assert len(yamlio.load(_laughs(2))["a2"]) == 10

    def test_a_long_chain_of_merges_is_refused_and_a_short_one_loads(self, monkeypatch):
        """Each merge copies the pairs of the mapping it names, so a chain's work grows with its square."""
        def chain(links):
            return "m0: &m0 {k0: 0}\n" + "".join(f"m{n}: &m{n} {{<<: *m{n - 1}, k{n}: {n}}}\n" for n in range(1, links))

        assert len(yamlio.load(chain(100))["m99"]) == 100
        monkeypatch.setattr(yamlio._StrictLoader, "construct_document", lambda *a: pytest.fail("constructed"))
        with pytest.raises(yamlio.YamlStructureLimitError, match="repeats aliases"):
            yamlio.load(chain(1000))

    def test_a_value_that_contains_itself_is_left_to_the_reader(self):
        """An alias to a node still open adds nothing, so the reader's own check names the value that holds itself."""
        loaded = yamlio.load("box: &box {k: v, self: *box}\n")
        assert loaded["box"]["self"] is loaded["box"]

    def test_a_duplicate_key_within_the_limits_is_still_reported(self):
        with pytest.raises(yamlio.DuplicateKeyError):
            yamlio.load(_laughs(1) + "a0: again\n")

    @pytest.mark.parametrize("read", [yamlio.load, yamlio.load_bounded])
    @pytest.mark.parametrize("written", [
        "2026-02-30", "2026-01-01T25:00:00Z", "2026-01-01T00:00:00+99:00", "!!int s3cret", "!!int ''", "!!float s3cret",
        "!!bool s3cret", "!!timestamp s3cret", "!!binary s3cr\u00e9t", "!!binary s3cret", "9" * 4301,
        "1" + ":1" * 180 + ".0",
    ])
    def test_a_value_its_type_cannot_hold_is_a_syntax_error_at_its_line_without_the_value(self, read, written):
        """The scalar constructors raised their own `ValueError`, `KeyError` or `AttributeError`, some with the value."""
        with pytest.raises(yaml.constructor.ConstructorError) as refused:
            read(f"kept: 1\nbox: [{written}]\n")
        assert refused.value.problem_mark is not None and refused.value.problem_mark.line == 1
        assert refused.value.problem == (
            "found a value that its type cannot hold. Correct it, or remove any type tag, such as !!int, and quote it to "
            "keep it as text.")
        assert refused.value.context is None

    def test_a_file_that_was_read_in_part_is_parsed_from_where_the_reading_stopped(self, tmp_path):
        path = tmp_path / "site.yaml"
        path.write_text("# caf\u00e9\nname: caf\u00e9\nkept: 1\n", encoding="utf-8")
        with open(path, encoding="utf-8") as stream:
            stream.readline()
            assert yamlio.load(stream) == {"name": "caf\u00e9", "kept": 1}
        with open(path, encoding="utf-8") as stream:
            next(stream)
            assert yamlio.load(stream) == {"name": "caf\u00e9", "kept": 1}

    def test_a_limit_is_reported_before_a_duplicate_key(self):
        with pytest.raises(yamlio.YamlStructureLimitError):
            yamlio.load("k: 1\nk: " + "[" * 200 + "1" + "]" * 200 + "\n")

    def test_inspection_keeps_its_own_budget_without_the_alias_rule(self):
        """`load_bounded` admits up to 10,000 expanded nodes, which a document mostly made of aliases fits."""
        document = _laughs(2) + "a3: [" + ", ".join(["*a2"] * 5) + "]\n"
        assert len(yamlio.load_bounded(document)["a3"]) == 5
        with pytest.raises(yamlio.YamlStructureLimitError) as refused:
            yamlio.load(document)
        assert refused.value.limit == "aliases"
