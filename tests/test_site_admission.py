"""Site admission: renamed settings, listed values, the feature ratchet and the admitted Site's handoff."""

import argparse
import copy
import itertools
import json
import logging
import re
import shutil
import sys
import threading
import tracemalloc
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from siteops import cli, site_admission, yamlio
from siteops import orchestrator as orchestrator_module
from siteops.content_interface import parse_content_interface
from siteops.diagnostics import (
    REGISTRY,
    SITE_PATH_NEAR_MISS,
    SITE_PATH_RENAMED,
    ContentError,
    public_entry,
    recording_warnings,
)
from siteops.executor import DeploymentResult
from siteops.guided_inputs import load_contract, load_direct_site
from siteops.models import Manifest, ParameterSource, Site, SiteLayer
from siteops.orchestrator import Orchestrator
from siteops.planning import DeploymentOperation, LiteralValue, PlanIntent, PlanStatus
from siteops.site_admission import admit_site, selection_labels

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "interface-workspace"
FEATURE = "example.widget-control/v1"
ALL, VAULT, OLD = "skipAllWidgetGrants", "skipVaultWidgetGrant", "skipWidgetGrant"
INTERFACE = parse_content_interface(
    yaml.safe_load((FIXTURE / "contracts" / "content-interface.yaml").read_text(encoding="utf-8"))
)
STILL = "The old name still works, and content from before the rename reads only it."
WHEN = "Once every pipeline that reads that file uses content with the new name"
ENGINE = "Site Ops v1.0.0b8 or later"


def _site(name="plant-a", **fields):
    return {
        "apiVersion": "siteops/v1", "kind": "Site", "name": name,
        "subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": f"rg-{name}",
        "location": "eastus", "labels": {"environment": "dev"}, **fields,
    }


def _write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def root(tmp_path):
    workspace = tmp_path / "workspace"
    shutil.copytree(FIXTURE, workspace)
    return workspace


def _validate(root, selector=None, **options):
    return Orchestrator(root).validate(root / "manifests" / "widget.yaml", selector, **options)


def _codes(result):
    return [diagnostic.code for diagnostic in result.diagnostics]


# The design's guarantees, each as a fixed case.
@pytest.mark.parametrize("parent,child,codes", [
    pytest.param({}, {ALL: True}, ["content.site-feature-undeclared"], id="new skip without the feature"),
    pytest.param({}, {ALL: True, "__features": [FEATURE]}, [], id="new skip with the feature"),
    pytest.param({}, {ALL: False}, [], id="neutral value without the feature"),
    pytest.param({OLD: True}, {VAULT: False}, ["content.site-feature-undeclared"], id="new name overrides old"),
    pytest.param({OLD: True}, {VAULT: True}, [], id="both names skip"),
    pytest.param({VAULT: True}, {OLD: True}, [], id="old name over a parent's new, same meaning"),
    pytest.param({VAULT: True}, {OLD: False}, [], id="old false over a parent's new"),
    pytest.param({VAULT: True}, {}, ["content.site-feature-undeclared"], id="parent's new skip"),
    pytest.param({OLD: 0}, {VAULT: False}, ["content.site-feature-undeclared"], id="new false over old zero"),
    pytest.param({}, {OLD: True}, [], id="old name only"),
    pytest.param({}, {OLD: None}, [], id="old name null"),
    pytest.param({}, {OLD: True, VAULT: True}, ["content.site-path-conflict"], id="both names in one file"),
    pytest.param({}, {OLD: False, VAULT: True}, ["content.site-path-conflict"], id="both names differ"),
])
def test_the_guarantees_hold(root, parent, child, codes):
    features = child.pop("__features", None)
    _write(root / "sites" / "fleet.yaml", {"apiVersion": "siteops/v1", "kind": "SiteTemplate", "parameters": parent})
    fields = {"inherits": "fleet.yaml", "parameters": child}
    if features:
        fields["requiredFeatures"] = features
    _write(root / "sites" / "plant-a.yaml", _site(**fields))
    assert _codes(_validate(root)) == codes


def test_an_override_names_the_file_with_the_old_name(root):
    _write(root / "sites" / "fleet.yaml", {"apiVersion": "siteops/v1", "kind": "SiteTemplate",
                                           "parameters": {OLD: True}})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", parameters={VAULT: False}))
    (diagnostic,) = _validate(root).diagnostics
    assert diagnostic.private_detail == (
        f"Site 'plant-a' sets parameters.{VAULT}, which overrides parameters.{OLD} from sites/fleet.yaml and needs "
        f"{FEATURE}. Add {FEATURE} to the Site's requiredFeatures, so content that cannot honor the setting "
        "refuses the Site."
    )


TEMPLATED = "{{ site.labels.roleSkip }}"


@pytest.mark.parametrize("name", [ALL, OLD], ids=["listed", "renamed"])
@pytest.mark.parametrize("layer", ["parent", "site", "overlay"])
def test_a_templated_parameter_name_is_refused_where_the_content_lists_settings(root, name, layer):
    """Deployment resolves the name to a listed or renamed setting that admission reads as written."""
    _write(root / "sites" / "fleet.yaml", {"apiVersion": "siteops/v1", "kind": "SiteTemplate"})
    _write(root / "sites" / "plant-a.yaml", _site(
        inherits="fleet.yaml", labels={"environment": "dev", "roleSkip": name},
    ))
    target = {"parent": "sites/fleet.yaml", "site": "sites/plant-a.yaml", "overlay": "sites.local/plant-a.yaml"}[layer]
    path = root / target
    document = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    document.setdefault("parameters", {})[TEMPLATED] = True
    _write(path, document)
    (diagnostic,) = _validate(root).diagnostics
    assert (diagnostic.code, diagnostic.source_path) == ("content.site-path-templated", path)
    assert diagnostic.private_detail == (
        f"{target} names the parameter '{TEMPLATED}' with a template, under parameters, where the content "
        "declares settings that validation checks before deployment. Write the name without a template, so "
        "validation can see which setting the Site sets."
    )
    summary = public_entry(REGISTRY["content.site-path-templated"].member, "site").summary
    assert summary == ("A Site uses a template in a parameter name, or in a value above a renamed setting, where "
                       "the content declares settings that validation checks.")


@pytest.mark.parametrize("parameters,codes", [
    pytest.param({"broker": {TEMPLATED: True}}, ["content.site-path-templated"], id="in the listed mapping"),
    pytest.param({"broker": {"sk{{ site.labels.roleSkip }}": True}}, ["content.site-path-templated"],
                 id="part of a name"),
    pytest.param({TEMPLATED: {"skip": True}}, ["content.site-path-templated"], id="above the listed mapping"),
    pytest.param({"siteRoles": {"{{ site.name }}": {"role": "primary"}}}, [], id="in another mapping"),
    pytest.param({"broker": {"other": {TEMPLATED: True}}}, [], id="below the listed mapping"),
])
def test_a_templated_parameter_name_is_refused_only_on_the_way_to_a_setting(root, parameters, codes):
    # Only a nested setting, so a mapping above it is checked for its own sake.
    _nested_only(root)
    _write(root / "sites" / "plant-a.yaml", _site(labels={"environment": "dev", "roleSkip": "skip"},
                                                  parameters=parameters, requiredFeatures=[FEATURE]))
    assert _codes(_validate(root)) == codes


def test_the_migration_guide_says_what_a_templated_role_skip_name_would_skip(root):
    guide = (ROOT / "docs" / "migrating.md").read_text(encoding="utf-8")
    section = " ".join(guide.split("### Templated parameter names", 1)[1].split("\n### ", 1)[0].split())
    secret_sync = ROOT / "workspaces" / "iot-operations" / "templates" / "secretsync" / "enable-secretsync.bicep"
    # The AIO templates still read the released name, so the skip itself still applies.
    assert "param skipRoleAssignments bool?" in secret_sync.read_text(encoding="utf-8")
    assert "though the AIO templates still apply it" in section and "would not apply" not in section
    # A message the guide quotes is in its lookup table, as the text the command prints.
    lookup = guide.split("## If you see this message", 1)[1].split("\n## ", 1)[0]
    (row,) = [line for line in lookup.splitlines() if "(#templated-parameter-names)" in line]
    _write(root / "sites" / "plant-a.yaml", _site(parameters={TEMPLATED: True}))
    (diagnostic,) = _validate(root).diagnostics
    assert "`with a template, under`" in row and "with a template, under" in diagnostic.private_detail
    assert f"`{diagnostic.code}`" in row and "| v1.0.0b8 |" in row


def _nested_only(root):
    _write(root / "contracts" / "content-interface.yaml", {
        "apiVersion": "siteops/v1", "kind": "ContentInterface",
        "features": [{"name": FEATURE, "sitePaths": {"parameters.broker.skip": False}}],
    })


def test_a_templated_name_that_a_later_file_clears_is_still_refused_in_its_own_file(root):
    """Each file is checked, as for a listed value, so a shared parent cannot carry the name to other Sites."""
    _nested_only(root)
    fleet = _write(root / "sites" / "fleet.yaml", {"apiVersion": "siteops/v1", "kind": "SiteTemplate",
                                                   "parameters": {"broker": {TEMPLATED: True}}})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", parameters={"broker": None}))
    (diagnostic,) = _validate(root).diagnostics
    assert (diagnostic.code, diagnostic.source_path) == ("content.site-path-templated", fleet)


@pytest.mark.parametrize("nested", [False, True], ids=["top level", "nested"])
@pytest.mark.parametrize("change", ["added", "removed"])
def test_a_templated_name_changed_after_loading_is_admitted_as_the_site_now_holds_it(root, nested, change):
    """Admission reads the values deployment will use, not the files the Site loaded from."""
    if nested:
        _nested_only(root)
    loaded = {"other": 1, **({TEMPLATED: True} if change == "removed" else {})}
    _write(root / "sites" / "plant-a.yaml", _site(
        labels={"environment": "dev", "roleSkip": "skip" if nested else ALL},
        parameters={"broker": loaded} if nested else loaded, requiredFeatures=[FEATURE],
    ))
    orchestrator = Orchestrator(root)
    site = orchestrator.load_site("plant-a")
    mapping = site.parameters["broker"] if nested else site.parameters
    if change == "added":
        mapping[TEMPLATED] = True
    else:
        del mapping[TEMPLATED]
    manifest = root / "manifests" / "widget.yaml"
    expected = ["content.site-path-templated"] if change == "added" else []
    assert _codes(orchestrator.validate(manifest, sites=[site])) == expected
    plan = _codes(orchestrator.build_plan(manifest, sites=[site]))
    assert ("content.site-path-templated" in plan, plan == []) == (change == "added", change == "removed")
    if change == "added":
        (diagnostic,) = orchestrator.validate(manifest, sites=[site]).diagnostics
        assert diagnostic.private_detail.startswith(f"Site 'plant-a' names the parameter '{TEMPLATED}' with a template")


@pytest.mark.parametrize("value,phrase", [
    (None, "to null. Remove it to inherit the value, or set true or false."),
    ("false", "to a string. It takes a boolean. Write true or false without quotes."),
    (0, "to a number. It takes a boolean. Write true or false without quotes."),
])
@pytest.mark.parametrize("layer", ["parent", "site", "overlay"])
def test_a_listed_setting_takes_its_neutral_type_in_every_file(root, value, phrase, layer):
    _write(root / "sites" / "fleet.yaml", {"apiVersion": "siteops/v1", "kind": "SiteTemplate", "parameters": {}})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", requiredFeatures=[FEATURE]))
    target = {"parent": "sites/fleet.yaml", "site": "sites/plant-a.yaml", "overlay": "sites.local/plant-a.yaml"}[layer]
    path = root / target
    document = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    document.setdefault("parameters", {})[ALL] = value
    _write(path, document)
    if layer != "overlay":
        _write(root / "sites.local" / "plant-a.yaml", {"parameters": {ALL: True}})
    (diagnostic,) = _validate(root).diagnostics
    assert (diagnostic.code, diagnostic.source_path) == ("content.invalid-type", path)
    assert diagnostic.private_detail == f"{target} sets parameters.{ALL} {phrase}"


@pytest.mark.parametrize("value", [None, "false", 0, "yes", [], {"a": 1}])
def test_a_renamed_setting_keeps_its_released_meaning_for_every_value(root, value):
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: value}))
    orchestrator = Orchestrator(root)
    assert _codes(orchestrator.validate(root / "manifests" / "widget.yaml")) == []
    admitted = orchestrator.admitted_site(orchestrator.load_site("plant-a"))
    assert admitted.parameters == {VAULT: value}


def test_an_unselected_site_neither_warns_nor_fails(root, caplog):
    _write(root / "sites" / "plant-a.yaml", _site())
    _write(root / "sites" / "plant-b.yaml", _site("plant-b", labels={"environment": "prod"},
                                                   parameters={OLD: True, VAULT: True}))
    _write(root / "sites" / "plant-c.yaml", _site("plant-c", labels={"environment": "prod"}, parameters={OLD: True}))
    with caplog.at_level(logging.WARNING, logger="siteops"):
        result = _validate(root, "environment=dev")
    assert _codes(result) == []
    assert "renamed" not in caplog.text


def _executor():
    class Executor:
        def __init__(self):
            self.deployments = []

        def bind_tool_paths(self, *, azure_cli=None, kubectl=None):
            pass

        def deploy_resource_group(self, **kwargs):
            self.deployments.append(kwargs)
            return DeploymentResult(success=True, step_name=kwargs["step_name"], site_name=kwargs["site_name"],
                                    deployment_name=kwargs["deployment_name"], outputs={})

        def close(self):
            pass

    return Executor()


def _parameters(plan, target=0):
    (operation,) = plan.targets[target].operations
    assert isinstance(operation.details, DeploymentOperation)
    return {
        entry.key.value: entry.value.value for entry in operation.details.parameters.entries
        if isinstance(entry.key, LiteralValue)
    }


@pytest.mark.usefixtures("deterministic_local_tools")
def test_each_selected_site_warns_once_on_validate_plan_and_deploy(root):
    for name in ("plant-a", "plant-b"):
        _write(root / "sites" / f"{name}.yaml", _site(name, parameters={OLD: True}))
    manifest = root / "manifests" / "widget.yaml"

    def occurrences(run):
        with recording_warnings() as recorder:
            run(Orchestrator(root, executor=executor))
        return [(document["code"], document.get("occurrences", 1)) for document in recorder.documents()]

    executor = _executor()
    assert occurrences(lambda orchestrator: orchestrator.validate(manifest)) == [(SITE_PATH_RENAMED, 2)]
    assert occurrences(
        lambda orchestrator: orchestrator.build_plan(manifest, intent=PlanIntent.DESCRIBE)
    ) == [(SITE_PATH_RENAMED, 2)]
    assert occurrences(lambda orchestrator: orchestrator.deploy(manifest)) == [(SITE_PATH_RENAMED, 2)]
    assert [sorted(deployment["parameters"]) for deployment in executor.deployments] == [[VAULT], [VAULT]]
    assert all(deployment["parameters"][VAULT] is True for deployment in executor.deployments)


@pytest.mark.usefixtures("deterministic_local_tools")
def test_the_admitted_plan_carries_only_the_new_name(root):
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: True, "widgetSize": 3}))
    result = Orchestrator(root).build_plan(root / "manifests" / "widget.yaml", intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert _parameters(result.plan) == {VAULT: True, "widgetSize": 3}


@pytest.mark.usefixtures("deterministic_local_tools")
def test_an_explicit_and_a_python_site_are_admitted_once(root, caplog):
    path = _write(root.parent / "direct.yaml", _site(parameters={OLD: True}))
    site = Site("python-site", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters={OLD: True})
    for candidate in (load_direct_site(path), site):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="siteops"):
            result = Orchestrator(root).build_plan(
                root / "manifests" / "widget.yaml", intent=PlanIntent.EXECUTABLE, sites=[candidate],
            )
        assert result.status is PlanStatus.PLANNED, result.diagnostics
        assert _parameters(result.plan) == {VAULT: True}
        warnings = [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()]
        origin = str(path) if candidate is not site else "Site 'python-site'"
        where = "that file" if candidate is not site else "that Site"
        assert warnings == [
            f"{origin} sets parameters.{OLD}, renamed parameters.{VAULT}. {STILL} Once every pipeline that reads "
            f"{where} uses content with the new name and Site Ops v1.0.0b8 or later, use the new name in {where}, "
            f"and add {FEATURE} to its requiredFeatures.",
        ]


@pytest.mark.usefixtures("deterministic_local_tools")
def test_references_to_a_renamed_setting_resolve_through_its_replacement(root):
    interface = yaml.safe_load((root / "contracts" / "content-interface.yaml").read_text(encoding="utf-8"))
    interface["features"][0]["sitePaths"].update({"properties.widget.mode": "standard", "labels.widgetTier": "basic"})
    interface["deprecatedSitePaths"] += [
        {"path": "properties.widget.legacyMode", "replacement": "properties.widget.mode"},
        {"path": "labels.tier", "replacement": "labels.widgetTier"},
    ]
    _write(root / "contracts" / "content-interface.yaml", interface)
    _write(root / "parameters" / "gold.yaml", {
        "widgetName": "{{ site.properties.widget.legacyMode }}-{{ site.labels.tier }}",
        ALL: f"{{{{ site.parameters.{OLD} }}}}",
    })
    manifest = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    manifest["steps"][0].update({
        "parameters": ["parameters/{{ site.labels.tier }}.yaml"],
        "when": "{{ site.labels.tier == 'gold' }}",
    })
    _write(root / "manifests" / "widget.yaml", manifest)
    _write(root / "sites" / "plant-a.yaml", _site(
        labels={"environment": "dev", "tier": "gold"}, properties={"widget": {"legacyMode": "premium"}},
        parameters={OLD: True},
    ))
    result = Orchestrator(root).build_plan(root / "manifests" / "widget.yaml", intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert _parameters(result.plan) == {"widgetName": "premium-gold", ALL: True, VAULT: True}


def _tiered(root, *extra):
    """Content that renames labels.tier to labels.widgetTier, with Sites that set each name."""
    _interface(root, {"labels.widgetTier": "basic"}, [("labels.tier", "labels.widgetTier")])
    _write(root / "sites" / "plant-a.yaml", _site("plant-a", labels={"environment": "dev", "tier": "gold"}))
    _write(root / "sites" / "plant-b.yaml", _site(
        "plant-b", labels={"environment": "dev", "widgetTier": "gold"}, requiredFeatures=[FEATURE],
    ))
    _write(root / "sites" / "plant-c.yaml", _site("plant-c", labels={"environment": "dev", "tier": "silver"}))
    for name, fields in extra:
        _write(root / "sites" / f"{name}.yaml", _site(name, **fields))
    return root / "manifests" / "widget.yaml"


def _selected(orchestrator, manifest, selector):
    return sorted(site.name for site in orchestrator.resolve_sites(orchestrator.load_manifest(manifest), selector))


@pytest.mark.parametrize("where", ["manifest", "cli"])
def test_a_selector_on_a_renamed_label_selects_the_sites_that_set_either_name(root, caplog, where):
    manifest = _tiered(root)
    selector = "widgetTier=gold"
    if where == "manifest":
        document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        document["selector"] = selector
        _write(manifest, document)
        selector = None
    orchestrator = Orchestrator(root)
    with caplog.at_level(logging.WARNING, logger="siteops"):
        assert _selected(orchestrator, manifest, selector) == ["plant-a", "plant-b"]
        result = orchestrator.build_plan(manifest, selector)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert sorted(target.name for target in result.plan.targets) == ["plant-a", "plant-b"]
    # Selection reads plant-c too, and only a targeted Site warns about the name it uses.
    assert [record.getMessage().split(" ")[0] for record in caplog.records if "renamed" in record.getMessage()] == [
        "sites/plant-a.yaml",
    ]
    if where == "cli":
        assert _selected(orchestrator, manifest, "name=plant-a,widgetTier=gold") == ["plant-a"]


def test_the_old_name_of_a_renamed_label_selects_the_sites_a_condition_reads_it_on(root):
    manifest = _tiered(root)
    orchestrator = Orchestrator(root)
    selected = _selected(orchestrator, manifest, "tier=gold")
    assert selected == ["plant-a"]
    for site in orchestrator.load_all_sites():
        admitted = orchestrator.admitted_site(site)
        assert orchestrator._evaluate_condition("{{ site.labels.tier == 'gold' }}", admitted) is (site.name in selected)


@pytest.mark.parametrize("built", [False, True], ids=["loaded", "built in Python"])
def test_an_admitted_site_is_selected_as_the_site_it_came_from(root, built):
    _tiered(root)
    orchestrator = Orchestrator(root)
    legacy = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                  labels={"environment": "dev", "tier": "gold"}) if built else orchestrator.load_site("plant-a")
    expected = orchestrator.selection_labels(legacy)
    assert expected == {"environment": "dev", "widgetTier": "gold", "tier": "gold"}
    admitted = orchestrator.admitted_site(legacy)
    moved = copy.deepcopy(admitted)
    moved.location = "westus"
    for site in (admitted, moved):
        assert Orchestrator(root).selection_labels(site) == expected
        assert orchestrator._selects(site, {"tier": ["gold"]})


def test_a_site_file_past_the_value_limit_fails_to_load_and_a_built_site_is_selected_by_its_labels(root):
    """A Site file past the limit fails to load, as any Site file that cannot be read does, so a selector run
    reports it with the incomplete target set. A Site built in Python past the limit is read by its labels as
    written, so it fails no selection, and validation refuses it once it is selected."""
    value = {"k": "v"}
    for _ in range(17):
        value = {"left": value, "right": value}
    manifest = _tiered(root, ("plant-x", {"labels": {"environment": "dev", "tier": "bronze"}, "properties": {"box": value}}))
    orchestrator = Orchestrator(root)
    assert _selected(orchestrator, manifest, "widgetTier=gold") == ["plant-a", "plant-b"]
    for selector in ("widgetTier=gold", "tier=bronze"):
        assert _codes(orchestrator.validate(manifest, selector)) == ["content.site-too-large", "plan.target-set-incomplete"]
    (root / "sites" / "plant-x.yaml").unlink()
    built = Site("plant-x", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                 labels={"environment": "dev", "tier": "bronze"}, properties={"box": value})
    orchestrator = Orchestrator(root)
    assert orchestrator.selection_labels(built) == {"environment": "dev", "tier": "bronze"}
    assert orchestrator._selects(built, {"tier": ["bronze"]})
    assert _codes(orchestrator.validate(manifest, sites=[built])) == ["content.site-too-large"]


def test_a_refused_site_that_sets_the_old_label_is_still_selected_and_refused(root):
    manifest = _tiered(root, ("plant-d", {"labels": {"environment": "dev", "tier": "gold"}, "parameters": {ALL: True}}))
    orchestrator = Orchestrator(root)
    assert _selected(orchestrator, manifest, "widgetTier=gold") == ["plant-a", "plant-b", "plant-d"]
    assert _codes(orchestrator.validate(manifest, "widgetTier=gold")) == ["content.site-feature-undeclared"]


def test_a_refused_site_is_selected_by_the_label_value_admission_gives_it(root):
    """Across a parent and a child, the last file that sets either name gives the value, whether or not admission
    refuses the Site."""
    _interface(root, {"labels.widgetTier": "basic"}, [("labels.tier", "labels.widgetTier")])
    template = {"apiVersion": "siteops/v1", "kind": "SiteTemplate"}
    _write(root / "sites" / "base-new.yaml", {**template, "labels": {"widgetTier": "silver"}})
    _write(root / "sites" / "base-old.yaml", {**template, "labels": {"tier": "gold"}})
    # The child's old name overrides its parent's new name, and an unrelated setting refuses the Site.
    _write(root / "sites" / "old-over-new.yaml", _site(
        "old-over-new", inherits="base-new.yaml", labels={"environment": "dev", "tier": "gold"},
        parameters={ALL: True},
    ))
    # The child's new name overrides its parent's old name without the feature, which refuses the Site.
    _write(root / "sites" / "new-over-old.yaml", _site(
        "new-over-old", inherits="base-old.yaml", labels={"environment": "dev", "widgetTier": "silver"},
    ))
    manifest = root / "manifests" / "widget.yaml"
    orchestrator = Orchestrator(root)
    for selector, selected in (
        ("widgetTier=gold", ["old-over-new"]), ("tier=gold", ["old-over-new"]),
        ("widgetTier=silver", ["new-over-old"]), ("tier=silver", ["new-over-old"]),
    ):
        assert _selected(orchestrator, manifest, selector) == selected, selector
        assert _codes(orchestrator.validate(manifest, selector)) == ["content.site-feature-undeclared"]


def test_the_no_match_diagnostic_lists_renamed_label_values_under_the_new_name(root):
    _tiered(root)
    detail = Orchestrator(root).explain_no_match("widgetTier=bronze")
    assert "Workspace `widgetTier` values: 'gold', 'silver'." in detail


@pytest.mark.parametrize("route", ["workspace", "project", "workspace and project"])
def test_sites_matches_labels_as_the_files_write_them_on_every_route(root, tmp_path, monkeypatch, capsys, route):
    """`siteops sites` inspects Site files without opening content, so its output always matches its selector."""
    _tiered(root)
    # An interface that cannot be read shows that `sites -l` never reads it.
    (root / "contracts" / "content-interface.yaml").write_text("kind: [", encoding="utf-8")
    project = tmp_path / "project"
    shutil.copytree(root / "sites", project / "sites")
    where = {
        "workspace": ["-w", str(root)], "project": ["--project", str(project)],
        "workspace and project": ["-w", str(root), "--project", str(project)],
    }[route]
    for selector, names in (("widgetTier=gold", ["plant-b"]), ("tier=gold", ["plant-a"]),
                            ("name=plant-b,widgetTier=gold", ["plant-b"]),
                            ("environment=dev", ["plant-a", "plant-b", "plant-c"])):
        assert _inputs(monkeypatch, *where, "sites", "-l", selector, "--output", "json") == 0, selector
        assert sorted(site["name"] for site in json.loads(capsys.readouterr().out)) == names, selector


def test_a_label_selector_reads_the_interface_even_with_no_sites(root):
    (root / "contracts" / "content-interface.yaml").write_text("kind: [", encoding="utf-8")
    orchestrator = Orchestrator(root)
    assert orchestrator.filter_sites({"name": ["plant-a"]}) == []
    with pytest.raises(ContentError):
        orchestrator.filter_sites({"environment": ["dev"]})


def test_an_explicit_site_meets_a_label_requirement_under_the_renamed_name(root, tmp_path, monkeypatch, capsys):
    manifest = _tiered(root)
    site_file = _write(tmp_path / "plant.yaml", _site("plant-x", labels={"environment": "dev", "tier": "gold"}))
    plan = ["-w", str(root), "plan", "manifests/widget.yaml", "--describe", "--site-file", str(site_file)]
    assert _inputs(monkeypatch, *plan, "-l", "widgetTier=gold") == 0
    assert _inputs(monkeypatch, *plan, "-l", "widgetTier=silver") == 1
    assert "does not match -l widgetTier=silver (its widgetTier label is gold)" in capsys.readouterr().out
    contract_path = manifest.with_name("widget.inputs.yaml")
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    contract["inputs"].append({"name": "tier", "type": "string", "description": "Tier.", "sitePath": "labels.tier"})
    _write(contract_path, contract)
    typed = ["-w", str(root), "plan", "manifests/widget.yaml", "--describe", *ANSWERS, "--input", "tier=gold"]
    assert _inputs(monkeypatch, *typed, "-l", "widgetTier=gold") == 0


@pytest.mark.parametrize("labels,pending", [({"tier": "gold"}, frozenset()), ({}, frozenset({"tier"}))],
                         ids=["answered", "read"])
def test_answers_that_read_a_resource_meet_a_renamed_label_requirement_before_the_read(root, monkeypatch, labels,
                                                                                      pending):
    class Reader:
        identity = SimpleNamespace(name="fake", version="1")

    _tiered(root)
    contract = MagicMock()
    contract.known_identity.return_value = ("plant-a", labels, pending)
    contract.resource_fields.return_value = []
    contract.build_site.return_value = Site(
        "plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"tier": "gold"},
    )
    monkeypatch.setattr(cli, "new_arm_reader", Reader)
    arguments = argparse.Namespace(command="plan", input_file=None, input_values=["x=y"], read_resources=False)
    site, _ = cli._resolve_typed_site(
        contract, arguments, manifest_path=root / "manifests" / "widget.yaml", orchestrator=Orchestrator(root),
        requirement={"widgetTier": ["gold"]},
    )
    assert site.labels == {"tier": "gold"}


def test_composition_origins_compare_the_admitted_site_with_the_admitted_site(root):
    _write(root / "parameters" / "sets" / "one.yaml", {"widgetSize": 2})
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: True}, properties={"sets": ["one"]}))
    orchestrator = Orchestrator(root)
    site = orchestrator.admitted_site(orchestrator.load_site("plant-a"))
    manifest = Manifest(name="widget", description="", sites=["plant-a"], steps=[], parameters=[
        ParameterSource("parameters/sets/{{ item }}.yaml", "{{ site.properties.sets }}", ("sets",)),
    ])
    assert orchestrator._composition_source_origins(manifest, site) == {
        Path("parameters/sets/one.yaml"): "sites/plant-a.yaml",
    }


def test_composition_origins_log_no_second_warning_for_a_site_read_from_its_file(root, caplog):
    _write(root / "parameters" / "sets" / "one.yaml", {"widgetSize": 2})
    path = _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: True}, properties={"sets": ["one"]}))
    orchestrator = Orchestrator(root)
    manifest = Manifest(name="widget", description="", sites=["plant-a"], steps=[], parameters=[
        ParameterSource("parameters/sets/{{ item }}.yaml", "{{ site.properties.sets }}", ("sets",)),
    ])
    with caplog.at_level(logging.WARNING, logger="siteops"):
        site = orchestrator.admitted_site(load_direct_site(path))
        assert orchestrator._composition_source_origins(manifest, site) == {
            Path("parameters/sets/one.yaml"): "sites/plant-a.yaml",
        }
    assert len([record for record in caplog.records if "renamed" in record.getMessage()]) == 1


def _inputs(monkeypatch, *arguments):
    monkeypatch.setattr(sys, "argv", ["siteops", *arguments])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    return stopped.value.code


ANSWERS = ["--input", "siteName=plant-a", "--input", "subscription=00000000-0000-0000-0000-000000000001",
           "--input", "resourceGroup=rg-plant-a", "--input", "location=eastus"]


@pytest.mark.parametrize("answers,saved", [
    pytest.param([], {}, id="no skip"),
    pytest.param([f"{ALL}=false"], {"parameters": {ALL: False}}, id="neutral skip"),
    pytest.param([f"{ALL}=true"], {"requiredFeatures": [FEATURE], "parameters": {ALL: True}}, id="new skip"),
    pytest.param([f"{OLD}=true"], {"requiredFeatures": [FEATURE], "parameters": {VAULT: True}}, id="old name"),
])
def test_a_saved_site_carries_the_admitted_names_and_the_features_it_needs(root, tmp_path, monkeypatch, capsys,
                                                                           answers, saved):
    destination = tmp_path / "saved.yaml"
    inline = [token for answer in answers for token in ("--input", answer)]
    assert _inputs(monkeypatch, "-w", str(root), "inputs", "manifests/widget.yaml", *ANSWERS, *inline,
                   "--save-site", str(destination)) == 0
    document = yaml.safe_load(destination.read_text(encoding="utf-8"))
    expected = {"apiVersion": "siteops/v1", "kind": "Site", "name": "plant-a",
                **({"requiredFeatures": saved["requiredFeatures"]} if "requiredFeatures" in saved else {}),
                "subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": "rg-plant-a",
                "location": "eastus", "labels": {"environment": "dev"},
                **({"parameters": saved["parameters"]} if "parameters" in saved else {})}
    assert document == expected and list(document) == list(expected)
    assert _inputs(monkeypatch, "-w", str(root), "validate", "manifests/widget.yaml", "--site-file", str(destination)) == 0
    capsys.readouterr()
    assert _inputs(monkeypatch, "-w", str(root), "inputs", "manifests/widget.yaml", *ANSWERS, *inline,
                   "--output", "json") == 0
    preview = json.loads(capsys.readouterr().out)["resolution"]["site"]
    assert preview.get("requiredFeatures") == saved.get("requiredFeatures")
    assert preview.get("parameters", {}) == saved.get("parameters", {})


def test_guided_answers_gain_the_feature_through_the_orchestrator(root):
    contract = load_contract(root / "manifests" / "widget.yaml")
    site = contract.resolve(inline=[*(value for value in ANSWERS if value != "--input"), f"{ALL}=true"])
    orchestrator = Orchestrator(root)
    assert _codes(orchestrator.validate(root / "manifests" / "widget.yaml", sites=[site])) == [
        "content.site-feature-undeclared",
    ]
    declared = orchestrator.declare_needed_features(site)
    assert declared.required_features == (FEATURE,)
    assert _codes(orchestrator.validate(root / "manifests" / "widget.yaml", sites=[declared])) == []
    assert orchestrator.declare_needed_features(declared) is declared


@pytest.mark.parametrize("marker", ["TF_BUILD", "GITHUB_ACTIONS"])
@pytest.mark.parametrize("case", ["conflict", "undeclared", "invalid", "renamed", "templated"])
def test_published_admission_output_carries_registry_text_only(root, monkeypatch, capsys, caplog, marker, case):
    monkeypatch.delenv("SITEOPS_REDACT_OUTPUT", raising=False)
    monkeypatch.setenv(marker, "True")
    parameters = {"conflict": {OLD: True, VAULT: True}, "undeclared": {ALL: True}, "invalid": {ALL: "FactoryBlue"},
                  "renamed": {OLD: True}, "templated": {"{{ site.labels.PlantSecret }}": True}}[case]
    _write(root / "sites" / "FactoryBlue.yaml", _site("FactoryBlue", parameters={**parameters, "PlantSecret": 1}))
    with caplog.at_level(logging.INFO, logger="siteops"):
        code = _inputs(monkeypatch, "-w", str(root), "validate", "manifests/widget.yaml", "--output", "json")
    captured = capsys.readouterr()
    published = captured.out + captured.err + caplog.text
    assert all(sentinel not in published for sentinel in ("FactoryBlue", "PlantSecret"))
    document = json.loads(captured.out)
    expected = {"conflict": "content.site-path-conflict", "undeclared": "content.site-feature-undeclared",
                "invalid": "content.invalid-type", "renamed": SITE_PATH_RENAMED,
                "templated": "content.site-path-templated"}[case]
    (record,) = [item for item in document["diagnostics"] if item["code"] == expected]
    entry = public_entry(REGISTRY[expected].member, "site")
    assert (record["summary"], record["guidance"]) == (entry.summary, entry.guidance)
    assert code == (0 if case == "renamed" else 1)
    assert (record["severity"] == "warning") is (case == "renamed")


REDACTED_RENAMED = ("A Site uses a setting name that the selected content renamed. The old name still works, and "
                    "content from before the rename reads only it. Once every pipeline that reads the Site uses "
                    "content with the new name, and Site Ops v1.0.0b8 or later when local output names a feature, "
                    "use the new name, and run `siteops validate` locally without redaction to see the file and any "
                    "feature to add.")


def test_a_redacted_renamed_warning_says_what_to_do_next(root, monkeypatch, caplog):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    _write(root / "sites" / "FactoryBlue.yaml", _site("FactoryBlue", parameters={OLD: True}))
    with caplog.at_level(logging.WARNING, logger="siteops"):
        assert _inputs(monkeypatch, "-w", str(root), "validate", "manifests/widget.yaml") == 0
    assert [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()] == [
        REDACTED_RENAMED]
    assert "FactoryBlue" not in caplog.text


@pytest.mark.parametrize("code,command", [(SITE_PATH_RENAMED, "validate"), (SITE_PATH_NEAR_MISS, "plan")])
def test_each_site_setting_warning_repeats_the_run_with_its_selection(code, command):
    """The AIO Manifests select environment=dev by default, so a command without the run's options would
    check other Sites and show no warning."""
    guidance = public_entry(REGISTRY[code].member, "site").guidance
    assert f"Run `siteops {command} <manifest>` locally to see the Site" in guidance
    assert "Keep the options that chose the content and Sites:" in guidance and "-w <workspace>" not in guidance


# The ratchet against an independent oracle: every stack of up to three files,
# each leaving out, enabling or disabling the new global skip, the new vault
# skip and the vault skip's released name.
_STATES = (None, True, False)


def _stacks():
    for depth in (1, 2, 3):
        yield from itertools.product(itertools.product(_STATES, repeat=3), repeat=depth)


def _grants(stack, *, new_content):
    """Which grants each content creates. Older content reads only the released name."""
    global_skip = vault_new = vault_old = None
    for skip_all, vault, old in stack:
        if skip_all is not None:
            global_skip = skip_all
        for value in (vault, old):
            if value is not None:
                vault_new = value
        if old is not None:
            vault_old = old
    if not new_content:
        return {"storage": True, "vault": not vault_old}
    return {"storage": not global_skip, "vault": not (global_skip or vault_new)}


@pytest.mark.parametrize("listed", [False, True])
def test_the_ratchet_demands_the_feature_exactly_when_older_content_differs(listed):
    checked = conflicts = 0
    for stack in _stacks():
        layers = []
        merged: dict = {}
        for index, (skip_all, vault, old) in enumerate(stack):
            parameters = {
                key: value for key, value in ((ALL, skip_all), (VAULT, vault), (OLD, old)) if value is not None
            }
            layers.append(SiteLayer(f"file{index}", {"parameters": parameters}))
            merged.update(parameters)
        site = Site("plant", "sub", "rg", "eastus", parameters=copy.deepcopy(merged),
                    required_features=(FEATURE,) if listed else (), _layers=tuple(layers))
        admission = admit_site(site, INTERFACE, INTERFACE.feature_names)
        codes = {diagnostic.code for diagnostic in admission.diagnostics}
        if any(vault is not None and old is not None for _, vault, old in stack):
            assert codes == {"content.site-path-conflict"}, stack
            conflicts += 1
            continue
        differs = _grants(stack, new_content=True) != _grants(stack, new_content=False)
        assert codes == ({"content.site-feature-undeclared"} if differs and not listed else set()), stack
        assert (admission.needed == (FEATURE,)) is (differs and not listed), stack
        if admission.site is not None:
            assert OLD not in admission.site.parameters, stack
            vaults = [value for _, vault, old in stack for value in (vault, old) if value is not None]
            assert admission.site.parameters.get(VAULT) == (vaults[-1] if vaults else None), stack
        checked += 1
    assert (checked, conflicts) == (15 + 15**2 + 15**3, 27 + 27**2 + 27**3 - checked)


def test_a_site_whose_values_changed_after_loading_is_read_as_one_layer(root):
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: True}))
    orchestrator = Orchestrator(root)
    loaded = orchestrator.load_site("plant-a")
    changed = copy.copy(loaded)
    changed.parameters = {VAULT: True, OLD: True}
    admission = admit_site(changed, INTERFACE, INTERFACE.feature_names)
    assert [(item.code, item.private_detail.split(" sets")[0]) for item in admission.diagnostics] == [
        ("content.site-path-conflict", "Site 'plant-a'"),
    ]


BOX_OLD, BOX_NEW = "properties.oldBox.val", "properties.newBox.val"


def _interface(root, listed=None, renamed=()):
    """Add listed and renamed settings to the workspace's interface, and return the parsed interface."""
    path = root / "contracts" / "content-interface.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["features"][0]["sitePaths"].update(listed or {})
    document["deprecatedSitePaths"] += [{"path": old, "replacement": new} for old, new in renamed]
    _write(path, document)
    return parse_content_interface(document)


def _fleet(root, **fields):
    return _write(root / "sites" / "fleet.yaml", {"apiVersion": "siteops/v1", "kind": "SiteTemplate", **fields})


@pytest.mark.parametrize("container", ["parameters", "properties"])
@pytest.mark.parametrize("box,codes", [
    pytest.param("{{ site.labels.box }}", ["content.site-path-templated"], id="template"),
    pytest.param("plain", [], id="text"),
    pytest.param({"val": "custom"}, [], id="mapping"),
])
def test_a_template_above_a_nested_renamed_setting_is_refused(root, container, box, codes):
    """Deployment resolves the template, so the rename could not carry the setting under it to its new name."""
    _interface(root, {f"{container}.newBox.val": "standard"},
               [(f"{container}.oldBox.val", f"{container}.newBox.val")])
    site = _write(root / "sites" / "plant-a.yaml", _site(
        labels={"environment": "dev", "box": "x"}, requiredFeatures=[FEATURE], **{container: {"oldBox": box}},
    ))
    diagnostics = _validate(root).diagnostics
    assert [(item.code, item.source_path) for item in diagnostics] == [(code, site) for code in codes]
    if codes:
        assert diagnostics[0].private_detail == (
            f"sites/plant-a.yaml sets {container}.oldBox with a template, above {container}.oldBox.val, which the "
            f"content renamed {container}.newBox.val. Write it as a mapping without a template, so validation can "
            "carry the setting to its new name."
        )


def _admitted(root, name="plant-a"):
    orchestrator = Orchestrator(root)
    return orchestrator.admitted_site(orchestrator.load_site(name))


@pytest.mark.parametrize("vault,codes", [(True, []), (False, ["content.site-feature-undeclared"])])
def test_a_file_that_clears_a_mapping_clears_the_listed_settings_under_it(root, vault, codes):
    _interface(root, {"properties.widget.mode": "standard"})
    _fleet(root, properties={"widget": {"mode": "pro"}}, parameters={OLD: True})
    _write(root / "sites" / "plant-a.yaml", _site(
        inherits="fleet.yaml", properties={"widget": None}, parameters={VAULT: vault},
    ))
    result = _validate(root)
    assert _codes(result) == codes
    if codes:
        assert f"overrides parameters.{OLD} from sites/fleet.yaml" in result.diagnostics[0].private_detail
        return
    admitted = _admitted(root)
    assert (admitted.parameters, admitted.properties) == ({VAULT: True}, {"widget": None})


def test_each_file_is_checked_even_when_a_later_file_clears_its_mapping(root):
    _interface(root, {"properties.widget.mode": "standard"})
    fleet = _fleet(root, properties={"widget": {"mode": "pro"}}, parameters={ALL: None})
    _write(root / "sites" / "plant-a.yaml", _site(
        inherits="fleet.yaml", requiredFeatures=[FEATURE], properties={"widget": None}, parameters={ALL: True},
    ))
    assert [(item.code, item.source_path, item.private_detail) for item in _validate(root).diagnostics] == [(
        "content.invalid-type", fleet,
        f"sites/fleet.yaml sets parameters.{ALL} to null. Remove it to inherit the value, or set true or false.",
    )]


@pytest.mark.parametrize("features", [[], [FEATURE]])
def test_a_value_in_place_of_a_mapping_above_a_listed_setting_is_refused(root, features):
    _interface(root, {BOX_NEW: "a"}, [(BOX_OLD, BOX_NEW)])
    _fleet(root, properties={"oldBox": {"val": "custom"}})
    site = _write(root / "sites" / "plant-a.yaml", _site(
        inherits="fleet.yaml", properties={"newBox": "scalar"}, **({"requiredFeatures": features} if features else {}),
    ))
    assert [(item.code, item.source_path, item.private_detail) for item in _validate(root).diagnostics] == [(
        "content.invalid-type", site,
        f"sites/plant-a.yaml sets properties.newBox to a string. It contains {BOX_NEW}, so it takes a mapping.",
    )]


def test_one_value_above_several_listed_settings_is_refused_once(root):
    _interface(root, {"properties.widget.mode": "standard", "properties.widget.size": 1})
    _write(root / "sites" / "plant-a.yaml", _site(properties={"widget": [1]}))
    assert [item.private_detail for item in _validate(root).diagnostics] == [
        "sites/plant-a.yaml sets properties.widget to a list. It contains properties.widget.mode, so it takes a "
        "mapping.",
    ]


def test_a_nested_setting_is_checked_in_the_file_that_sets_it(root):
    _interface(root, {"properties.widget.mode": "standard", "properties.widget.size": 1})
    fleet = _fleet(root, properties={"widget": {"mode": 5}})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", properties={"widget": {"size": 2}}))
    assert [(item.source_path, item.private_detail) for item in _validate(root).diagnostics] == [
        (fleet, "sites/fleet.yaml sets properties.widget.mode to a number. It takes a string. Quote the value."),
    ]


@pytest.mark.parametrize("cleared,parent,restored,detail", [
    pytest.param("spec", {"spec": {"properties": {"widget": {"mode": 5}}}}, None,
                 "properties.widget.mode to a number", id="spec"),
    pytest.param("metadata", {"metadata": {"labels": {"widgetTier": 7}}}, {"metadata": {"labels": {"environment": "dev"}}},
                 "labels.widgetTier to a number", id="metadata"),
])
def test_an_overlay_that_clears_spec_or_metadata_hides_no_parent_value(root, cleared, parent, restored, detail):
    """An overlay that sets `spec` or `metadata` to null clears what earlier files set under it, and a later
    overlay restores it. The parent's value no longer reaches the Site, and its file is still checked."""
    _interface(root, {"properties.widget.mode": "standard", "labels.widgetTier": "basic"})
    spec = {"subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": "rg-plant-a", "location": "eastus"}
    fleet = _write(root / "sites" / "fleet.yaml", {"apiVersion": "siteops/v1", "kind": "SiteTemplate", **parent})
    _write(root / "sites" / "plant-a.yaml", {
        "apiVersion": "siteops/v1", "kind": "Site", "metadata": {"name": "plant-a", "labels": {"environment": "dev"}},
        "inherits": "fleet.yaml", "spec": spec,
    })
    _write(root / "extra" / "plant-a.yaml", {cleared: None})
    _write(root / "sites.local" / "plant-a.yaml", restored or {"spec": spec})
    orchestrator = Orchestrator(root, extra_trusted_sites_dirs=[root / "extra"])
    loaded = orchestrator.load_site("plant-a")
    assert (loaded.properties, loaded.labels) == ({}, {"environment": "dev"})
    assert [(item.code, item.source_path, item.private_detail) for item in
            orchestrator.validate(root / "manifests" / "widget.yaml").diagnostics] == [(
        "content.invalid-type", fleet, f"sites/fleet.yaml sets {detail}. It takes a string. Quote the value.",
    )]


def test_a_cleared_mapping_does_not_bring_back_an_old_name(root, caplog):
    _interface(root, {BOX_NEW: "a"}, [(BOX_OLD, BOX_NEW)])
    _fleet(root, properties={"oldBox": {"val": "custom"}})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", properties={"oldBox": None}))
    with caplog.at_level(logging.WARNING, logger="siteops"):
        assert _codes(_validate(root)) == []
        assert _admitted(root).properties == {"oldBox": None}
    assert "renamed" not in caplog.text


def test_a_null_above_the_new_name_keeps_the_renamed_value(root):
    _interface(root, {BOX_NEW: "a"}, [(BOX_OLD, BOX_NEW)])
    _fleet(root, properties={"oldBox": {"val": "custom"}})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", properties={"newBox": None}))
    assert _codes(_validate(root)) == []
    assert _admitted(root).properties == {"oldBox": {}, "newBox": {"val": "custom"}}


def test_a_mapping_under_an_old_name_keeps_what_every_file_merged(root):
    _fleet(root, parameters={OLD: {"a": 1}})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", parameters={OLD: {"b": 2}}))
    assert _admitted(root).parameters == {VAULT: {"a": 1, "b": 2}}


def test_a_caller_change_above_a_listed_setting_reads_the_site_as_one_layer(root):
    interface = _interface(root, {BOX_NEW: "a"}, [(BOX_OLD, BOX_NEW)])
    _write(root / "sites" / "plant-a.yaml", _site(properties={"oldBox": {"val": "custom"}}))
    changed = copy.copy(Orchestrator(root).load_site("plant-a"))
    changed.properties = {"oldBox": {"val": "custom"}, "newBox": "scalar"}
    admission = admit_site(changed, interface, interface.feature_names)
    assert [item.private_detail for item in admission.diagnostics] == [
        f"Site 'plant-a' sets properties.newBox to a string. It contains {BOX_NEW}, so it takes a mapping.",
    ]


def test_the_renamed_warning_names_every_file_with_the_old_name(root, caplog):
    _fleet(root, parameters={OLD: True})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", parameters={OLD: True}))
    _write(root / "sites.local" / "plant-a.yaml", {"parameters": {OLD: False}})
    with caplog.at_level(logging.WARNING, logger="siteops"):
        assert _codes(_validate(root)) == []
    assert [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()] == [
        f"sites/fleet.yaml, sites/plant-a.yaml and sites.local/plant-a.yaml set parameters.{OLD}, renamed "
        f"parameters.{VAULT}. {STILL} Once every pipeline that reads those files uses content with the new name, "
        "use the new name in those files.",
    ]


@pytest.mark.parametrize("value,features,advice", [
    (True, [], f"{WHEN} and {ENGINE}, use the new name in that file, and add {FEATURE} to its requiredFeatures."),
    (True, [FEATURE], f"{WHEN}, use the new name in that file."),
    (False, [], f"{WHEN}, use the new name in that file."),
    (None, [], f"The new name takes true or false. {WHEN} and {ENGINE}, set true or false under the new name in "
               f"that file, adding {FEATURE} to its requiredFeatures for any value but false, or remove the setting."),
    ("yes", [FEATURE], f"The new name takes true or false. {WHEN}, set true or false under the new name in that "
                       "file, or remove the setting."),
])
def test_the_renamed_warning_says_what_renaming_the_value_takes(root, caplog, value, features, advice):
    """Following the advice gives a Site that validation admits, as the old one was."""
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: value}, **(
        {"requiredFeatures": features} if features else {})))
    with caplog.at_level(logging.WARNING, logger="siteops"):
        assert _codes(_validate(root)) == []
    assert [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()] == [
        f"sites/plant-a.yaml sets parameters.{OLD}, renamed parameters.{VAULT}. {STILL} {advice}",
    ]
    if value is True:
        # Either way the renamed Site lists the feature: the advice adds it, or the Site already did.
        _write(root / "sites" / "plant-a.yaml", _site(parameters={VAULT: True}, requiredFeatures=[FEATURE]))
        assert _codes(_validate(root)) == []


@pytest.mark.parametrize("tier,advice", [
    ("gold", f"{WHEN} and {ENGINE}, use the new name in selectors, then in that file, and add {FEATURE} to its "
             "requiredFeatures."),
    ("basic", f"{WHEN}, use the new name in selectors, then in that file."),
])
def test_the_renamed_label_warning_says_to_rename_it_in_selectors_first(root, caplog, tier, advice):
    """A selector on the old name stops selecting a Site once its file uses the new name."""
    manifest = _tiered(root)
    _write(root / "sites" / "plant-a.yaml", _site("plant-a", labels={"environment": "dev", "tier": tier}))
    with caplog.at_level(logging.WARNING, logger="siteops"):
        Orchestrator(root).validate(manifest, "name=plant-a")
    assert [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()] == [
        f"sites/plant-a.yaml sets labels.tier, renamed labels.widgetTier. {STILL} {advice}",
    ]


@pytest.mark.parametrize("path,value,phrase", [
    ("mode", 5, "to a number. It takes a string. Quote the value."),
    ("size", "big", "to a string. It takes a whole number. Write a whole number without quotes."),
    ("size", True, "to a boolean. It takes a whole number. Write a whole number without quotes."),
    ("size", 1.5, "to a number. It takes a whole number. Write a whole number without quotes."),
])
def test_a_listed_setting_names_the_type_its_neutral_value_takes(root, path, value, phrase):
    _interface(root, {"properties.widget.mode": "standard", "properties.widget.size": 1})
    _write(root / "sites" / "plant-a.yaml", _site(properties={"widget": {path: value}}))
    assert [item.private_detail for item in _validate(root).diagnostics] == [
        f"sites/plant-a.yaml sets properties.widget.{path} {phrase}",
    ]


def test_concurrent_callers_log_a_renamed_setting_once(root, monkeypatch, caplog):
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: True}))
    orchestrator = Orchestrator(root)
    site = orchestrator.load_site("plant-a")
    others = []
    original = orchestrator_module.admit_site

    def admit_while_another_caller_admits(*arguments):
        if not others:
            others.append(threading.Thread(target=orchestrator.admitted_site, args=(site,)))
            others[0].start()
            # Either the other caller finishes first, or it waits for this one.
            others[0].join(0.2)
        return original(*arguments)

    monkeypatch.setattr(orchestrator_module, "admit_site", admit_while_another_caller_admits)
    with caplog.at_level(logging.WARNING, logger="siteops"):
        assert orchestrator.admitted_site(site).parameters == {VAULT: True}
        others[0].join()
    assert len([record for record in caplog.records if "renamed" in record.getMessage()]) == 1


def _cached_site(renamed):
    """A Site whose admission renames a setting, or leaves the Site as it is."""
    return Site(
        "plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"},
        parameters={OLD: True} if renamed else {ALL: True}, properties={"widget": {"mode": "standard", "items": ["one"]}},
        required_features=() if renamed else (FEATURE,),
    )


def _admitted_state(renamed):
    return (
        "eastus", {"environment": "dev"}, {VAULT: True} if renamed else {ALL: True},
        {"widget": {"mode": "standard", "items": ["one"]}},
    )


def _state(site):
    return site.location, site.labels, site.parameters, site.properties


def _change(site):
    """Write to an attribute, a top level mapping, a nested mapping and a nested list of a Site."""
    site.location = "westus"
    site.labels["environment"] = "prod"
    for key in site.parameters:
        site.parameters[key] = False
    site.properties["widget"]["mode"] = "changed"
    site.properties["widget"]["items"].append("extra")


@pytest.mark.parametrize("renamed", [True, False], ids=["renamed", "unchanged"])
def test_a_caller_that_changes_an_admitted_site_changes_no_later_admission(root, renamed):
    orchestrator = Orchestrator(root)
    site = _cached_site(renamed)
    # The first admission misses the cache and the second hits it.
    for _ in range(2):
        _change(orchestrator.admitted_site(site))
    admitted = orchestrator.admitted_site(site)
    # An admitted Site shares the cache entry of the Site it came from.
    _change(orchestrator.admitted_site(admitted))
    for later in (site, _cached_site(renamed), admitted):
        assert _state(orchestrator.admitted_site(later)) == _admitted_state(renamed)
    assert _state(site) == _state(_cached_site(renamed))


@pytest.mark.parametrize("renamed", [True, False], ids=["renamed", "unchanged"])
def test_a_caller_that_changes_its_site_after_admission_changes_no_later_admission(root, renamed):
    orchestrator = Orchestrator(root)
    site = _cached_site(renamed)
    orchestrator.admitted_site(site)
    _change(site)
    assert _state(orchestrator.admitted_site(_cached_site(renamed))) == _admitted_state(renamed)
    assert _state(orchestrator.admitted_site(site)) == (
        "westus", {"environment": "prod"}, {VAULT: False} if renamed else {ALL: False},
        {"widget": {"mode": "changed", "items": ["one", "extra"]}},
    )


@pytest.mark.parametrize("pause", ["_site_state_digest", "admit_site"], ids=["before the key", "before admission"])
def test_a_change_while_a_site_is_admitted_reaches_no_other_callers_outcome(root, monkeypatch, pause):
    orchestrator = Orchestrator(root)
    original = getattr(orchestrator_module, pause)
    reached, edited = threading.Event(), threading.Event()

    def paused(*arguments):
        if not reached.is_set():
            reached.set()
            assert edited.wait(10)
        return original(*arguments)

    def plant(value):
        return Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters={OLD: value})

    monkeypatch.setattr(orchestrator_module, pause, paused)
    site, results = plant(True), []
    admitting = threading.Thread(target=lambda: results.append(orchestrator.admitted_site(site).parameters))
    admitting.start()
    assert reached.wait(10)
    # Another thread of the caller changes the Site while the admission runs.
    site.parameters[OLD] = False
    edited.set()
    admitting.join(10)
    for value in (True, False):
        assert orchestrator.admitted_site(plant(value)).parameters == {VAULT: value}
    # The caller gets the Site as it was when the call began.
    assert results == [{VAULT: True}]


@pytest.mark.usefixtures("deterministic_local_tools")
def test_a_plan_uses_the_site_it_validated_when_the_caller_changes_it_meanwhile(root, monkeypatch):
    orchestrator = Orchestrator(root)
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                labels={"environment": "dev", "roleSkip": ALL})
    validate = orchestrator.validate

    def validate_then_change(*arguments, **options):
        result = validate(*arguments, **options)
        # Another thread of the caller adds a skip that validation never saw.
        site.parameters[TEMPLATED] = True
        return result

    monkeypatch.setattr(orchestrator, "validate", validate_then_change)
    result = orchestrator.build_plan(root / "manifests" / "widget.yaml", sites=[site], intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert ALL not in _parameters(result.plan)


def _legacy(root, case):
    """Write the files of a Site that uses a renamed setting, and return a function that loads it afresh."""
    if case == "built in Python":
        return lambda: Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                            labels={"environment": "dev"}, parameters={OLD: True})
    fields = {"parameters": {OLD: True}}
    if case == "any old value":
        fields = {"parameters": {OLD: "yes"}, "requiredFeatures": [FEATURE]}
    elif case in ("nested", "null above the new name", "empty mapping above the new name"):
        _interface(root, {BOX_NEW: "a"}, [(BOX_OLD, BOX_NEW)])
        fields = {"properties": {"oldBox": {"val": "custom"}}}
        if case == "null above the new name":
            _fleet(root, **fields)
            fields = {"inherits": "fleet.yaml", "properties": {"newBox": None}}
        elif case == "empty mapping above the new name":
            fields["properties"]["newBox"] = {}
    elif case == "label":
        _interface(root, {"labels.widgetTier": "basic"}, [("labels.tier", "labels.widgetTier")])
        fields = {"labels": {"environment": "dev", "tier": "gold"}}
    elif case in ("new name over old", "old name over new"):
        parent, child = (OLD, VAULT) if case == "new name over old" else (VAULT, OLD)
        _fleet(root, parameters={parent: True})
        fields = {"inherits": "fleet.yaml", "parameters": {child: case == "new name over old"}}
    _write(root / "sites" / "plant-a.yaml", _site(**fields))
    return lambda: Orchestrator(root).load_site("plant-a")


_FIELD_CHANGES = {
    "unchanged": lambda site: None,
    "location": lambda site: setattr(site, "location", "westus"),
    "label": lambda site: site.labels.update(environment="prod"),
    "listed setting": lambda site: site.parameters.update({ALL: True}),
}


def _outcome(admission):
    site = admission.site
    return (
        [(item.code, item.private_detail) for item in admission.diagnostics], admission.renamed, admission.needed,
        None if site is None else (site.location, site.labels, site.parameters, site.properties, site._renamed),
    )


@pytest.mark.parametrize("change", _FIELD_CHANGES)
@pytest.mark.parametrize("case", [
    "built in Python", "one file", "any old value", "nested", "null above the new name",
    "empty mapping above the new name", "label", "new name over old", "old name over new",
])
def test_an_admitted_site_admits_as_the_site_it_came_from_on_a_hit_or_a_miss(root, caplog, case, change):
    """Admission reads an admitted Site as its files wrote it, so the outcome, diagnostics, values and warnings are
    the same for the Site and the Site admitted from it, with or without a change elsewhere, whichever is admitted
    first, on a new Orchestrator or one that holds the other in its cache."""
    load = _legacy(root, case)
    admitted = Orchestrator(root).admitted_site(load())

    def changed(site):
        site = copy.deepcopy(site)
        _FIELD_CHANGES[change](site)
        return site

    interface = Orchestrator(root).content_interface()
    expected = _outcome(admit_site(changed(load()), interface, interface.feature_names))
    assert _outcome(admit_site(changed(admitted), interface, interface.feature_names)) == expected
    for first, second in ((load(), admitted), (admitted, load())):
        orchestrator = Orchestrator(root)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="siteops"):
            assert [_outcome(orchestrator._admit(changed(site))) for site in (first, second)] == [expected] * 2
        # Both Sites share one cache entry, so its warnings are logged once.
        assert [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()] == list(
            expected[1])
    validated = Orchestrator(root).validate(root / "manifests" / "widget.yaml", sites=[changed(admitted)])
    assert _codes(validated) == [code for code, _ in expected[0]]


def _plant_with_boxes(shared):
    """A Site whose two mappings hold a renamed setting each, as one mapping in two places or as two."""
    box = {"k": "v"}
    return Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                labels={"environment": "dev"}, properties={"a": box, "b": box if shared else dict(box)})


@pytest.mark.parametrize("shared_first", [True, False], ids=["shared first", "separate first"])
def test_a_mapping_in_two_places_admits_as_two_mappings_in_either_cache_order(root, shared_first):
    """YAML aliases and Python references can put one mapping at two paths. The cache key counts it at each path,
    so admission does too, and carrying one setting never writes into the other path."""
    _interface(root, {"properties.a.n1": "x", "properties.b.n2": "x"},
               [("properties.a.k", "properties.a.n1"), ("properties.b.k", "properties.b.n2")])
    carried = {"a": {"n1": "v"}, "b": {"n2": "v"}}
    interface = Orchestrator(root).content_interface()
    for shared in (True, False):
        assert admit_site(_plant_with_boxes(shared), interface, interface.feature_names).site.properties == carried
    orchestrator = Orchestrator(root)
    for shared in (shared_first, not shared_first):
        admitted = orchestrator.admitted_site(_plant_with_boxes(shared))
        assert admitted.properties == carried
        assert admitted.properties["a"] is not admitted.properties["b"]
        for again in (orchestrator, Orchestrator(root)):
            assert again.admitted_site(admitted).properties == carried


@pytest.mark.parametrize("kind", ["itself", "repeated"])
def test_admission_refuses_a_value_that_contains_itself_or_repeats_past_the_limit(root, kind):
    if kind == "itself":
        value = {"k": "v"}
        value["self"] = value
        message = "Site 'plant-a' holds a mapping or list that contains itself."
    else:
        value = {"k": "v"}
        for _ in range(17):
            value = {"left": value, "right": value}
        message = "Site 'plant-a' holds more than 100,000 values, counting each use of a YAML alias."
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", properties={"box": value})
    with pytest.raises(ContentError, match=message) as refused:
        Orchestrator(root).admitted_site(site)
    assert (refused.value.diagnostic.code, refused.value.diagnostic.subject) == ("content.site-too-large", "site")
    result = Orchestrator(root).validate(root / "manifests" / "widget.yaml", sites=[site])
    assert [(item.code, item.private_detail.startswith(message)) for item in result.diagnostics] == [
        ("content.site-too-large", True),
    ]


def test_validate_writes_a_json_document_for_a_site_past_the_value_limit(root, monkeypatch, capsys):
    """A Site file whose YAML aliases repeat one mapping past the limit fails to load with a diagnostic, and the
    selector run reports the incomplete target set."""
    levels = "".join(f"  v{n}: &v{n} {{left: *v{n - 1}, right: *v{n - 1}}}\n" for n in range(1, 18))
    site_file = root / "sites" / "plant-a.yaml"
    site_file.parent.mkdir(parents=True, exist_ok=True)
    site_file.write_text(
        "apiVersion: siteops/v1\nkind: Site\nname: plant-a\nsubscription: 00000000-0000-0000-0000-000000000001\n"
        "resourceGroup: rg-plant-a\nlocation: eastus\nlabels: {environment: dev}\nproperties:\n"
        "  v0: &v0 {k: v}\n" + levels,
        encoding="utf-8",
    )
    code = _inputs(monkeypatch, "-w", str(root), "validate", "manifests/widget.yaml", "--output", "json")
    document = json.loads(capsys.readouterr().out)
    assert (code, [item["code"] for item in document["diagnostics"]]) == (
        1, ["content.site-too-large", "plan.target-set-incomplete"])


def test_a_list_that_a_tuple_in_it_holds_is_refused_as_containing_itself(root):
    """A Site built in Python can hold a tuple, so the walk reads into each tuple as into a list. A list that
    holds a tuple holding that list is refused, rather than reaching the admission digest, which would recurse
    without end."""
    box: list = []
    box.append(("self", box))
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", properties={"box": box})
    with pytest.raises(ContentError, match="contains itself") as refused:
        Orchestrator(root).admitted_site(site)
    assert refused.value.diagnostic.code == "content.site-too-large"


def test_a_tuple_or_frozenset_in_a_site_keeps_its_value_through_admission(root):
    """The walk reads into a tuple or frozenset and gives it back with its type, as admission did before."""
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                properties={"box": ("a", ["b"]), "kept": frozenset({"c", ("d",)})})
    admitted = Orchestrator(root).admitted_site(site).properties
    assert admitted["box"] == ("a", ["b"])
    assert type(admitted["kept"]) is frozenset and admitted["kept"] == {"c", ("d",)}


def test_each_member_of_a_yaml_set_counts_toward_the_value_limit(root):
    """!!set loads as a Python set, so each member counts as a value, and each use of an alias counts them again."""
    members = ", ".join(f"m{n}" for n in range(1_000))
    uses = "".join(f"  u{n}: *s\n" for n in range(100))
    (root / "sites").mkdir(exist_ok=True)
    (root / "sites" / "plant-b.yaml").write_text(
        "apiVersion: siteops/v1\nkind: Site\nname: plant-b\nsubscription: 00000000-0000-0000-0000-000000000001\n"
        "resourceGroup: rg-plant-b\nlocation: eastus\nlabels: {environment: dev}\nproperties:\n"
        f"  s: &s !!set {{{members}}}\n" + uses,
        encoding="utf-8",
    )
    with pytest.raises(ContentError, match="holds more than 100,000 values") as refused:
        Orchestrator(root).load_site("plant-b")
    assert refused.value.diagnostic.code == "content.site-too-large"


@pytest.mark.parametrize("members", [set, frozenset])
def test_a_python_set_past_the_value_limit_is_refused(root, members):
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                properties={"box": members(range(100_000))})
    with pytest.raises(ContentError, match="holds more than 100,000 values") as refused:
        Orchestrator(root).admitted_site(site)
    assert refused.value.diagnostic.code == "content.site-too-large"


# One fixture for each constructor that the Site loader registers, with the constructor's name and the type
# that its fixture builds. A collection's fixture holds members, so the walk is shown to count them. The table
# is the whole registry: a constructor added, removed or replaced fails the guard until it has a fixture here.
LOADER_FIXTURES = {
    "tag:yaml.org,2002:binary": ("construct_yaml_binary", "eA==", bytes),
    "tag:yaml.org,2002:bool": ("construct_yaml_bool", "true", bool),
    "tag:yaml.org,2002:float": ("construct_yaml_float", "0.5", float),
    "tag:yaml.org,2002:int": ("construct_yaml_int", "7", int),
    "tag:yaml.org,2002:map": ("_construct_mapping", "{a: [b], c: d}", dict),
    "tag:yaml.org,2002:null": ("construct_yaml_null", "null", type(None)),
    "tag:yaml.org,2002:omap": ("construct_yaml_omap", "[{a: [b]}, {c: d}]", list),
    "tag:yaml.org,2002:pairs": ("construct_yaml_pairs", "[{a: [b]}, {c: d}]", list),
    "tag:yaml.org,2002:seq": ("construct_yaml_seq", "[a, [b]]", list),
    "tag:yaml.org,2002:set": ("construct_yaml_set", "{a: , b: }", set),
    "tag:yaml.org,2002:str": ("construct_yaml_str", "text", str),
    "tag:yaml.org,2002:timestamp": ("construct_yaml_timestamp", "2026-01-01", date),
}


def _members(value):
    """The values a collection holds, a mapping's values or any other collection's items, or None for a scalar."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Collection):
        return None
    return list(value.values()) if isinstance(value, Mapping) else list(value)


def _value_count(value) -> int:
    return 1 + sum(_value_count(member) for member in _members(value) or ())


def _shape(value):
    """A value's types and contents, with the members of an unordered collection in a fixed order."""
    members = _members(value)
    if members is None:
        return type(value), value
    if isinstance(value, Mapping):
        return type(value), sorted((repr(key), _shape(item)) for key, item in value.items())
    shapes = [_shape(member) for member in members]
    return type(value), shapes if isinstance(value, Sequence) else sorted(shapes, key=repr)


def _collection_types(value, found: set) -> set:
    if _members(value) is not None:
        found.add(type(value))
        for member in _members(value):
            _collection_types(member, found)
    return found


def _loader_coverage_problems(loader) -> list[str]:
    """What keeps LOADER_FIXTURES from showing that the walk counts and keeps everything `loader` builds."""
    registry = {tag: constructor.__name__ for tag, constructor in loader.yaml_constructors.items()}
    expected = {None: "construct_undefined", **{tag: name for tag, (name, _, _) in LOADER_FIXTURES.items()}}
    if registry != expected or loader.yaml_multi_constructors:
        changed = sorted(str(tag) for tag in registry.keys() | expected.keys() if registry.get(tag) != expected.get(tag))
        return [f"The Site loader's constructors changed at {changed or 'its multi constructors'}. Give each one "
                "a fixture in LOADER_FIXTURES that builds what it builds."]
    problems = []
    with pytest.MonkeyPatch.context() as patch:
        for tag, (_, text, kind) in LOADER_FIXTURES.items():
            # The value is read at its anchor and again through an alias, as a Site that repeats it would be.
            document = yaml.load(f"{{first: &v !<{tag}> {text}, again: *v}}", Loader=loader)
            if type(document["first"]) is not kind:
                problems.append(f"{tag} built {type(document['first']).__name__}, not {kind.__name__}.")
                continue
            if _members(document["first"]) == []:
                problems.append(f"{tag}'s fixture builds an empty collection, so it shows nothing about members.")
                continue
            count = _value_count(document)
            patch.setattr(site_admission, "_MAX_SITE_VALUES", count)
            if _shape(site_admission.bounded_site_value(document, "Site 'plant-a'")) != _shape(document):
                problems.append(f"The walk changed what {tag} built.")
            patch.setattr(site_admission, "_MAX_SITE_VALUES", count - 1)
            try:
                site_admission.bounded_site_value(document, "Site 'plant-a'")
                problems.append(f"The walk counted fewer than the {count} values of {tag}'s fixture.")
            except ContentError:
                pass
    return problems


def test_the_value_walk_reads_every_collection_the_site_loader_builds():
    """A collection that the walk does not read counts as one value and is copied whole, so the value limit
    misses what it holds. Each constructor of the Site loader has a fixture, and the walk must count each value
    that the fixture builds and give back the same types."""
    assert _loader_coverage_problems(yamlio._StrictLoader) == []
    found: set = set()
    for tag, (_, text, _) in LOADER_FIXTURES.items():
        _collection_types(yamlio.load(f"!<{tag}> {text}"), found)
    assert {dict, list, set, tuple} <= found


def _numbers(loader, node):
    """A constructor that builds a deque of the integers a sequence holds, empty for a sequence of text."""
    return deque(item for item in loader.construct_sequence(node) if isinstance(item, int))


def _probe(change):
    class Probe(yamlio._StrictLoader):
        pass

    Probe.yaml_constructors = dict(yamlio._StrictLoader.yaml_constructors)
    change(Probe.yaml_constructors)
    return Probe


def _tuples(loader, node):
    return tuple(loader.construct_sequence(node))


# Under the sequence constructor's name, so only the type that its fixture builds shows the change.
_tuples.__name__ = "construct_yaml_seq"


@pytest.mark.parametrize("change", [
    lambda registry: registry.update({"tag:example.com,2026:numbers": _numbers}),
    lambda registry: registry.update({"tag:yaml.org,2002:seq": _numbers}),
    lambda registry: registry.pop("tag:yaml.org,2002:set"),
    lambda registry: registry.update({"tag:yaml.org,2002:seq": _tuples}),
], ids=["added", "replaced", "removed", "same-name-another-type"])
def test_the_loader_guard_fails_closed_when_the_constructors_change(change):
    """A deque of a sequence's integers is empty for every sequence of text, so a guard that only tried samples
    would pass it. A registry that differs from LOADER_FIXTURES fails before any sample is tried."""
    assert _loader_coverage_problems(_probe(change))


@pytest.mark.parametrize(("text", "problem"), [
    ("[a, [b]]", "builds an empty collection"),
    ("[1, 2]", "counted fewer"),
])
def test_the_loader_guard_needs_a_fixture_with_members_that_the_walk_counts(monkeypatch, text, problem):
    """A fixture for the deque constructor that builds an empty deque shows nothing, and one with members shows
    that the walk does not read a deque."""
    tag = "tag:example.com,2026:numbers"
    monkeypatch.setitem(LOADER_FIXTURES, tag, ("_numbers", text, deque))
    problems = _loader_coverage_problems(_probe(lambda registry: registry.update({tag: _numbers})))
    assert any(problem in item for item in problems), problems


def _walk_peak(depth: int) -> int:
    """The most memory, in bytes as tracemalloc counts it, that the walk holds at once for lists nested `depth`
    deep, which is the same on every run of the same Python."""
    value = "leaf"
    for _ in range(depth):
        value = [value]
    started = not tracemalloc.is_tracing()
    if started:
        tracemalloc.start()
    tracemalloc.reset_peak()
    before = tracemalloc.get_traced_memory()[0]
    try:
        site_admission.bounded_site_value(value, "Site 'plant-a'")
        return tracemalloc.get_traced_memory()[1] - before
    finally:
        if started:
            tracemalloc.stop()


def test_the_value_walk_holds_memory_in_proportion_to_a_chain_s_depth():
    """The walk checks each collection against the path above it. A copy of that path at each collection made
    lists nested D deep cost D squared, where one path that the walk adds to and removes from costs D."""
    # The first walk also fills caches that later walks reuse, so it is not measured.
    _walk_peak(10)
    shallow, deep = _walk_peak(100), _walk_peak(300)
    assert deep <= 2_000 * 300 and deep < 4.5 * shallow, (shallow, deep)


def test_yaml_pairs_count_toward_the_value_limit(root):
    """!!pairs loads as a list of tuples, so aliases inside it count each use, as they do in a mapping."""
    levels = "".join(f"  v{n}: &v{n} !!pairs [left: *v{n - 1}, right: *v{n - 1}]\n" for n in range(1, 18))
    (root / "sites").mkdir(exist_ok=True)
    (root / "sites" / "plant-b.yaml").write_text(
        "apiVersion: siteops/v1\nkind: Site\nname: plant-b\nsubscription: 00000000-0000-0000-0000-000000000001\n"
        "resourceGroup: rg-plant-b\nlocation: eastus\nlabels: {environment: dev}\nproperties:\n"
        "  v0: &v0 {k: v}\n" + levels,
        encoding="utf-8",
    )
    with pytest.raises(ContentError, match="holds more than 100,000 values") as refused:
        Orchestrator(root).load_site("plant-b")
    assert refused.value.diagnostic.code == "content.site-too-large"


def test_the_value_limit_guidance_says_each_site_file_is_checked_as_it_loads():
    """The bound applies when a Site file loads, not at validation, so a run that loads every Site reports a Site
    it does not select."""
    entry = public_entry(REGISTRY["content.site-too-large"].member, "site")
    assert "validation" not in entry.summary
    assert entry.guidance.startswith("Site Ops checks each Site file as it loads, so the Site fails to load")


def test_the_published_rename_guidance_names_the_engine_a_feature_needs():
    """An engine from before Site features refuses a Site that lists one, so when the rename adds a feature, the
    published guidance says to wait for an engine that reads it too."""
    entry = public_entry(REGISTRY["deprecation.site-path-renamed"].member, "site")
    assert "and Site Ops v1.0.0b8 or later when that output names a feature" in entry.guidance


def test_a_file_that_a_site_merged_is_read_under_the_value_limit_too(root):
    """The cache key reads each file a Site merged, even a value that a later file overrides."""
    cyclic = {"k": "v"}
    cyclic["self"] = cyclic
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", properties={"box": "small"},
                _layers=(SiteLayer("sites/fleet.yaml", {"properties": {"box": cyclic}}),))
    with pytest.raises(ContentError, match="sites/fleet.yaml holds a mapping or list that contains itself.") as refused:
        Orchestrator(root).admitted_site(site)
    assert refused.value.diagnostic.code == "content.site-too-large"
    levels = "".join(f"    v{n}: &v{n} {{left: *v{n - 1}, right: *v{n - 1}}}\n" for n in range(1, 18))
    fleet = root / "sites" / "fleet.yaml"
    fleet.parent.mkdir(parents=True, exist_ok=True)
    fleet.write_text(
        "apiVersion: siteops/v1\nkind: SiteTemplate\nproperties:\n  box:\n    v0: &v0 {k: v}\n" + levels,
        encoding="utf-8",
    )
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", properties={"box": "small"}))
    assert [(item.code, item.source_path, item.private_detail.split(" holds")[0])
            for item in _validate(root).diagnostics if item.code == "content.site-too-large"] == [
        ("content.site-too-large", fleet, "sites/fleet.yaml")]


SITE_HEADER = ("apiVersion: siteops/v1\nkind: Site\nname: plant-a\nsubscription: 00000000-0000-0000-0000-000000000001\n"
               "resourceGroup: rg-plant-a\nlocation: eastus\nlabels: {environment: dev}\n")
TEMPLATE_HEADER = "apiVersion: siteops/v1\nkind: SiteTemplate\n"
CYCLIC_BOX = "properties:\n  box: &box {k: v, self: *box}\n"
PLAIN_BOX = "properties:\n  box: {k: w}\n"
# Each route merges files where one or two set properties.box to a mapping that contains itself, and names the
# first such file that loading reads: the Site's own file, then its parents, then its overlays.
_CYCLIC_ROUTES = {
    "inherited": ({"sites/fleet.yaml": TEMPLATE_HEADER + CYCLIC_BOX,
                   "sites/plant-a.yaml": SITE_HEADER + "inherits: fleet.yaml\n" + CYCLIC_BOX}, "sites/plant-a.yaml"),
    "inherited, parent only": ({"sites/fleet.yaml": TEMPLATE_HEADER + CYCLIC_BOX,
                                "sites/plant-a.yaml": SITE_HEADER + "inherits: fleet.yaml\n" + PLAIN_BOX},
                               "sites/fleet.yaml"),
    "chained": ({"sites/base.yaml": TEMPLATE_HEADER + CYCLIC_BOX,
                 "sites/fleet.yaml": TEMPLATE_HEADER + "inherits: base.yaml\n" + CYCLIC_BOX,
                 "sites/plant-a.yaml": SITE_HEADER + "inherits: fleet.yaml\n"}, "sites/fleet.yaml"),
    "sites.local overlay": ({"sites/plant-a.yaml": SITE_HEADER + CYCLIC_BOX,
                             "sites.local/plant-a.yaml": CYCLIC_BOX}, "sites/plant-a.yaml"),
    "sites.local overlay only": ({"sites/plant-a.yaml": SITE_HEADER + PLAIN_BOX,
                                  "sites.local/plant-a.yaml": CYCLIC_BOX}, "sites.local/plant-a.yaml"),
    "extra directory overlay": ({"sites/plant-a.yaml": SITE_HEADER + CYCLIC_BOX,
                                 "extra/plant-a.yaml": CYCLIC_BOX}, "sites/plant-a.yaml"),
}


def _cyclic_files(root, files):
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8")


@pytest.mark.parametrize("route", _CYCLIC_ROUTES)
def test_a_site_file_with_a_value_that_contains_itself_is_refused_before_any_merge(root, route):
    """Each Site file is read under the value limit as it loads, so no merge, provenance walk or listing reads
    a value that contains itself, and every route refuses the Site with the same message."""
    files, first = _CYCLIC_ROUTES[route]
    _cyclic_files(root, files)
    (root / "extra").mkdir(exist_ok=True)
    message = f"{first} holds a mapping or list that contains itself. Remove the YAML alias that refers back to it."
    orchestrator = Orchestrator(root, extra_trusted_sites_dirs=[root / "extra"])
    for load in (orchestrator.load_site, orchestrator.load_site_with_provenance):
        with pytest.raises(ContentError) as refused:
            load("plant-a")
        assert (refused.value.diagnostic.code, str(refused.value)) == ("content.site-too-large", message)
        assert refused.value.diagnostic.source_path == root / first
    result = orchestrator.validate(root / "manifests" / "widget.yaml")
    assert [(item.code, item.source_path, item.private_detail) for item in result.diagnostics
            if item.code == "content.site-too-large"] == [("content.site-too-large", root / first, message)]


@pytest.mark.parametrize("arguments", [["sites"], ["sites", "plant-a"], ["sites", "plant-a", "--show-sources"]],
                         ids=["every site", "one site", "with sources"])
def test_sites_reports_a_site_file_with_a_value_that_contains_itself(root, monkeypatch, capsys, arguments):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    _cyclic_files(root, {"sites/plant-a.yaml": SITE_HEADER + CYCLIC_BOX})
    assert _inputs(monkeypatch, "-w", str(root), *arguments) == 1
    error = " ".join(capsys.readouterr().err.split())
    assert "sites/plant-a.yaml holds a mapping or list that contains itself." in error


def _without_renames(root):
    path = root / "contracts" / "content-interface.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["deprecatedSitePaths"] = []
    _write(path, document)


@pytest.mark.parametrize("edit,codes,properties", [
    pytest.param(lambda site: site.properties["newBox"].pop("val"), [], {"oldBox": {}, "newBox": {}},
                 id="new name removed"),
    pytest.param(lambda site: site.properties["oldBox"].update(val="custom"), ["content.site-path-conflict"], None,
                 id="old name set again"),
    pytest.param(lambda site: site.properties.update(oldBox="scalar"), [],
                 {"oldBox": "scalar", "newBox": {"val": "custom"}}, id="value where the old name needs a mapping"),
])
def test_a_caller_change_to_a_renamed_setting_is_admitted_as_the_site_now_holds_it(root, edit, codes, properties):
    """Admission undoes a rename only where the admitted Site still holds what the rename left, so it never reads a
    value that deployment would not use."""
    _interface(root, {BOX_NEW: "a"}, [(BOX_OLD, BOX_NEW)])
    _write(root / "sites" / "plant-a.yaml", _site(properties={"oldBox": {"val": "custom"}}, requiredFeatures=[FEATURE]))
    changed = _admitted(root)
    edit(changed)
    interface = Orchestrator(root).content_interface()
    admission = admit_site(changed, interface, interface.feature_names)
    assert _codes(admission) == codes
    assert (admission.site and admission.site.properties) == properties


def test_an_admitted_site_keeps_a_new_name_that_the_content_no_longer_renames(root):
    admitted = Orchestrator(root).admitted_site(Site(
        "plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters={OLD: True},
        required_features=(FEATURE,),
    ))
    _without_renames(root)
    assert Orchestrator(root).admitted_site(admitted).parameters == {VAULT: True}


def _skip(parameters, **fields):
    return Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"},
                parameters=parameters, **fields)


@pytest.mark.parametrize("value,code", [
    (True, "content.site-feature-undeclared"), ("yes", "content.invalid-type"), ("False", "content.invalid-type"),
])
def test_a_value_a_caller_sets_at_the_new_name_of_an_admitted_site_is_checked_as_its_own(root, value, code):
    """Admission reads an admitted Site as its files wrote it only while the new name holds the value admission
    gave it. A value set there since is the Site's own, with the type and feature checks."""
    orchestrator = Orchestrator(root)
    admitted = orchestrator.admitted_site(_skip({OLD: False}))
    assert admitted.parameters == {VAULT: False}
    interface = orchestrator.content_interface()
    moved = copy.deepcopy(admitted)
    moved.location = "westus"
    for unchanged in (admitted, moved):
        assert _codes(admit_site(unchanged, interface, interface.feature_names)) == []
    admitted.parameters[VAULT] = value
    assert _codes(admit_site(admitted, interface, interface.feature_names)) == [code]
    for validating in (orchestrator, Orchestrator(root)):
        assert _codes(validating.validate(root / "manifests" / "widget.yaml", sites=[admitted])) == [code]


@pytest.mark.parametrize("record", [
    "unsealed", "forged seal", "seal that is not text", "seal that is not ASCII", "sealed for another value",
])
def test_a_site_cannot_claim_that_admission_carried_its_new_name(root, record):
    """A Site built in Python with the new name is checked as written, whatever rename record it carries, and no
    record admission did not write reaches the admitted Site, where references to the old name would read it."""
    orchestrator = Orchestrator(root)
    genuine = orchestrator.admitted_site(_skip({OLD: False}))._renamed[0]
    claimed = {
        "unsealed": genuine[:4], "forged seal": (*genuine[:4], "0" * 64), "seal that is not text": (*genuine[:4], 0),
        "seal that is not ASCII": (*genuine[:4], "\u00e9" * 64), "sealed for another value": genuine,
    }[record]
    native = _skip({VAULT: True}, _renamed=(claimed,))
    interface = orchestrator.content_interface()
    admission = admit_site(native, interface, interface.feature_names)
    assert _codes(admission) == ["content.site-feature-undeclared"]
    assert _codes(orchestrator.validate(root / "manifests" / "widget.yaml", sites=[native])) == [
        "content.site-feature-undeclared",
    ]
    declared = _skip({VAULT: True}, required_features=(FEATURE,), _renamed=(claimed,))
    admitted = admit_site(declared, interface, interface.feature_names).site
    assert (admitted.parameters, admitted.reference_view().parameters) == ({VAULT: True}, {VAULT: True})


def test_admission_keeps_its_own_copy_of_the_files_a_site_merged(root):
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: True}))
    orchestrator = Orchestrator(root)
    site = orchestrator.load_site("plant-a")
    orchestrator.admitted_site(site)
    site._layers[0].data["parameters"][OLD] = False
    again = orchestrator.admitted_site(orchestrator.load_site("plant-a"))
    assert again._layers[0].data["parameters"] == {OLD: True}


def test_reading_an_admitted_site_as_its_files_wrote_it_leaves_the_site_unchanged(root):
    _tiered(root)
    admitted = _admitted(root)
    before = copy.deepcopy(admitted)
    interface = Orchestrator(root).content_interface()
    admit_site(admitted, interface, interface.feature_names)
    selection_labels(admitted, interface)
    assert admitted.labels == {"environment": "dev", "widgetTier": "gold"}
    assert (admitted.labels, admitted._renamed) == (before.labels, before._renamed)


def test_the_single_step_api_admits_its_site(root):
    orchestrator = Orchestrator(root)
    manifest = orchestrator.load_manifest(root / "manifests" / "widget.yaml")
    step = manifest.steps[0]
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters={OLD: True})
    parameters = orchestrator.resolve_parameters(step, site, manifest)
    assert parameters[VAULT] is True and OLD not in parameters
    conflicted = Site("plant-b", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                      parameters={OLD: True, VAULT: True})
    with pytest.raises(ContentError) as caught:
        orchestrator.resolve_parameters(step, conflicted, manifest)
    assert caught.value.diagnostic.code == "content.site-path-conflict"


@pytest.mark.parametrize("command", ["inputs-save", "inputs-preview"])
def test_answers_refused_under_their_new_name_are_refused_before_saving(root, tmp_path, monkeypatch, capsys,
                                                                       command):
    contract_path = root / "manifests" / "widget.inputs.yaml"
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    next(field for field in contract["inputs"] if field["name"] == OLD)["type"] = "string"
    _write(contract_path, contract)
    answers = [*ANSWERS, "--input", f"{OLD}=yes"]
    assert _inputs(monkeypatch, "-w", str(root), "validate", "manifests/widget.yaml", *answers) == 0
    destination = tmp_path / "saved.yaml"
    extra = ["--save-site", str(destination)] if command == "inputs-save" else []
    capsys.readouterr()
    assert _inputs(monkeypatch, "-w", str(root), "inputs", "manifests/widget.yaml", *answers, *extra) == 1
    assert not destination.exists()
    assert (
        "The Site written with each renamed setting under its new name would be refused. Site 'plant-a' sets "
        f"parameters.{VAULT} to a string. It takes a boolean."
    ) in " ".join(capsys.readouterr().err.split())


@pytest.mark.usefixtures("deterministic_local_tools")
def test_for_each_reads_a_renamed_property_through_its_old_name(root):
    _interface(root, {"properties.sets": "none"}, [("properties.oldSets", "properties.sets")])
    _write(root / "parameters" / "sets" / "one.yaml", {"widgetSize": 2})
    manifest = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    manifest["parameters"] = [{"path": "parameters/sets/{{ item }}.yaml", "forEach": "{{ site.properties.oldSets }}"}]
    _write(root / "manifests" / "widget.yaml", manifest)
    _write(root / "sites" / "plant-a.yaml", _site(properties={"oldSets": ["one"]}))
    result = Orchestrator(root).build_plan(root / "manifests" / "widget.yaml", intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert _parameters(result.plan) == {"widgetSize": 2}


def test_a_site_that_renamed_a_setting_does_not_share_resolved_parameters_with_one_that_did_not(root):
    _write(root / "parameters" / "common.yaml", {"widgetName": f"grant-{{{{ site.parameters.{OLD} }}}}"})
    manifest = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    manifest["parameters"] = ["parameters/common.yaml"]
    _write(root / "manifests" / "widget.yaml", manifest)
    orchestrator = Orchestrator(root)
    manifest = orchestrator.load_manifest(root / "manifests" / "widget.yaml")

    def admitted(parameters):
        return orchestrator.admitted_site(Site(
            "plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"},
            parameters=parameters, required_features=(FEATURE,),
        ))

    renamed, native = admitted({OLD: True}), admitted({VAULT: True})
    assert renamed.parameters == native.parameters
    assert orchestrator._resolve_manifest_parameters(manifest, renamed)[0] == {"widgetName": "grant-True"}
    # The Site that never used the old name has nothing for the reference to read.
    assert orchestrator._resolve_manifest_parameters(manifest, native)[0] == {
        "widgetName": f"grant-{{{{ site.parameters.{OLD} }}}}",
    }


@pytest.mark.usefixtures("deterministic_local_tools")
def test_answers_that_read_a_resource_gain_the_feature_through_the_orchestrator(root, monkeypatch):
    class Reader:
        identity = SimpleNamespace(name="fake", version="1")

    contract = MagicMock()
    contract.resource_fields.return_value = []
    contract.build_site.return_value = Site(
        "plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters={ALL: True},
    )
    monkeypatch.setattr(cli, "new_arm_reader", Reader)
    arguments = argparse.Namespace(command="plan", input_file=None, input_values=["x=y"], read_resources=False)
    site, reads = cli._resolve_typed_site(
        contract, arguments, manifest_path=root / "manifests" / "widget.yaml", orchestrator=Orchestrator(root),
    )
    assert (site.required_features, reads) == ((FEATURE,), {"provider": {"name": "fake", "version": "1"},
                                                            "resourceCount": 0})


@pytest.mark.parametrize("feature,suggestion", [
    ("example.widget-contrl/v1", " Did you mean example.widget-control/v1?"),
    ("example.widgets-controls/v1", " Did you mean example.widget-control/v1?"),
    ("example.gadget-control/v2", ""),
    # Another version is another feature, and suggesting v1 would invite a downgrade.
    ("example.widget-control/v2", ""),
])
def test_a_misspelled_content_feature_suggests_the_provided_one(root, feature, suggestion):
    _write(root / "sites" / "plant-a.yaml", _site(requiredFeatures=[feature]))
    (diagnostic,) = _validate(root).diagnostics
    assert (diagnostic.code, diagnostic.private_detail) == (
        "content.site-feature-unsupported",
        f"Site 'plant-a' needs {feature}, which the selected content does not provide.{suggestion} "
        "The refusal keeps content that cannot honor the Site's settings from ignoring them. Select a content "
        "release that provides it with `siteops project pin` or `--source`, or update the local workspace. Remove "
        "a feature only together with the settings that need it.",
    )


ENGINE_ONLY = ("which this Site Ops engine does not provide. A content feature's name has a namespace and a dot, "
               "such as example.widget-control/v1. Otherwise, install the Site Ops engine that the content release "
               "names. Remove a feature only together with the settings that need it.")


def test_a_feature_without_a_near_engine_name_says_a_content_feature_has_a_dot(root):
    """A content feature written without its namespace reads as an engine feature, which v1.0.0b8 lacks."""
    _write(root / "sites" / "plant-a.yaml", _site(requiredFeatures=["widget-control/v1"]))
    with pytest.raises(ContentError) as caught:
        Orchestrator(root).load_site("plant-a")
    assert f"sites/plant-a.yaml needs widget-control/v1, {ENGINE_ONLY}" in str(caught.value)
    site = Site("python-site", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                required_features=("widget-control/v1",))
    (diagnostic,) = admit_site(site, INTERFACE, INTERFACE.feature_names).diagnostics
    assert diagnostic.private_detail == f"Site 'python-site' needs widget-control/v1, {ENGINE_ONLY}"


def test_the_published_feature_refusals_say_what_they_protect_and_name_no_product():
    unsupported = public_entry(REGISTRY["content.site-feature-unsupported"].member, "site").guidance
    assert unsupported.startswith("The refusal keeps content or an engine that cannot honor the Site's settings "
                                  "from ignoring them.")
    assert "or update a local workspace" in unsupported
    assert "Remove a feature only together with the settings that need it." in unsupported
    undeclared = public_entry(REGISTRY["content.site-feature-undeclared"].member, "site").guidance
    assert undeclared.startswith("Add the feature to the Site's `requiredFeatures`, so content that cannot honor "
                                 "the setting refuses the Site. Local output names the setting and the feature.")


def test_no_registered_diagnostic_names_a_content_product():
    """Site Ops orchestrates any content, so its registered text names no product or content feature. The
    documentation that each entry links names the shipped content's features."""
    named = sorted(
        code for code, entry in REGISTRY.items()
        for text in (entry.summary, entry.guidance, *(item for _, item in entry.addenda))
        if re.search(r"\bAIO\b|\baio[.-]|IoT Operations", text)
    )
    assert named == []


def test_a_misspelled_engine_feature_suggests_the_supported_one(root):
    """The local refusal carries the same safe remedy as the published guidance: remove a feature only with
    the settings that need it."""
    near = ("which this Site Ops engine does not provide. Did you mean step-reports/v1? Install the Site Ops engine "
            "that the content release names. Remove a feature only together with the settings that need it.")
    _write(root / "sites" / "plant-a.yaml", _site(requiredFeatures=["step-report/v1"]))
    with pytest.raises(ContentError) as caught:
        Orchestrator(root).load_site("plant-a")
    assert f"needs step-report/v1, {near}" in str(caught.value)
    site = Site("python-site", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                required_features=("step-report/v1",))
    (diagnostic,) = admit_site(site, INTERFACE, INTERFACE.feature_names).diagnostics
    assert diagnostic.private_detail == f"Site 'python-site' needs step-report/v1, {near}"


def _fleet_of_three(root):
    """Three Sites that inherit the old name from one template. plant-a also sets listed settings."""
    _fleet(root, parameters={OLD: True})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", requiredFeatures=[FEATURE],
                                                  parameters={ALL: True, "skipAllWidgetGrant": True}))
    _write(root / "sites" / "plant-b.yaml", _site("plant-b", inherits="fleet.yaml", requiredFeatures=[FEATURE]))
    _write(root / "sites" / "plant-c.yaml", _site("plant-c", inherits="fleet.yaml", requiredFeatures=[FEATURE],
                                                  parameters={ALL: False}))


SHARED = f"sites/fleet.yaml sets parameters.{OLD}, renamed parameters.{VAULT}. {STILL} {WHEN}, use the new name in that file."


@pytest.mark.usefixtures("deterministic_local_tools")
def test_a_plain_plan_shows_its_warnings_once_and_each_sites_features_and_changed_settings(
    root, monkeypatch, capsys, stderr_log,
):
    _fleet_of_three(root)
    assert _inputs(monkeypatch, "-w", str(root), "plan", "manifests/widget.yaml") == 0
    output = capsys.readouterr().out
    assert (
        "    plant-a (eastus)\n"
        "      Subscription: 00000000-0000-0000-0000-000000000001\n"
        "      Resource group: rg-plant-a\n"
        f"      Required features: {FEATURE}\n"
        "      Settings changed from their defaults:\n"
        f"        parameters.{ALL}: true\n"
        f"        parameters.{VAULT}: true\n"
        "    plant-b (eastus)\n"
        "      Subscription: 00000000-0000-0000-0000-000000000001\n"
        "      Resource group: rg-plant-b\n"
        f"      Required features: {FEATURE}\n"
        "      Settings changed from their defaults:\n"
        f"        parameters.{VAULT}: true\n"
        "    plant-c (eastus)\n"
    ) in output
    flowing = " ".join(output.split())
    near_miss = (f"Warning: Site 'plant-a' sets parameters.skipAllWidgetGrant, which no template accepts. "
                 f"Did you mean parameters.{ALL}?")
    assert flowing.count(f"Warning (3 Sites): {SHARED}") == 1 and flowing.count(near_miss) == 1
    assert flowing.index("Diagnostics:") < flowing.index("Warning (3 Sites)") < flowing.index("Operations:")
    assert stderr_log.getvalue() == ""


def test_validate_prints_a_warning_that_several_sites_share_once_and_counts_each_site(
    root, monkeypatch, capsys, stderr_log,
):
    _fleet_of_three(root)
    assert _inputs(monkeypatch, "-w", str(root), "validate", "manifests/widget.yaml", "--output", "json") == 0
    (record,) = [item for item in json.loads(capsys.readouterr().out)["diagnostics"]
                 if item["code"] == SITE_PATH_RENAMED]
    assert record["occurrences"] == 3
    assert stderr_log.getvalue().splitlines() == [SHARED]


def test_the_local_plan_json_carries_each_sites_features_and_changed_settings_and_the_published_one_does_not(
    root, monkeypatch, capsys,
):
    _fleet_of_three(root)
    documents = {}
    for projection in ("local-private", "publishable"):
        assert _inputs(monkeypatch, "-w", str(root), "plan", "manifests/widget.yaml", "--describe",
                       "--output", "json", "--projection", projection) == 0
        documents[projection] = capsys.readouterr().out
    targets = json.loads(documents["local-private"])["plan"]["targets"]
    assert [(target["requiredFeatures"], target["changedSettings"]) for target in targets] == [
        ([FEATURE], [{"path": f"parameters.{ALL}", "value": True}, {"path": f"parameters.{VAULT}", "value": True}]),
        ([FEATURE], [{"path": f"parameters.{VAULT}", "value": True}]),
        ([FEATURE], [{"path": f"parameters.{VAULT}", "value": True}]),
    ]
    published = documents["publishable"]
    assert all(text not in published for text in (FEATURE, '"requiredFeatures"', "changedSettings", ALL, VAULT))


def test_the_local_plan_json_lists_a_setting_that_typed_answers_set_without_a_site_file(root, monkeypatch, capsys):
    assert _inputs(monkeypatch, "-w", str(root), "plan", "manifests/widget.yaml", "--describe", *ANSWERS,
                   "--input", f"{ALL}=true", "--output", "json", "--projection", "local-private") == 0
    (target,) = json.loads(capsys.readouterr().out)["plan"]["targets"]
    assert (target["requiredFeatures"], target["changedSettings"]) == (
        [FEATURE], [{"path": f"parameters.{ALL}", "value": True}],
    )


def _strict_json(text: str):
    def refuse(constant):
        raise ValueError(f"{constant} is not JSON")

    return json.loads(text, parse_constant=refuse)


@pytest.mark.parametrize("value,shown", [
    ("{2026-01-01: a}", {"2026-01-01": "a"}),
    ("{2: a, true: b, null: c, 1.5: d}", {"2": "a", "true": "b", "null": "c", "1.5": "d"}),
    (".inf", ".inf"),
    ("-.inf", "-.inf"),
    (".nan", ".nan"),
    ("[.nan, {2026-01-01: .inf}]", [".nan", {"2026-01-01": ".inf"}]),
    # Keys that read the same as text keep each entry, as a key and value pair.
    ('{2: a, "2": b}', [[2, "a"], ["2", "b"]]),
    ('{true: a, "true": b}', [[True, "a"], ["true", "b"]]),
    ('{2026-01-01: a, "2026-01-01": b}', [["2026-01-01", "a"], ["2026-01-01", "b"]]),
    ('{.inf: a, ".inf": b}', [[".inf", "a"], [".inf", "b"]]),
    ('[{box: {2: a, "2": {null: c, "null": d}}}]', [{"box": [[2, "a"], ["2", [[None, "c"], ["null", "d"]]]]}]),
])
def test_a_renamed_setting_shows_any_value_yaml_holds_in_valid_json(root, monkeypatch, capsys, value, shown):
    """A renamed setting keeps any value, so a key that is not text or a number that JSON cannot hold is shown
    as its text in the plain plan and in valid local plan JSON, rather than stopping the plan."""
    (root / "sites").mkdir(exist_ok=True)
    (root / "sites" / "plant-a.yaml").write_text(
        "apiVersion: siteops/v1\nkind: Site\nname: plant-a\nsubscription: 00000000-0000-0000-0000-000000000001\n"
        f"resourceGroup: rg-plant-a\nlocation: eastus\nlabels: {{environment: dev}}\nparameters:\n  {OLD}: {value}\n",
        encoding="utf-8",
    )
    assert _inputs(monkeypatch, "-w", str(root), "plan", "manifests/widget.yaml", "--describe") == 0
    assert f"parameters.{VAULT}: {json.dumps(shown)}" in capsys.readouterr().out
    assert _inputs(monkeypatch, "-w", str(root), "plan", "manifests/widget.yaml", "--describe",
                   "--output", "json", "--projection", "local-private") == 0
    (target,) = _strict_json(capsys.readouterr().out)["plan"]["targets"]
    assert target["changedSettings"] == [{"path": f"parameters.{VAULT}", "value": shown}]


def test_setup_logging_filters_its_stderr_handler(monkeypatch):
    root_logger = logging.getLogger()
    monkeypatch.setattr(root_logger, "handlers", [])
    monkeypatch.setattr(root_logger, "level", root_logger.level)
    executor = logging.getLogger("siteops.executor")
    monkeypatch.setattr(executor, "level", executor.level)
    cli.setup_logging()
    (handler,) = root_logger.handlers
    assert [type(item) for item in handler.filters] == [cli._StderrWarnings]
