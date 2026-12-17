"""A Site's `requiredFeatures`: reading each file in its shape, the union across files, and refusal."""

import json
import sys
from pathlib import Path

import pytest
import yaml

from siteops import cli
from siteops.diagnostics import REGISTRY, ContentError, public_entry
from siteops.guided_inputs import load_direct_site
from siteops.models import Site
from siteops.orchestrator import Orchestrator
from siteops.workspace_compatibility import site_feature_problem

CONTENT_FEATURE = "example.widget-control/v1"
SENTINELS = ("FactoryBlue", "PlantSecret", "customerA")


def _write(path: Path, document: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def _site(name: str = "plant-a", **fields) -> dict:
    return {
        "apiVersion": "siteops/v1", "kind": "Site", "name": name,
        "subscription": "00000000-0000-0000-0000-000000000001",
        "resourceGroup": f"rg-{name}", "location": "eastus", "labels": {"environment": "dev"}, **fields,
    }


def _nested(name: str = "plant-a", **spec) -> dict:
    return {
        "apiVersion": "siteops/v1", "kind": "Site",
        "metadata": {"name": name, "labels": {"environment": "dev"}},
        "spec": {
            "subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": f"rg-{name}",
            "location": "eastus", **spec,
        },
    }


def _template(**fields) -> dict:
    return {"apiVersion": "siteops/v1", "kind": "SiteTemplate", **fields}


@pytest.fixture
def root(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "templates").mkdir(parents=True)
    (workspace / "templates" / "empty.json").write_text(json.dumps({
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0", "resources": [],
    }), encoding="utf-8")
    _write(workspace / "manifests" / "smoke.yaml", {
        "apiVersion": "siteops/v1", "kind": "Manifest", "name": "smoke", "selector": "environment=dev",
        "steps": [{"name": "first", "template": "templates/empty.json", "scope": "resourceGroup"}],
    })
    (workspace / "sites").mkdir()
    return workspace


@pytest.mark.parametrize("shape", [_site, _nested])
def test_each_site_shape_reads_its_own_list(root, shape):
    _write(root / "sites" / "plant-a.yaml", shape(requiredFeatures=["step-reports/v1", CONTENT_FEATURE]))
    site = Orchestrator(root).load_site("plant-a")
    assert site.required_features == ("step-reports/v1", CONTENT_FEATURE)


def test_a_feature_list_in_the_other_shapes_place_is_a_placement_error(root):
    document = _nested()
    document["requiredFeatures"] = [CONTENT_FEATURE]
    _write(root / "sites" / "plant-a.yaml", document)
    with pytest.raises(ContentError) as caught:
        Orchestrator(root).load_site("plant-a")
    assert caught.value.diagnostic.code == "content.field-placement-invalid"


@pytest.mark.parametrize("overlay,features", [
    ({"metadata": {"labels": {"tier": "gold"}}, "requiredFeatures": [CONTENT_FEATURE]}, None),
    # Read as the overlay's own list, a later engine's feature would be refused before the placement.
    ({"metadata": {"labels": {"tier": "gold"}}, "requiredFeatures": ["later-engine/v1"]}, None),
    ({"requiredFeatures": [CONTENT_FEATURE]}, (CONTENT_FEATURE,)),
])
def test_an_overlay_with_metadata_alone_is_read_in_the_nested_shape(root, overlay, features):
    """An overlay that sets only metadata is in the nested shape, as the labels it sets are read, so a list at
    its top level is misplaced, while a flat overlay's list adds to the Site's."""
    _write(root / "sites" / "plant-a.yaml", _nested())
    _write(root / "sites.local" / "plant-a.yaml", overlay)
    if features is not None:
        assert Orchestrator(root).load_site("plant-a").required_features == features
        return
    with pytest.raises(ContentError) as caught:
        Orchestrator(root).load_site("plant-a")
    assert caught.value.diagnostic.code == "content.field-placement-invalid"


def test_every_file_adds_to_the_list_in_merge_order(root, tmp_path):
    extra = tmp_path / "extra"
    _write(root / "sites" / "shared" / "base.yaml", _template(requiredFeatures=["base.one/v1", "shared.two/v1"]))
    _write(root / "sites" / "plant-a.yaml", _site(inherits="shared/base.yaml", requiredFeatures=["site.three/v1"]))
    _write(extra / "plant-a.yaml", {"requiredFeatures": ["shared.two/v1", "extra.four/v1"]})
    _write(root / "sites.local" / "plant-a.yaml", {"requiredFeatures": ["local.five/v1"]})
    orchestrator = Orchestrator(root, extra_trusted_sites_dirs=[extra])

    site = orchestrator.load_site("plant-a")
    assert site.required_features == (
        "base.one/v1", "shared.two/v1", "site.three/v1", "extra.four/v1", "local.five/v1",
    )
    loaded, provenance = orchestrator.load_site_with_provenance("plant-a")
    assert loaded == site
    assert provenance["requiredFeatures"] == (
        f"sites/shared/base.yaml, sites/plant-a.yaml, {extra.joinpath('plant-a.yaml').as_posix()}, "
        "sites.local/plant-a.yaml"
    )


def test_a_child_cannot_drop_a_parents_feature_with_an_empty_list(root):
    _write(root / "sites" / "base.yaml", _template(requiredFeatures=[CONTENT_FEATURE]))
    _write(root / "sites" / "plant-a.yaml", _site(inherits="base.yaml", requiredFeatures=[]))
    assert Orchestrator(root).load_site("plant-a").required_features == (CONTENT_FEATURE,)


@pytest.mark.parametrize("arrangement", ["flat parent, nested Site", "nested Site, flat overlay"])
def test_lists_union_across_files_of_either_shape(root, arrangement):
    if arrangement == "flat parent, nested Site":
        _write(root / "sites" / "base.yaml", _template(requiredFeatures=["base.one/v1"]))
        document = _nested(requiredFeatures=["site.two/v1"])
        document["inherits"] = "base.yaml"
        _write(root / "sites" / "plant-a.yaml", document)
        expected = ("base.one/v1", "site.two/v1")
    else:
        _write(root / "sites" / "plant-a.yaml", _nested(requiredFeatures=["site.two/v1"]))
        _write(root / "sites.local" / "plant-a.yaml", {"requiredFeatures": ["local.three/v1"]})
        expected = ("site.two/v1", "local.three/v1")
    assert Orchestrator(root).load_site("plant-a").required_features == expected


def test_sites_sharing_a_template_parse_it_once_and_keep_its_features(root):
    template = _write(root / "sites" / "base.yaml", _template(requiredFeatures=[CONTENT_FEATURE]))
    for name in ("plant-a", "plant-b"):
        _write(root / "sites" / f"{name}.yaml", _site(name, inherits="base.yaml"))
    orchestrator = Orchestrator(root)
    first = orchestrator.load_site("plant-a")
    template.write_text("not: [valid", encoding="utf-8")
    second = orchestrator.load_site("plant-b")
    assert first.required_features == second.required_features == (CONTENT_FEATURE,)


@pytest.mark.parametrize("count,accepted", [(64, True), (65, False)])
def test_the_bound_applies_to_the_union_across_files(root, count, accepted):
    names = [f"feature.n{index}/v1" for index in range(count)]
    _write(root / "sites" / "base.yaml", _template(requiredFeatures=names[:40]))
    _write(root / "sites" / "plant-a.yaml", _site(inherits="base.yaml", requiredFeatures=names[40:]))
    orchestrator = Orchestrator(root)
    if accepted:
        assert len(orchestrator.load_site("plant-a").required_features) == 64
        return
    with pytest.raises(ContentError) as caught:
        orchestrator.load_site("plant-a")
    assert caught.value.diagnostic.code == "content.invalid-type"
    assert "more than 64 features across its files" in str(caught.value)


@pytest.mark.parametrize("value,phrase", [
    (["-/v1"], "invalid feature name"),
    (["0/v1"], "invalid feature name"),
    (["aio.0x/v1"], "invalid feature name"),
    (["Upper/v1"], "invalid feature name"),
    (["feature/v0"], "invalid feature name"),
    (["feature/v1 "], "invalid feature name"),
    (["feature/v1\n"], "invalid feature name"),
    ([1], "invalid feature name"),
    ([f"a{'b' * 125}/v1"], "invalid feature name"),
    ([CONTENT_FEATURE, CONTENT_FEATURE], "more than once"),
    (None, "requiredFeatures to null"),
    (CONTENT_FEATURE, "requiredFeatures to a string"),
    ({"name": CONTENT_FEATURE}, "requiredFeatures to a mapping"),
])
def test_a_malformed_list_is_refused_naming_its_file(root, value, phrase):
    parent = _write(root / "sites" / "base.yaml", _template(requiredFeatures=value))
    _write(root / "sites" / "plant-a.yaml", _site(inherits="base.yaml"))
    with pytest.raises(ContentError) as caught:
        Orchestrator(root).load_site("plant-a")
    diagnostic = caught.value.diagnostic
    assert (diagnostic.code, diagnostic.schema_field, diagnostic.source_path) == (
        "content.invalid-type", "requiredFeatures", parent,
    )
    assert str(caught.value).startswith("sites/base.yaml ") and phrase in str(caught.value)


@pytest.mark.parametrize("name", [
    "manifest/v1", "step-reports/v1", "a/v10", "a-b/v1", CONTENT_FEATURE, "a.b.c-d/v2", f"a{'b' * 124}/v1",
])
def test_valid_names_pass_the_grammar(name):
    assert site_feature_problem([name]) is None


def test_a_template_for_a_later_engine_names_the_feature_before_its_unknown_field(root):
    template = _write(root / "sites" / "base.yaml", _template(requiredFeatures=["later-engine/v1"], laterField=1))
    _write(root / "sites" / "plant-a.yaml", _site(inherits="base.yaml"))
    with pytest.raises(ContentError) as caught:
        Orchestrator(root).load_site("plant-a")
    assert caught.value.diagnostic.code == "content.site-feature-unsupported"
    assert caught.value.diagnostic.source_path == template
    assert "sites/base.yaml needs later-engine/v1, which this Site Ops engine does not provide" in str(caught.value)


def test_a_site_needing_a_later_engine_fails_to_load_even_when_not_selected(root):
    _write(root / "sites" / "plant-a.yaml", _site())
    _write(root / "sites" / "plant-b.yaml", _site(
        "plant-b", labels={"environment": "prod"}, requiredFeatures=["later-engine/v1"],
    ))
    orchestrator = Orchestrator(root)
    result = orchestrator.validate(root / "manifests" / "smoke.yaml", "environment=dev")
    codes = [diagnostic.code for diagnostic in result.diagnostics]
    assert codes == ["content.site-feature-unsupported", "plan.target-set-incomplete"]


def test_validation_refuses_a_content_feature_that_the_content_does_not_provide(root):
    _write(root / "sites" / "plant-a.yaml", _site(requiredFeatures=["step-reports/v1", CONTENT_FEATURE]))
    _write(root / "sites" / "plant-b.yaml", _site("plant-b", requiredFeatures=["step-reports/v1"]))
    result = Orchestrator(root).validate(root / "manifests" / "smoke.yaml")
    assert [(item.code, item.private_detail) for item in result.diagnostics] == [(
        "content.site-feature-unsupported",
        f"Site 'plant-a' needs {CONTENT_FEATURE}, which the selected content does not provide. "
        "The refusal keeps content that cannot honor the Site's settings from ignoring them. Select a content "
        "release that provides it with `siteops project pin` or `--source`, or update the local workspace. Remove "
        "a feature only together with the settings that need it.",
    )]


@pytest.mark.parametrize("features,code", [
    (("later-engine/v1",), "content.site-feature-unsupported"),
    (("Not A Feature",), "content.invalid-type"),
    (tuple(f"feature.n{index}/v1" for index in range(65)), "content.invalid-type"),
])
def test_a_python_site_is_checked_when_it_is_validated(root, features, code):
    site = Site("python-site", "00000000-0000-0000-0000-000000000001", "rg", "eastus", required_features=features)
    result = Orchestrator(root).validate(root / "manifests" / "smoke.yaml", sites=[site])
    assert code in {diagnostic.code for diagnostic in result.diagnostics}


@pytest.mark.parametrize("features,code", [
    (["later-engine/v1"], "content.site-feature-unsupported"),
    (["-/v1"], "content.invalid-type"),
])
def test_a_site_file_is_checked_naming_it(tmp_path, features, code):
    path = _write(tmp_path / "direct.yaml", _site(requiredFeatures=features, laterField=True))
    with pytest.raises(ContentError) as caught:
        load_direct_site(path)
    assert (caught.value.diagnostic.code, caught.value.diagnostic.source_path) == (code, path)
    assert str(caught.value).startswith(str(path))


def test_the_registry_names_both_remedies_and_the_site_addendum_names_a_newer_engine():
    unsupported = public_entry(REGISTRY["content.site-feature-unsupported"].member, "site").guidance
    assert "select a content release that provides it with `siteops project pin` or `--source`" in unsupported
    assert "install the Site Ops engine that the content release names" in unsupported
    unknown = public_entry(REGISTRY["content.unknown-field"].member, "site").guidance
    assert "A field that a newer Site Ops engine added needs that engine. Otherwise, put operator metadata in " \
           "labels or properties." in unknown


def test_the_migration_guide_records_the_new_site_guidance():
    guide = (Path(__file__).parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8")
    changes = " ".join(guide.split("### Other changes in v1.0.0b8", 1)[1].split("\n## ", 1)[0].split())
    addendum = public_entry(REGISTRY["content.unknown-field"].member, "site").guidance
    first, second = ("A field that a newer Site Ops engine added needs that engine.",
                     "Otherwise, put operator metadata in labels or properties.")
    assert first in addendum and second in addendum
    assert f"`{first}`" in changes and f"`{second}`" in changes
    assert "(workspace-packages.md#build-workspaces-declared-by-a-release)" in changes
    packages = (Path(__file__).parents[1] / "docs" / "workspace-packages.md").read_text(encoding="utf-8")
    release = packages.split("\n## Build workspaces declared by a release\n", 1)[1].split("\n## ", 1)[0]
    assert "`content-interface/v1` when the workspace has a content interface" in " ".join(release.split())


def _cli(monkeypatch, *arguments) -> int:
    monkeypatch.setattr(sys, "argv", ["siteops", *arguments])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    return stopped.value.code


@pytest.mark.parametrize("feature", ["plantsecret.widget/v1", "plantsecret-later/v1"])
@pytest.mark.parametrize("marker", ["TF_BUILD", "GITHUB_ACTIONS"])
def test_published_refusal_carries_registry_text_only(root, monkeypatch, capsys, marker, feature):
    monkeypatch.delenv("SITEOPS_REDACT_OUTPUT", raising=False)
    monkeypatch.setenv(marker, "True")
    _write(root / "sites" / "FactoryBlue.yaml", _site(
        "FactoryBlue", requiredFeatures=[feature], parameters={"PlantSecret": True},
    ))
    assert _cli(monkeypatch, "-w", str(root), "validate", "manifests/smoke.yaml", "--output", "json") == 1
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    diagnostic = next(item for item in document["diagnostics"] if item["code"] == "content.site-feature-unsupported")
    entry = public_entry(REGISTRY["content.site-feature-unsupported"].member, "site")
    assert (diagnostic["summary"], diagnostic["guidance"]) == (entry.summary, entry.guidance)
    assert all(sentinel not in captured.out + captured.err for sentinel in (*SENTINELS, "plantsecret"))


@pytest.mark.parametrize("output", ["yaml", "json"])
def test_site_documents_carry_the_list_only_when_it_is_nonempty(root, monkeypatch, capsys, output):
    _write(root / "sites" / "plant-a.yaml", _site(requiredFeatures=[CONTENT_FEATURE]))
    _write(root / "sites" / "plant-b.yaml", _site("plant-b"))
    assert _cli(monkeypatch, "-w", str(root), "sites", "--output", output) == 0
    out = capsys.readouterr().out
    documents = json.loads(out) if output == "json" else list(yaml.safe_load_all(out))
    assert [list(document)[:5] for document in documents] == [
        ["apiVersion", "kind", "name", "requiredFeatures", "subscription"],
        ["apiVersion", "kind", "name", "subscription", "resourceGroup"],
    ]
    assert documents[0]["requiredFeatures"] == [CONTENT_FEATURE]


def test_plain_site_output_shows_the_list_and_its_files(root, monkeypatch, capsys):
    _write(root / "sites" / "base.yaml", _template(requiredFeatures=["base.one/v1"]))
    _write(root / "sites" / "plant-a.yaml", _site(inherits="base.yaml", requiredFeatures=[CONTENT_FEATURE]))
    assert _cli(monkeypatch, "-w", str(root), "sites", "plant-a", "--show-sources") == 0
    out = capsys.readouterr().out
    assert (
        "    requiredFeatures:  # sites/base.yaml, sites/plant-a.yaml\n"
        "      - base.one/v1\n"
        f"      - {CONTENT_FEATURE}\n"
        "    subscription:"
    ) in out
    assert _cli(monkeypatch, "-w", str(root), "sites", "plant-a") == 0
    assert f"    requiredFeatures:\n      - base.one/v1\n      - {CONTENT_FEATURE}\n" in capsys.readouterr().out


def test_a_saved_site_writes_the_list_only_when_it_is_nonempty():
    site = Site("plant-a", "sub", "rg", "eastus")
    assert "requiredFeatures" not in cli._site_for_file(site)
    marked = Site("plant-a", "sub", "rg", "eastus", required_features=(CONTENT_FEATURE,))
    assert list(cli._site_for_file(marked))[:5] == ["apiVersion", "kind", "name", "requiredFeatures", "subscription"]
