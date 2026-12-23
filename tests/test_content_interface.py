"""The content interface: its closed schema, where it is read from, and the package feature it needs."""

import copy
import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from siteops import artifacts, cli, content_interface, package_builder
from siteops import workspace_package as package
from siteops.artifacts import ArtifactError, PayloadFile
from siteops.content_interface import (
    EMPTY_INTERFACE,
    ContentInterface,
    ContentInterfaceError,
    InterfaceFeature,
    RenamedSitePath,
    local_interface_path,
    parse_content_interface,
    read_content_interface,
)
from siteops.models import Site
from siteops.orchestrator import Orchestrator
from siteops.site_admission import admit_site
from siteops.workspace_compatibility import CONTENT_INTERFACE_FEATURE, SUPPORTED_FEATURES
from tests.site_documents import _site, _write

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "interface-workspace"
FEATURE = "example.widget-control/v1"
VALID = yaml.safe_load((FIXTURE / "contracts" / "content-interface.yaml").read_text(encoding="utf-8"))
sys.path.insert(0, str(ROOT / "scripts"))

from workspace_release import WorkspaceBuild, WorkspaceReleaseError  # noqa: E402  # pyright: ignore[reportMissingImports]


@pytest.fixture
def root(tmp_path):
    workspace = tmp_path / "workspace"
    shutil.copytree(FIXTURE, workspace)
    return workspace


def _changed(change):
    document = copy.deepcopy(VALID)
    change(document)
    return document


def test_the_fixture_interface_parses_to_its_features_and_renames():
    interface = parse_content_interface(VALID)
    assert interface.feature_names == {FEATURE}
    assert dict(interface.listed_paths) == {
        "parameters.skipAllWidgetGrants": (FEATURE, False), "parameters.skipVaultWidgetGrant": (FEATURE, False),
    }
    assert [(item.path, item.replacement) for item in interface.renamed] == [
        ("parameters.skipWidgetGrant", "parameters.skipVaultWidgetGrant"),
    ]


def _feature(name, paths):
    return {"name": name, "sitePaths": paths}


def _paths(count, prefix="p"):
    return {f"parameters.{prefix}{index}": False for index in range(count)}


@pytest.mark.parametrize("document", [
    pytest.param([], id="not a mapping"),
    pytest.param(_changed(lambda d: d.update(extra=1)), id="unknown top field"),
    pytest.param(_changed(lambda d: d.update(apiVersion="siteops/v2")), id="api version"),
    pytest.param(_changed(lambda d: d.update(kind="Interface")), id="kind"),
    pytest.param(_changed(lambda d: d.update(features=None)), id="null features"),
    pytest.param(_changed(lambda d: d.update(features={"name": FEATURE})), id="features not a list"),
    pytest.param(_changed(lambda d: d.update(features=[_feature(f"f.n{i}/v1", {}) for i in range(65)])),
                 id="more than 64 features"),
    pytest.param(_changed(lambda d: d["features"][0].update(extra=1)), id="feature field unknown"),
    pytest.param(_changed(lambda d: d["features"][0].pop("sitePaths")), id="feature without sitePaths"),
    pytest.param(_changed(lambda d: d["features"][0].update(name="widget-control/v1")), id="engine feature name"),
    pytest.param(_changed(lambda d: d["features"][0].update(name="example.0x/v1")), id="invalid feature name"),
    pytest.param(_changed(lambda d: d["features"].append(_feature(FEATURE, {}))), id="feature twice"),
    pytest.param(_changed(lambda d: d["features"][0].update(sitePaths=["parameters.a"])), id="paths not a mapping"),
    pytest.param(_changed(lambda d: d["features"][0].update(sitePaths=_paths(65))), id="more than 64 paths"),
    pytest.param(_changed(lambda d: d.update(features=[_feature(f"f.n{i}/v1", _paths(52, f"n{i}x")) for i in range(5)],
                                             deprecatedSitePaths=[])), id="more than 256 listed paths"),
    *(pytest.param(_changed(lambda d, path=path: d["features"][0]["sitePaths"].update({path: False})), id=path)
      for path in ("spec.subscription", "parameters", "labels.a.b", "parameters.a[0]", "parameters.a-b",
                   "parameters.", "parameters.caf\u00e9", "properties." + ".".join("s" * 8),
                   "parameters." + "a" * 65, "name")),
    pytest.param(_changed(lambda d: d["features"].append(
        _feature("example.other/v1", {"parameters.skipAllWidgetGrants": False}))), id="path in two features"),
    *(pytest.param(_changed(lambda d, value=value: d["features"][0]["sitePaths"].update(
        {"parameters.skipAllWidgetGrants": value})), id=f"neutral {label}")
      for label, value in (("null", None), ("float", 0.0), ("list", []), ("mapping", {}))),
    pytest.param(_changed(lambda d: d["features"][0]["sitePaths"].update({"labels.tier": False})),
                 id="label neutral not text"),
    pytest.param(_changed(lambda d: d.update(deprecatedSitePaths={"path": "parameters.a"})), id="renames not a list"),
    pytest.param(_changed(lambda d: d.update(deprecatedSitePaths=[
        {"path": f"parameters.old{i}", "replacement": "parameters.skipVaultWidgetGrant"} for i in range(65)])),
        id="more than 64 renames"),
    pytest.param(_changed(lambda d: d["deprecatedSitePaths"][0].update(extra=1)), id="rename field unknown"),
    pytest.param(_changed(lambda d: d["deprecatedSitePaths"][0].update(path="parameters.skipAllWidgetGrants")),
                 id="deprecated path listed"),
    pytest.param(_changed(lambda d: d["deprecatedSitePaths"][0].update(replacement="parameters.unlisted")),
                 id="replacement not listed"),
    pytest.param(_changed(lambda d: d["deprecatedSitePaths"].append(
        {"path": "parameters.skipWidgetGrant", "replacement": "parameters.skipAllWidgetGrants"})),
        id="path deprecated twice"),
    pytest.param(_changed(lambda d: d["deprecatedSitePaths"].append(
        {"path": "parameters.olderWidgetGrant", "replacement": "parameters.skipVaultWidgetGrant"})),
        id="replacement shared"),
    pytest.param(_changed(lambda d: d["deprecatedSitePaths"].append(
        {"path": "parameters.olderWidgetGrant", "replacement": "parameters.skipWidgetGrant"})), id="chain"),
    pytest.param(_changed(lambda d: d["deprecatedSitePaths"][0].update(path="properties.skipWidgetGrant")),
                 id="rename across containers"),
    pytest.param(_changed(lambda d: d["features"][0]["sitePaths"].update({"parameters.skipAllWidgetGrants.x": False})),
                 id="listed paths nest"),
    pytest.param(_changed(lambda d: d["deprecatedSitePaths"][0].update(path="parameters.skipVaultWidgetGrant.old")),
                 id="deprecated path nests in a listed one"),
])
def test_a_document_outside_the_schema_is_refused(document):
    with pytest.raises(ContentInterfaceError) as caught:
        parse_content_interface(document)
    diagnostic = caught.value.diagnostic
    assert (diagnostic.code, diagnostic.subject) == ("content.invalid-type", "workspace")
    assert str(caught.value).startswith("The content interface contracts/content-interface.yaml is invalid: ")


def _rename(path, replacement):
    return {"path": path, "replacement": replacement}


def test_a_document_with_several_problems_reports_the_first_in_the_schema_s_order():
    """Fixing the reported problem uncovers the next: the header, both lists, each feature with its paths, each rename,
    then paths that nest."""
    document = {
        "extra": 1, "apiVersion": "siteops/v2", "kind": "ContentInterface", "features": None, "deprecatedSitePaths": None,
    }
    many = [_feature(f"f.n{index}/v1", _paths(52, f"n{index}x")) for index in range(5)]
    feature = _feature(FEATURE, {"parameters.new": False, "parameters.box": 1, "parameters.box.on": False,
                                 "properties.mode": "x"})
    fixes = [
        ("it has unknown fields 'extra'", lambda: document.pop("extra")),
        ("it must declare apiVersion siteops/v1", lambda: document.update(apiVersion="siteops/v1")),
        ("features must be a list", lambda: document.update(features=[feature, 3])),
        ("deprecatedSitePaths must be a list", lambda: document.update(deprecatedSitePaths=[3])),
        ("each feature must have exactly the fields", lambda: document.update(features=[_feature("Bad", 3)])),
        ("a feature name must be a content feature name", lambda: document.update(
            features=[feature, _feature(FEATURE, 3)])),
        (f"feature {FEATURE} is declared more than once", lambda: document.update(features=[_feature(FEATURE, 3)])),
        (f"sitePaths of {FEATURE} must be a mapping", lambda: document.update(
            features=[_feature(FEATURE, {"bad": None})])),
        ("a Site path must name a key", lambda: document.update(
            features=[feature, _feature("example.other/v1", {"parameters.new": None})])),
        ("parameters.new is listed by more than one feature", lambda: document.update(
            features=[_feature(FEATURE, {"labels.tier": None})])),
        ("the neutral value of labels.tier must be a boolean", lambda: document.update(
            features=[_feature(FEATURE, {"labels.tier": 1})])),
        ("the neutral value of labels.tier must be a string", lambda: document.update(features=many)),
        ("it lists more than 256 Site paths", lambda: document.update(features=[feature])),
        ("each deprecated Site path must have exactly", lambda: document.update(
            deprecatedSitePaths=[_rename("bad", "bad")])),
        ("a Site path must name a key", lambda: document.update(
            deprecatedSitePaths=[_rename("parameters.new", "parameters.unlisted")])),
        ("parameters.new is both listed and deprecated", lambda: document.update(
            deprecatedSitePaths=[_rename("parameters.old", "parameters.unlisted")])),
        ("the replacement of parameters.old must be a Site path", lambda: document.update(
            deprecatedSitePaths=[_rename("parameters.old", "parameters.new"), _rename("parameters.old", "parameters.new")])),
        ("parameters.old is deprecated more than once", lambda: document.update(
            deprecatedSitePaths=[_rename("parameters.old", "parameters.new"), _rename("properties.a", "parameters.new")])),
        ("parameters.new replaces more than one", lambda: document.update(
            deprecatedSitePaths=[_rename("properties.a", "parameters.new")])),
        ("properties.a and its replacement must be in the same Site container", lambda: document.update(
            deprecatedSitePaths=[_rename("properties.a", "properties.mode")])),
        ("deprecatedSitePaths supports only top-level parameters", lambda: document.update(
            deprecatedSitePaths=[_rename("parameters.old", "parameters.new")])),
        ("parameters.box contains parameters.box.on. Site paths must not nest", lambda: feature["sitePaths"].pop(
            "parameters.box")),
    ]
    for problem, fix in fixes:
        with pytest.raises(ContentInterfaceError) as refused:
            parse_content_interface(document, Path("contracts/content-interface.yaml"))
        assert str(refused.value).startswith(
            f"The content interface contracts/content-interface.yaml is invalid: {problem}")
        assert refused.value.diagnostic.source_path == Path("contracts/content-interface.yaml")
        fix()
    assert parse_content_interface(document) == ContentInterface(
        (InterfaceFeature(FEATURE, (("parameters.new", False), ("parameters.box.on", False), ("properties.mode", "x"))),),
        (RenamedSitePath("parameters.old", "parameters.new"),))


@pytest.mark.parametrize("interface", [
    ContentInterface((InterfaceFeature(FEATURE, (("parameters", False),)),)),
    ContentInterface(renamed=(RenamedSitePath("parameters", "parameters.new"),)),
], ids=["listed", "renamed"])
def test_an_interface_built_in_python_with_an_invalid_path_fails_when_a_site_is_admitted(interface):
    """Only the parser checks paths. One that it did not read has no segments for admission to follow."""
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus")
    with pytest.raises(TypeError):
        admit_site(site, interface, interface.feature_names)


@pytest.mark.parametrize("value", [False, True, "", "text", 0, 7])
def test_neutral_values_take_booleans_strings_and_integers(value):
    interface = parse_content_interface(_changed(
        lambda d: d["features"][0]["sitePaths"].update({"parameters.skipAllWidgetGrants": value}),
    ))
    assert interface.listed_paths["parameters.skipAllWidgetGrants"] == (FEATURE, value)


def test_a_document_with_no_features_or_renames_provides_nothing():
    assert parse_content_interface({"apiVersion": "siteops/v1", "kind": "ContentInterface"}) == EMPTY_INTERFACE


@pytest.mark.parametrize("raw", [
    pytest.param((FIXTURE / "contracts" / "content-interface.yaml").read_bytes() + b"#" + b"x" * (256 * 1024),
                 id="over 256 KiB"),
    pytest.param(b"kind: \xff\n", id="not UTF-8"),
    pytest.param(b"kind: [unterminated\n", id="not YAML"),
    pytest.param(b"kind: ContentInterface\nkind: ContentInterface\n", id="duplicate key"),
    pytest.param(b"a: " + b"[" * 12 + b"]" * 12 + b"\n", id="too deep"),
    pytest.param(b"---\nkind: a\n---\nkind: b\n", id="two documents"),
])
def test_an_unreadable_document_is_refused_naming_it(tmp_path, raw):
    path = tmp_path / "content-interface.yaml"
    path.write_bytes(raw)
    with pytest.raises(ContentInterfaceError) as caught:
        read_content_interface(path)
    assert caught.value.diagnostic.source_path == path


def test_a_directory_in_place_of_the_document_is_refused(root):
    (root / "contracts" / "content-interface.yaml").unlink()
    (root / "contracts" / "content-interface.yaml").mkdir()
    with pytest.raises(ContentInterfaceError):
        read_content_interface(local_interface_path(root))


def test_absent_means_no_features(root):
    shutil.rmtree(root / "contracts")
    assert local_interface_path(root) is None
    (root / "contracts").mkdir()
    assert local_interface_path(root) is None
    (root / "contracts").rmdir()
    (root / "contracts").write_text("", encoding="utf-8")
    assert local_interface_path(root) is None
    assert read_content_interface(None) == EMPTY_INTERFACE


def _as_link(monkeypatch, module, path):
    """Make the engine read one node as a link, as a symbolic link or reparse point reads on any platform."""
    inode = path.lstat().st_ino
    original = module.is_link
    monkeypatch.setattr(module, "is_link", lambda info: info.st_ino == inode or original(info))


@pytest.mark.parametrize("target", ["directory", "broken"])
def test_a_link_in_place_of_the_contracts_directory_is_refused(root, monkeypatch, target):
    if target == "broken":
        shutil.rmtree(root / "contracts")
        (root / "contracts").write_text("", encoding="utf-8")
    _as_link(monkeypatch, content_interface, root / "contracts")
    with pytest.raises(ContentInterfaceError) as caught:
        local_interface_path(root)
    assert "contracts is a link. Use a directory inside the workspace" in str(caught.value)


def test_a_linked_document_is_refused_without_being_read(root, monkeypatch):
    path = root / "contracts" / "content-interface.yaml"
    _as_link(monkeypatch, artifacts, path)
    with pytest.raises(ContentInterfaceError) as caught:
        read_content_interface(local_interface_path(root))
    assert "must be a regular file that can be read, not a link" in str(caught.value)


def test_unknown_fields_are_named_quoted_and_bounded():
    document = {**VALID, **{f"extra{index}": 1 for index in range(6)}, "a\nb" + "x" * 80: 1}
    with pytest.raises(ContentInterfaceError) as caught:
        parse_content_interface(document)
    shown = repr("a\nb" + "x" * 61 + "...")
    assert f"it has unknown fields {shown}, 'extra0', 'extra1', 'extra2', 'extra3', 2 more." in str(caught.value)
    assert "\n" not in str(caught.value)


@pytest.mark.parametrize("directory,name", [("contracts", "Content-Interface.yaml"), ("Contracts", "content-interface.yaml")])
def test_a_name_that_differs_only_in_case_is_refused(root, directory, name):
    shutil.rmtree(root / "contracts")
    _write(root / directory / name, VALID)
    with pytest.raises(ContentInterfaceError) as caught:
        local_interface_path(root)
    assert "Use the canonical name contracts/content-interface.yaml" in str(caught.value)


def test_the_selected_content_provides_its_features_to_validation(root):
    _write(root / "sites" / "plant-a.yaml", _site(requiredFeatures=[FEATURE, "step-reports/v1"]))
    _write(root / "sites" / "plant-b.yaml", _site("plant-b", requiredFeatures=["example.other/v1"]))
    result = Orchestrator(root).validate(root / "manifests" / "widget.yaml")
    assert [(item.code, item.private_detail.split(",")[0]) for item in result.diagnostics] == [
        ("content.site-feature-unsupported", "Site 'plant-b' needs example.other/v1"),
    ]


def test_loading_a_site_does_not_read_the_interface(root):
    _write(root / "sites" / "plant-a.yaml", _site(requiredFeatures=[FEATURE], parameters={"skipWidgetGrant": True}))
    with_interface = Orchestrator(root).load_site("plant-a")
    (root / "contracts" / "content-interface.yaml").write_text("not: [valid", encoding="utf-8")
    assert Orchestrator(root).load_site("plant-a") == with_interface
    shutil.rmtree(root / "contracts")
    assert Orchestrator(root).load_site("plant-a") == with_interface


def _cli(monkeypatch, *arguments):
    monkeypatch.setattr(sys, "argv", ["siteops", *arguments])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    return stopped.value.code


@pytest.mark.parametrize("command", [
    ("validate", "manifests/widget.yaml"),
    ("plan", "manifests/widget.yaml", "--describe"),
    ("deploy", "manifests/widget.yaml", "--yes"),
    ("inputs", "manifests/widget.yaml"),
])
def test_an_invalid_interface_refuses_every_content_command(root, monkeypatch, capsys, command):
    _write(root / "sites" / "plant-a.yaml", _site())
    (root / "contracts" / "content-interface.yaml").write_text(
        "apiVersion: siteops/v1\nkind: ContentInterface\nfeatures: 7\n", encoding="utf-8",
    )
    assert _cli(monkeypatch, "-w", str(root), *command) == 1
    captured = capsys.readouterr()
    assert "The content interface contracts/content-interface.yaml is invalid" in captured.out + captured.err
    assert _cli(monkeypatch, "-w", str(root), "sites", "plant-a") == 0


@pytest.mark.parametrize("command", ["validate", "plan", "deploy"])
def test_an_invalid_interface_publishes_its_code(root, monkeypatch, capsys, command):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    _write(root / "sites" / "plant-a.yaml", _site())
    (root / "contracts" / "content-interface.yaml").write_text("features: []\n", encoding="utf-8")
    extra = ["--describe"] if command == "plan" else ["--yes"] if command == "deploy" else []
    assert _cli(monkeypatch, "-w", str(root), command, "manifests/widget.yaml", *extra, "--output", "json") == 1
    document = json.loads(capsys.readouterr().out)
    assert any(
        item["code"] == "content.invalid-type" and item.get("subject") == "workspace"
        for item in document["diagnostics"]
    )


def test_an_invalid_interface_refuses_validation_that_selects_no_site(root):
    (root / "contracts" / "content-interface.yaml").write_text("features: 7\n", encoding="utf-8")
    result = Orchestrator(root).validate(root / "manifests" / "widget.yaml")
    assert [(item.code, item.subject) for item in result.diagnostics] == [("content.invalid-type", "workspace")]


ANSWERS = ["--input", "siteName=plant-a", "--input", "subscription=00000000-0000-0000-0000-000000000001",
           "--input", "resourceGroup=rg-plant-a", "--input", "location=eastus"]


@pytest.mark.parametrize("command", ["validate", "plan", "deploy"])
@pytest.mark.parametrize("explicit", ["answers", "site-file"])
def test_an_invalid_interface_is_the_only_diagnostic_for_an_explicit_site(root, monkeypatch, capsys, command,
                                                                          explicit):
    (root / "contracts" / "content-interface.yaml").write_text("features: 7\n", encoding="utf-8")
    site = ["--site-file", str(_write(root.parent / "direct.yaml", {"kind": "Site"}))]
    extra = ["--describe"] if command == "plan" else ["--yes"] if command == "deploy" else []
    assert _cli(monkeypatch, "-w", str(root), command, "manifests/widget.yaml", *extra,
                *(ANSWERS if explicit == "answers" else site), "--output", "json") == 1
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert [(item["code"], item.get("subject")) for item in document["diagnostics"]] == [
        ("content.invalid-type", "workspace"),
    ]
    assert "is invalid" not in captured.err


@pytest.mark.parametrize("command", ["plan", "deploy"])
@pytest.mark.parametrize("redacted", [False, True])
def test_an_invalid_interface_keeps_its_diagnostic_in_plain_output_for_an_explicit_site(
    root, monkeypatch, capsys, command, redacted,
):
    """Plain output names the problem as it does for a configured Site, and redacted output keeps the code's
    guidance and link rather than a bare preparation failure."""
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
    (root / "contracts" / "content-interface.yaml").write_text("features: 7\n", encoding="utf-8")
    extra = ["--describe"] if command == "plan" else ["--yes"]
    assert _cli(monkeypatch, "-w", str(root), command, "manifests/widget.yaml", *extra, *ANSWERS) == 1
    captured = capsys.readouterr()
    text = " ".join((captured.out + captured.err).split())
    assert "Command preparation failed" not in text
    assert ("diagnostics.md#contentinvalid-type" if redacted
            else "The content interface contracts/content-interface.yaml is invalid") in text


@pytest.mark.parametrize("command", ["plan", "deploy"])
def test_a_package_interface_failure_is_reported_as_a_result_for_typed_answers(root, monkeypatch, capsys, command):
    def refuse(self):
        raise ArtifactError("The package's content interface could not be read.", code="workspace.invalid")

    monkeypatch.setattr(Orchestrator, "content_interface", refuse)
    extra = ["--describe"] if command == "plan" else ["--yes"]
    assert _cli(monkeypatch, "-w", str(root), command, "manifests/widget.yaml", *extra, *ANSWERS) == 1
    captured = capsys.readouterr()
    assert "The package's content interface could not be read." in captured.out
    assert "Error:" not in captured.err


def test_browse_and_index_do_not_read_the_interface(root, monkeypatch, capsys):
    """Content inspection and index generation never read the interface, so an invalid one changes neither,
    while validation of the same workspace refuses it."""
    _write(root / "manifests" / "widget.entry.yaml", {
        "apiVersion": "siteops/v1alpha1", "kind": "DeploymentEntry", "role": "standalone", "category": "example",
        "tags": ["widget"], "outcome": "A widget in the selected Site's resource group.",
    })
    assert _cli(monkeypatch, "-w", str(root), "index", "--public") == 0
    generated = {path.name: path.read_bytes() for path in root.glob("siteops-index*.json")}
    assert sorted(generated) == ["siteops-index.inputs.json", "siteops-index.json"]
    assert json.loads(generated["siteops-index.json"])["entries"]
    capsys.readouterr()

    def outcomes():
        results = []
        for command in (("browse", "--output", "json"), ("index", "--public", "--check"), ("index", "--public")):
            code = _cli(monkeypatch, "-w", str(root), *command)
            captured = capsys.readouterr()
            results.append((code, captured.out, captured.err))
        return results

    expected = outcomes()
    assert [code for code, _, _ in expected] == [0, 0, 0]
    assert expected[1][1].startswith("Current index: 1 published manifests")
    (root / "contracts" / "content-interface.yaml").write_text("features: 7\n", encoding="utf-8")
    assert outcomes() == expected
    assert {path.name: path.read_bytes() for path in root.glob("siteops-index*.json")} == generated
    assert _cli(monkeypatch, "-w", str(root), "validate", "manifests/widget.yaml") == 1
    assert "The content interface contracts/content-interface.yaml is invalid" in capsys.readouterr().err


def test_the_engine_supports_the_package_feature():
    assert CONTENT_INTERFACE_FEATURE == "content-interface/v1" and CONTENT_INTERFACE_FEATURE in SUPPORTED_FEATURES


def _snapshot(tmp_path, workspace=FIXTURE):
    snapshot = tmp_path / "snapshot"
    shutil.copytree(workspace, snapshot / "workspace")
    return snapshot


def _build(snapshot, output, **overrides):
    return package_builder.build_package(snapshot, output, **{
        "workspace": "workspace", "kit_id": "example.widget", "version": "1.0.0",
        "source_revision": "fixture", "siteops_range": ">=1.0.0b1,<2", **overrides,
    })


def test_the_producer_records_the_feature_and_the_package_route_reads_the_interface(tmp_path):
    inspection = _build(_snapshot(tmp_path), tmp_path / "widget.zip")
    assert CONTENT_INTERFACE_FEATURE in inspection.metadata.required_features
    materialized = tmp_path / "materialized"
    package.extract_package(tmp_path / "widget.zip", inspection.sha256, materialized)
    binding = package.MaterializedPackageBinding.bind(inspection, materialized, "manifests/widget.yaml")
    sites = tmp_path / "project"
    _write(sites / "sites" / "plant-a.yaml", _site(requiredFeatures=[FEATURE]))
    _write(sites / "sites" / "plant-b.yaml", _site("plant-b", requiredFeatures=["example.other/v1"]))
    orchestrator = Orchestrator(binding.workspace, site_config_root=sites, materialized_package=binding)
    assert orchestrator.content_interface().feature_names == {FEATURE}
    result = orchestrator.validate(binding.manifest_path)
    assert [item.private_detail.split(",")[0] for item in result.diagnostics] == [
        "Site 'plant-b' needs example.other/v1",
    ]


@pytest.mark.parametrize("route", ["package build", "local workspace with project Sites"])
def test_content_that_renames_a_label_is_refused_on_each_route(tmp_path, route):
    """A rename names top-level parameters only, so package build and validate refuse content that renames a
    label, naming the supported form."""
    workspace = tmp_path / "content"
    shutil.copytree(FIXTURE, workspace)
    path = workspace / "contracts" / "content-interface.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["features"][0]["sitePaths"]["labels.widgetTier"] = "basic"
    document["deprecatedSitePaths"].append({"path": "labels.tier", "replacement": "labels.widgetTier"})
    _write(path, document)
    expected = ("deprecatedSitePaths supports only top-level parameters, such as parameters.oldName to "
                "parameters.newName, not labels.tier to labels.widgetTier.")
    if route == "package build":
        with pytest.raises(ArtifactError) as caught:
            _build(_snapshot(tmp_path, workspace), tmp_path / "widget.zip")
        assert expected in str(caught.value.private_message)
        assert not (tmp_path / "widget.zip").exists()
        return
    sites = tmp_path / "project"
    _write(sites / "sites" / "plant-a.yaml", _site(labels={"environment": "dev", "tier": "gold"}))
    result = Orchestrator(workspace, site_config_root=sites).validate(workspace / "manifests" / "widget.yaml")
    assert [(item.code, item.subject) for item in result.diagnostics] == [("content.invalid-type", "workspace")]
    assert expected in result.diagnostics[0].private_detail


def test_a_package_without_an_interface_records_no_interface_feature(tmp_path):
    snapshot = _snapshot(tmp_path)
    shutil.rmtree(snapshot / "workspace" / "contracts")
    assert CONTENT_INTERFACE_FEATURE not in _build(snapshot, tmp_path / "widget.zip").metadata.required_features


def test_a_package_whose_workspace_is_its_root_records_the_feature(tmp_path):
    snapshot = tmp_path / "snapshot"
    shutil.copytree(FIXTURE, snapshot)
    inspection = _build(snapshot, tmp_path / "widget.zip", workspace=".")
    assert CONTENT_INTERFACE_FEATURE in inspection.metadata.required_features


def test_the_producer_refuses_an_invalid_interface_before_any_template_compiles(tmp_path):
    snapshot = _snapshot(tmp_path)
    (snapshot / "workspace" / "contracts" / "content-interface.yaml").write_text("features: 7\n", encoding="utf-8")
    (snapshot / "workspace" / "templates" / "other.bicep").write_text("param name string\n", encoding="utf-8")
    manifest = snapshot / "workspace" / "manifests" / "widget.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + "  - name: other\n    template: templates/other.bicep\n",
        encoding="utf-8",
    )

    def no_compiler():
        raise AssertionError("No template compiles for an invalid interface.")

    with pytest.raises(ArtifactError) as caught:
        _build(snapshot, tmp_path / "widget.zip", compilation_session_factory=no_compiler)
    assert "content interface" in str(caught.value)
    assert "contracts/content-interface.yaml is invalid" in str(caught.value.private_message)
    assert not (tmp_path / "widget.zip").exists()


def test_the_producer_refuses_an_interface_named_in_another_case(tmp_path):
    snapshot = _snapshot(tmp_path)
    interface = snapshot / "workspace" / "contracts" / "content-interface.yaml"
    interface.rename(interface.with_name("Content-Interface.yaml"))
    with pytest.raises(ArtifactError, match="canonical"):
        _build(snapshot, tmp_path / "widget.zip")


def test_the_release_declaration_must_list_the_feature(tmp_path):
    build = WorkspaceBuild.from_document({
        "workspace": "workspace", "id": "example.widget", "package": "widget.zip",
        "compatibility": {"siteops": ">=1.0.0b1,<2", "requiredFeatures": ["manifest/v1"]},
        "licenses": ["LICENSE"],
    })
    with pytest.raises(WorkspaceReleaseError, match="does not list"):
        _build(_snapshot(tmp_path), tmp_path / "widget.zip", require_features=build.require_listed_features)
    listed = WorkspaceBuild.from_document({
        "workspace": "workspace", "id": "example.widget", "package": "widget.zip",
        "compatibility": {"siteops": ">=1.0.0b1,<2", "requiredFeatures": ["manifest/v1", CONTENT_INTERFACE_FEATURE]},
        "licenses": ["LICENSE"],
    })
    _build(_snapshot(tmp_path / "listed"), tmp_path / "listed.zip", require_features=listed.require_listed_features)


def _document(paths, features=("manifest/v1", package.COMPILED_TEMPLATE_FEATURE), workspace="workspace"):
    records = tuple(PayloadFile(path, "0" * 64, 1) for path in paths)
    return package.WorkspacePackage(
        "example", "1", "revision", workspace, ">=1.0.0b1,<2", features, records,
        package.workspace_tree_digest(records, workspace), (),
    ).document()


@pytest.mark.parametrize("workspace", ["workspace", "."])
def test_a_package_carrying_an_interface_must_require_the_feature(workspace):
    prefix = "" if workspace == "." else workspace + "/"
    carrying = (f"{prefix}contracts/content-interface.yaml", f"{prefix}manifests/widget.yaml")
    with pytest.raises(ArtifactError, match="content-interface/v1"):
        package.WorkspacePackage.from_document(_document(carrying, workspace=workspace))
    accepted = package.WorkspacePackage.from_document(_document(
        carrying, ("manifest/v1", package.COMPILED_TEMPLATE_FEATURE, CONTENT_INTERFACE_FEATURE), workspace,
    ))
    assert CONTENT_INTERFACE_FEATURE in accepted.required_features
    package.WorkspacePackage.from_document(_document((f"{prefix}manifests/widget.yaml",), workspace=workspace))


@pytest.mark.parametrize("path", ["workspace/contracts/Content-Interface.yaml", "workspace/CONTRACTS/content-interface.yaml"])
def test_a_package_interface_in_another_case_is_refused(path):
    features = ("manifest/v1", package.COMPILED_TEMPLATE_FEATURE, CONTENT_INTERFACE_FEATURE)
    with pytest.raises(ArtifactError, match="canonical"):
        package.WorkspacePackage.from_document(_document((path,), features))
