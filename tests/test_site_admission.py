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
from collections import OrderedDict, deque, namedtuple
from collections.abc import Collection, Mapping, Sequence
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from siteops import cli, site_admission, yamlio
from siteops import orchestrator as orchestrator_module
from siteops.content_interface import (
    ContentInterfaceError,
    parse_content_interface,
    site_path_segments,
)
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
from siteops.models import (
    SITE_VALUE_ABSENT,
    Manifest,
    ParameterSource,
    Site,
    SiteLayer,
    read_site_value,
)
from siteops.orchestrator import Orchestrator
from siteops.planning import (
    DeploymentOperation,
    LiteralValue,
    PlanIntent,
    PlanStatus,
    resolve_plan_value,
)
from siteops.site_admission import admit_site, selection_labels

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "interface-workspace"
FEATURE = "example.widget-control/v1"
ALL, VAULT, OLD = "skipAllWidgetGrants", "skipVaultWidgetGrant", "skipWidgetGrant"
INTERFACE = parse_content_interface(
    yaml.safe_load((FIXTURE / "contracts" / "content-interface.yaml").read_text(encoding="utf-8"))
)
PARAMETER_PATH_RENAMED = "deprecation.parameter-path-renamed"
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


@pytest.mark.parametrize("container", ["properties"])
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


def _python_site(renamed):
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
    site = _python_site(renamed)
    # Each admission gives a Site of the caller's own.
    for _ in range(2):
        _change(orchestrator.admitted_site(site))
    admitted = orchestrator.admitted_site(site)
    # An admitted Site is read back as the Site it came from.
    _change(orchestrator.admitted_site(admitted))
    for later in (site, _python_site(renamed), admitted):
        assert _state(orchestrator.admitted_site(later)) == _admitted_state(renamed)
    assert _state(site) == _state(_python_site(renamed))


@pytest.mark.parametrize("renamed", [True, False], ids=["renamed", "unchanged"])
def test_a_caller_that_changes_its_site_after_admission_changes_no_later_admission(root, renamed):
    orchestrator = Orchestrator(root)
    site = _python_site(renamed)
    orchestrator.admitted_site(site)
    _change(site)
    assert _state(orchestrator.admitted_site(_python_site(renamed))) == _admitted_state(renamed)
    assert _state(orchestrator.admitted_site(site)) == (
        "westus", {"environment": "prod"}, {VAULT: False} if renamed else {ALL: False},
        {"widget": {"mode": "changed", "items": ["one", "extra"]}},
    )


def test_a_change_while_a_site_is_admitted_reaches_no_other_callers_outcome(root, monkeypatch):
    orchestrator = Orchestrator(root)
    original = orchestrator_module.admit_site
    reached, edited = threading.Event(), threading.Event()

    def paused(*arguments):
        if not reached.is_set():
            reached.set()
            assert edited.wait(10)
        return original(*arguments)

    def plant(value):
        return Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters={OLD: value})

    monkeypatch.setattr(orchestrator_module, "admit_site", paused)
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
    first, on a new Orchestrator or one that admitted the other first."""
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
        # The Site and the Site admitted from it log its warnings once.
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
def test_a_mapping_in_two_places_admits_as_two_mappings_in_either_order(root, shared_first):
    """YAML aliases and Python references can put one mapping at two paths. Admission's copy holds it at each path,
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


_COLLECTIONS = {
    "set": lambda: {"a"}, "frozenset": lambda: frozenset({"a"}),
    "dict": lambda: {"k": 1}, "OrderedDict": lambda: OrderedDict(k=1),
    "list": lambda: ["a"], "list subclass": lambda: type("Tagged", (list,), {})(["a"]),
    "tuple": lambda: ("a",), "namedtuple": lambda: namedtuple("Point", "a")("a"),
}


@pytest.mark.parametrize("first,second", [
    ("set", "frozenset"), ("frozenset", "set"), ("dict", "OrderedDict"), ("list", "list subclass"),
    ("tuple", "namedtuple"),
])
def test_one_orchestrator_gives_each_collection_type_as_a_new_one_does(root, first, second):
    """Two Sites that differ only in a value's collection type are admitted through one Orchestrator as each would
    be alone, such as a frozenset for a frozenset."""
    def admitted(orchestrator, name):
        site = Site("plant-typed", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                    labels={"environment": "dev"}, properties={"members": _COLLECTIONS[name]()})
        return type(orchestrator.admitted_site(site).properties["members"])

    orchestrator = Orchestrator(root)
    assert [admitted(orchestrator, name) for name in (first, second)] == [
        admitted(Orchestrator(root), name) for name in (first, second)]


# Integers whose hashes are equal, so a copy of a set of them can iterate in another order.
_COLLIDING = [1 + index * (2 ** 61 - 1) for index in range(5)]


@pytest.mark.parametrize("value", [
    pytest.param(lambda: set(_COLLIDING), id="set"),
    pytest.param(lambda: frozenset(_COLLIDING), id="frozenset"),
    pytest.param(lambda: {"box": [set(_COLLIDING)]}, id="set in a list in a mapping"),
    pytest.param(lambda: {frozenset(_COLLIDING), frozenset(_COLLIDING[:4])}, id="sets in a set"),
    pytest.param(None, id="YAML !!set"),
])
def test_a_set_under_an_old_name_admits_again_as_it_was_admitted(root, value):
    """4986694008: copying a set can change the order it iterates in, and so its repr, without changing its value.
    The record of a rename signs the value in a form that does not depend on that order, so a Site admitted with a
    set under an old name admits again as it was admitted."""
    _interface(root, {"properties.newBag": "x"}, [("properties.oldBag", "properties.newBag")])
    orchestrator = Orchestrator(root)
    if value is None:
        members = ", ".join(str(member) for member in _COLLIDING)
        (root / "sites").mkdir(exist_ok=True)
        (root / "sites" / "plant-a.yaml").write_text(
            SITE_HEADER + f"requiredFeatures: [{FEATURE}]\nproperties:\n  oldBag: !!set {{{members}}}\n",
            encoding="utf-8")
        site = orchestrator.load_site("plant-a")
    else:
        site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"},
                    properties={"oldBag": value()}, required_features=(FEATURE,))
    admitted = orchestrator.admitted_site(site)
    assert orchestrator.admitted_site(admitted).properties == admitted.properties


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
    """The bound applies when a Site file loads, and to the Site its files merge into, not at validation, so a
    run that loads every Site reports a Site it does not select."""
    entry = public_entry(REGISTRY["content.site-too-large"].member, "site")
    assert "validation" not in entry.summary
    assert entry.guidance.startswith(
        "Site Ops checks each Site file as it loads, and the Site that its files merge into, so the Site fails to load")


def test_the_published_rename_guidance_names_the_engine_a_feature_needs():
    """An engine from before Site features refuses a Site that lists one, so when the rename adds a feature, the
    published guidance says to wait for an engine that reads it too."""
    entry = public_entry(REGISTRY["deprecation.site-path-renamed"].member, "site")
    assert "and Site Ops v1.0.0b8 or later when that output names a feature" in entry.guidance


def test_a_file_that_a_site_merged_is_read_under_the_value_limit_too(root):
    """Admission reads each file a Site merged under the limit, even a value that a later file overrides."""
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


def _aliased(prefix, key):
    """YAML for a mapping under `key` that holds 61,774 values once its aliases expand."""
    numbers = ", ".join(str(number) for number in range(100))
    return (f"  {key}:\n    a: &{prefix}a [{numbers}]\n    b: &{prefix}b [{', '.join([f'*{prefix}a'] * 10)}]\n"
            f"    c: [{', '.join([f'*{prefix}b'] * 60)}]\n")


_SITE_X = ("apiVersion: siteops/v1\nkind: Site\nname: plant-x\nsubscription: 00000000-0000-0000-0000-000000000001\n"
           "resourceGroup: rg-plant-x\nlocation: eastus\nlabels: {environment: dev, tier: gold}\n")
# Each route merges files that each hold fewer than 100,000 values into a Site that holds more, and names the
# merge that loading refuses and the file it reports.
_MERGED_ROUTES = {
    "inherited": ({"sites/fleet.yaml": TEMPLATE_HEADER + "properties:\n" + _aliased("f", "fleetBox"),
                   "sites/plant-x.yaml": _SITE_X + "inherits: fleet.yaml\nproperties:\n" + _aliased("x", "siteBox")},
                  "Site 'plant-x', merged from sites/fleet.yaml and sites/plant-x.yaml,", "sites/plant-x.yaml"),
    "chained": ({"sites/base.yaml": TEMPLATE_HEADER + "properties:\n" + _aliased("b", "baseBox"),
                 "sites/fleet.yaml": TEMPLATE_HEADER + "inherits: base.yaml\nproperties:\n" + _aliased("f", "fleetBox"),
                 "sites/plant-x.yaml": _SITE_X + "inherits: fleet.yaml\n"},
                "sites/fleet.yaml, merged with the templates it inherits,", "sites/fleet.yaml"),
    "sites.local overlay": ({"sites/plant-x.yaml": _SITE_X + "properties:\n" + _aliased("x", "siteBox"),
                             "sites.local/plant-x.yaml": "properties:\n" + _aliased("o", "overlayBox")},
                            "Site 'plant-x', merged from sites/plant-x.yaml and sites.local/plant-x.yaml,",
                            "sites/plant-x.yaml"),
    "extra directory overlay": ({"sites/plant-x.yaml": _SITE_X + "properties:\n" + _aliased("x", "siteBox"),
                                 "extra/plant-x.yaml": "properties:\n" + _aliased("o", "overlayBox")},
                                "Site 'plant-x', merged from sites/plant-x.yaml and extra/plant-x.yaml,",
                                "sites/plant-x.yaml"),
}


@pytest.mark.parametrize("route", _MERGED_ROUTES)
def test_a_site_whose_files_merge_past_the_value_limit_is_reported_and_never_left_out(root, monkeypatch, capsys,
                                                                                     route):
    """A configured Site whose files merge past the limit fails to load, as one file past it does, so a run that
    selects Sites by label reports it with the incomplete target set, whether or not the selector would match it
    and whether or not the content renamed the label it would match on."""
    files, owner, source = _MERGED_ROUTES[route]
    manifest = _tiered(root)
    for name in ("plant-a", "plant-c"):
        (root / "sites" / f"{name}.yaml").unlink()
    _cyclic_files(root, files)
    (root / "extra").mkdir(exist_ok=True)
    orchestrator = Orchestrator(root, extra_trusted_sites_dirs=[root / "extra"])
    message = (f"{owner} holds more than 100,000 values, counting each use of a YAML alias. Write repeated values "
               "with fewer aliases.")
    for load in (orchestrator.load_site, orchestrator.load_site_with_provenance):
        with pytest.raises(ContentError) as refused:
            load("plant-x")
        assert (refused.value.diagnostic.code, refused.value.diagnostic.source_path) == (
            "content.site-too-large", root / source)
        assert str(refused.value).startswith(message)
    for selector in ("widgetTier=gold", "tier=gold", "environment=dev", "environment=prod"):
        assert _codes(orchestrator.validate(manifest, selector)) == [
            "content.site-too-large", "plan.target-set-incomplete"], selector
        result = orchestrator.build_plan(manifest, selector)
        assert result.status is not PlanStatus.PLANNED, selector
        assert _codes(result)[:2] == ["content.site-too-large", "plan.target-set-incomplete"], selector
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    assert _inputs(monkeypatch, "-w", str(root), "--extra-sites-dir", str(root / "extra"), "sites") == 1
    assert message in " ".join(capsys.readouterr().err.split())


def test_a_site_loads_when_a_later_file_replaces_a_large_value_it_inherits(root):
    """The limit reads the Site its files merge into, so a child that replaces a parent's large value loads even
    when the two files together hold more than the limit."""
    manifest = _tiered(root)
    _cyclic_files(root, {
        "sites/fleet.yaml": TEMPLATE_HEADER + "properties:\n" + _aliased("f", "box"),
        "sites/plant-x.yaml": _SITE_X + "inherits: fleet.yaml\nproperties:\n  box: small\n" + _aliased("x", "siteBox"),
    })
    orchestrator = Orchestrator(root)
    assert orchestrator.load_site("plant-x").properties["box"] == "small"
    assert _selected(orchestrator, manifest, "widgetTier=gold") == ["plant-a", "plant-b", "plant-x"]


def test_a_site_file_read_on_its_own_is_read_under_the_value_limit(tmp_path):
    levels = "".join(f"  v{n}: &v{n} {{left: *v{n - 1}, right: *v{n - 1}}}\n" for n in range(1, 18))
    path = tmp_path / "plant-a.yaml"
    path.write_text(SITE_HEADER + "properties:\n  v0: &v0 {k: v}\n" + levels, encoding="utf-8")
    with pytest.raises(ContentError, match="holds more than 100,000 values") as refused:
        Site.from_file(path)
    assert (refused.value.diagnostic.code, refused.value.diagnostic.source_path) == ("content.site-too-large", path)


# The sources that supply a parameter, in merge order, so each overrides every one before it: two manifest
# parameter files, a Site's parent template and its own file, and two step parameter files, the last in JSON.
_TIERS = ("M1", "M2", "P", "S", "T1", "T2")


# A parameter file can also compute a name from the Site, as `{{ site.labels.oldLeaf }}` does. A Site file cannot,
# where the content declares parameter settings.
_NAMINGS = {tier: ("old", "new", "old*", "new*") if tier[0] in "MT" else ("old", "new") for tier in _TIERS}


def _tier_cases():
    """Each source alone and each pair of sources under every naming, and one source of each level under every
    combination of namings."""
    cases = [
        tuple(zip(tiers, names))
        for size in (1, 2) for tiers in itertools.combinations(_TIERS, size)
        for names in itertools.product(*(_NAMINGS[tier] for tier in tiers))
    ]
    levels = ("M1", "S", "T1")
    return cases + [tuple(zip(levels, names)) for names in itertools.product(*(_NAMINGS[tier] for tier in levels))]


def _example_content():
    """The example content, which renames one top-level parameter."""
    return yaml.safe_load((FIXTURE / "contracts" / "content-interface.yaml").read_text(encoding="utf-8"))


_CONTENT = {
    "example content": _example_content,
    "shipped AIO content": lambda: yaml.safe_load(
        (ROOT / "workspaces" / "iot-operations" / "contracts" / "content-interface.yaml").read_text(encoding="utf-8"),
    ),
}


# Each parameter that each content renamed, so each runs as its own case.
_RENAMED = [
    pytest.param(content, item.path, id=f"{content}, {item.path}")
    for content, build in _CONTENT.items()
    for item in parse_content_interface(build()).renamed if item.path.startswith("parameters.")
]


def _nested(segments, value, leaf=None):
    """A mapping that sets `segments` to `value`, with `leaf` written in place of the last name when given."""
    *above, last = segments
    value = {leaf or last: value}
    for part in reversed(above):
        value = {part: value}
    return value


def _tier_workspace(root, document, interface):
    """A workspace for the content, with one template that declares each parameter the interface names."""
    _write(root / "contracts" / "content-interface.yaml", document)
    names = {}
    for path in (*interface.listed_paths, *(item.path for item in interface.renamed)):
        segments = site_path_segments(path)
        if segments[0] == "parameters":
            names[segments[1]] = "bool" if len(segments) == 2 else "object"
    template = {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {name: {"type": kind, "nullable": True} for name, kind in sorted(names.items())},
        "resources": [],
    }
    path = root / "templates" / "tiers.template.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(template), encoding="utf-8")


def _write_tier_case(root, name, case, old, new, values, features):
    """Write a manifest and a Site where each source in `case` sets the parameter under its name and value. A
    computed name reads the last segment from a Site label."""
    data = {
        tier: _nested(old if naming.startswith("old") else new, values[tier],
                      f"{{{{ site.labels.{naming[:3]}Leaf }}}}" if naming.endswith("*") else None)
        for tier, naming in case
    }
    files = {"M1": "m1.yaml", "M2": "m2.yaml", "T1": "t1.yaml", "T2": "t2.json"}
    for tier, file_name in files.items():
        if tier in data:
            target = root / "cases" / name / file_name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(data[tier]) if file_name.endswith(".json") else yaml.safe_dump(data[tier]),
                              encoding="utf-8")
    fields = {"requiredFeatures": features, "parameters": data.get("S", {}),
              "labels": {"environment": "dev", "oldLeaf": old[-1], "newLeaf": new[-1]}}
    if "P" in data:
        _write(root / "sites" / f"{name}-parent.yaml",
               {"apiVersion": "siteops/v1", "kind": "SiteTemplate", "parameters": data["P"]})
        fields["inherits"] = f"{name}-parent.yaml"
    _write(root / "sites" / f"{name}.yaml", _site(name, **fields))
    return _write(root / "manifests" / f"{name}.yaml", {
        "apiVersion": "siteops/v1", "kind": "Manifest", "name": name, "sites": [name],
        "parameters": [f"cases/{name}/{files[tier]}" for tier in ("M1", "M2") if tier in data],
        "steps": [{
            "name": "tiers", "template": "templates/tiers.template.json", "scope": "resourceGroup",
            "parameters": [f"cases/{name}/{files[tier]}" for tier in ("T1", "T2") if tier in data],
        }],
    })


def _collides(case):
    """True when a step file computes the parameter's name and another source sets the parameter under another key.

    The merged parameters then resolve two keys to one parameter, which the released merge refuses, whichever name
    each source uses. Two step files that compute the name with the same template merge as one key.
    """
    return any(
        tier[0] == "T" and naming.endswith("*")
        and any(other != tier and not (other[0] == "T" and other_naming == naming) for other, other_naming in case)
        for tier, naming in case
    )


def _prepared_parameters(plan):
    (operation,) = plan.targets[0].operations
    assert isinstance(operation.details, DeploymentOperation)
    return resolve_plan_value(operation.details.parameters, {})


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("content,path", _RENAMED)
def test_each_renamed_parameter_follows_the_tier_order_whichever_name_each_source_uses(tmp_path, content, path):
    """For every parameter the content renamed, a step file overrides the Site, the Site overrides a manifest
    file, and a later file overrides an earlier one, whichever name each source writes, and whichever name a
    manifest file, or a step file alone, computes. The template receives the value under the new name only. A step
    file that computes the name beside another source that sets the parameter stops preparation under either name,
    as the released merge stops one that computes a name another source sets."""
    assert {param.values[0] for param in _RENAMED} == set(_CONTENT), "A content renames no parameter."
    document = _CONTENT[content]()
    interface = parse_content_interface(document)
    item = next(item for item in interface.renamed if item.path == path)
    root = tmp_path / "workspace"
    _tier_workspace(root, document, interface)
    planned = []
    old, new = site_path_segments(item.path)[1:], site_path_segments(item.replacement)[1:]
    neutral = interface.listed_paths[item.replacement][1]
    pair = {bool: (True, False), int: (1, 2), str: ("first", "second")}[type(neutral)]
    for index, case in enumerate(_tier_cases()):
        # The source last in merge order wins. It holds one value and every other source the other, or with
        # several sources, every source holds the same value.
        last = max((tier for tier, _ in case), key=_TIERS.index)
        polarities = [pair, pair[::-1]] + ([(pair[0], pair[0])] if len(case) > 1 else [])
        for polarity, (winner, loser) in enumerate(polarities):
            values = {tier: winner if tier == last else loser for tier, _ in case}
            name = f"c{index}-{polarity}"
            manifest = _write_tier_case(root, name, case, old, new, values, sorted(interface.feature_names))
            planned.append((case, manifest, winner))
    orchestrator = Orchestrator(root)
    found = []
    for case, manifest, winner in planned:
        result = orchestrator.build_plan(manifest, intent=PlanIntent.EXECUTABLE)
        if result.status is not PlanStatus.PLANNED:
            details = " ".join(item.detail or "" for item in result.diagnostics)
            # Two keys that compute the name are refused, under the merge's text or, when written alike, a
            # message that names the expression once.
            same = "both resolve to the same name" in details or "More than one parameter source computes" in details
            found.append((case, "same name" if same else _codes(result)))
            continue
        parameters = {"parameters": _prepared_parameters(result.plan)}
        found.append((case, read_site_value(parameters, ("parameters", *new)),
                      read_site_value(parameters, ("parameters", *old)) is SITE_VALUE_ABSENT))
    expected = [(case, "same name") if _collides(case) else (case, winner, True) for case, _, winner in planned]
    assert [row for row, want in zip(found, expected) if row != want] == []


@pytest.mark.usefixtures("deterministic_local_tools")
def test_a_site_null_under_the_old_name_overrides_a_manifest_default(root):
    """As before the rename, a Site that sets the old name to null clears the value a manifest file gives it."""
    _write(root / "parameters" / "shared.yaml", {OLD: True})
    manifest = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    manifest["parameters"] = ["parameters/shared.yaml"]
    _write(root / "manifests" / "widget.yaml", manifest)
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: None}))
    result = Orchestrator(root).build_plan(root / "manifests" / "widget.yaml", intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert _prepared_parameters(result.plan) == {VAULT: None}


@pytest.mark.parametrize("values", [(True, True), (False, True)], ids=["equal", "different"])
@pytest.mark.parametrize("tier", ["manifest", "step", "selected step"])
@pytest.mark.parametrize("sites", [2, 0], ids=["two Sites", "no Site"])
def test_a_parameter_file_that_sets_both_names_is_refused_once(root, values, tier, sites):
    """One parameter file that sets a renamed parameter under both names is refused even with equal values, as a
    Site file is, and once however many Sites and steps read it. A file that a Site selects is read once a Site
    selects it."""
    reference = "parameters/dev-both.yaml" if tier == "selected step" else "parameters/both.yaml"
    both = _write(root / reference, {OLD: values[0], VAULT: values[1]})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    if tier == "manifest":
        document["parameters"] = [reference]
    else:
        document["steps"][0]["parameters"] = [
            "parameters/{{ site.labels.environment }}-both.yaml" if tier == "selected step" else reference,
        ]
        document["steps"].append({**document["steps"][0], "name": "widget-again"})
    manifest = _write(root / "manifests" / "widget.yaml", document)
    for number in range(sites):
        _write(root / "sites" / f"plant-{number}.yaml", _site(f"plant-{number}"))
    orchestrator = Orchestrator(root)
    empty = [] if sites else [("plan.targeting.empty", "targeting", None, "No Sites matched the specified criteria")]
    refused = [] if tier == "selected step" and not sites else [(
        "content.site-path-conflict", "parameters", both.resolve(),
        f"Parameter file {reference} sets {OLD} and its new name {VAULT}. Keep {VAULT} and remove {OLD} in that file.",
    )]
    assert [(item.code, item.subject, item.source_path, item.private_detail)
            for item in orchestrator.validate(manifest).diagnostics] == empty + refused
    if not sites:
        return
    assert orchestrator.build_plan(manifest).status is not PlanStatus.PLANNED
    loaded = orchestrator.load_manifest(manifest)
    with pytest.raises(ContentError) as raised:
        orchestrator.resolve_parameters(loaded.steps[0], orchestrator.load_site("plant-0"), loaded)
    assert raised.value.diagnostic.code == "content.site-path-conflict"


@pytest.mark.parametrize("names", [("computed", "written"), ("written", "computed"), ("computed", "computed")],
                         ids=lambda names: f"old {names[0]}, new {names[1]}")
@pytest.mark.parametrize("tier", ["manifest", "step", "selected step"])
def test_a_parameter_file_whose_names_resolve_to_both_names_is_refused(root, names, tier):
    """A name that a parameter file computes from the Site counts as the name it resolves to, so one file whose
    names resolve to both names is refused for the Site they resolve for."""
    old_name = "{{ site.labels.oldName }}" if names[0] == "computed" else OLD
    new_name = "{{ site.labels.newName }}" if names[1] == "computed" else VAULT
    reference = "parameters/dev-both.yaml" if tier == "selected step" else "parameters/both.yaml"
    both = _write(root / reference, {old_name: True, new_name: True})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    if tier == "manifest":
        document["parameters"] = [reference]
    else:
        document["steps"][0]["parameters"] = [
            "parameters/{{ site.labels.environment }}-both.yaml" if tier == "selected step" else reference,
        ]
    manifest = _write(root / "manifests" / "widget.yaml", document)
    for number in range(2):
        _write(root / "sites" / f"plant-{number}.yaml", _site(
            f"plant-{number}", labels={"environment": "dev", "oldName": OLD, "newName": VAULT}))
    orchestrator = Orchestrator(root)
    assert [(item.code, item.source_path, item.private_detail)
            for item in orchestrator.validate(manifest).diagnostics] == [(
        "content.site-path-conflict", both.resolve(),
        f"Parameter file {reference} sets {OLD} and its new name {VAULT} once its templates resolve for "
        f"Site 'plant-0'. Keep {VAULT} and remove {OLD} in that file.",
    )]
    assert orchestrator.build_plan(manifest).status is not PlanStatus.PLANNED
    loaded = orchestrator.load_manifest(manifest)
    with pytest.raises(ContentError) as raised:
        orchestrator.resolve_parameters(loaded.steps[0], orchestrator.load_site("plant-1"), loaded)
    assert raised.value.diagnostic.code == "content.site-path-conflict"


def _attach(root, manifest_level=(), step_level=(), site_parameters=None):
    """Attach YAML texts as manifest and step parameter files, in order, and write the Site."""
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    for key, texts in (("manifest", manifest_level), ("step", step_level)):
        references = []
        for index, text in enumerate(texts):
            path = root / "parameters" / f"{key}-{index}.yaml"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            references.append(f"parameters/{key}-{index}.yaml")
        if key == "manifest":
            document["parameters"] = references
        else:
            document["steps"][0]["parameters"] = references
    _write(root / "sites" / "plant-a.yaml", _site(parameters=site_parameters or {}))
    return _write(root / "manifests" / "widget.yaml", document)


@pytest.mark.usefixtures("deterministic_local_tools")
def test_an_optional_label_in_a_step_file_still_resolves_after_the_tiers_merge(root):
    """A step file's values resolve after the tiers merge, as before, so an absent optional label omits the member
    that lower tiers set."""
    _template_parameters(root, tags="object")
    manifest = _attach(root, ["tags: {environment: shared}\n"], ['tags: {environment: "{{ site.labels.missing? }}"}\n'])
    result = Orchestrator(root).build_plan(manifest, intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert _prepared_parameters(result.plan) == {"tags": {}}


def _no_renames(root):
    """Make the workspace's content rename no setting, as content from before a rename does."""
    path = root / "contracts" / "content-interface.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["deprecatedSitePaths"] = []
    _write(path, document)


def _prepared_or_refused(root, manifest):
    """The parameters that executable preparation gives the step, or the refusal text."""
    result = Orchestrator(root).build_plan(manifest, intent=PlanIntent.EXECUTABLE)
    if result.status is PlanStatus.PLANNED:
        return _prepared_parameters(result.plan)
    return "refused: " + " ".join(item.detail or "" for item in result.diagnostics)


SAME_NAME = "both resolve to the same name"


UNRESOLVED = "unresolved or unsupported template"


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("renames", [True, False], ids=["content renames a parameter", "content renames none"])
@pytest.mark.parametrize("lower", ["manifest file", "composed collection"])
def test_an_unrelated_computed_step_key_keeps_its_released_collision_refusal(root, renames, lower):
    """A step file's names resolve after the tiers merge, as in v1.0.0b7, so a name that a step file computes and
    a lower tier also sets stops executable preparation as two keys that resolve to one name, whether or not the
    content renames a parameter, and also when the lower tier composes the parameter."""
    if lower == "manifest file":
        manifest = _attach(root, ["widgetSize: 3\n"], ['"{{ site.labels.computed }}": 5\n'])
        labels = {"environment": "dev", "computed": "widgetSize"}
    else:
        manifest = _renamed_collection(root, renamed=False)
        _write(root / "parameters" / "things-step.yaml", {"{{ site.labels.computed }}": [{"name": "two"}]})
        document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        document["steps"][0]["parameters"] = ["parameters/things-step.yaml"]
        _write(manifest, document)
        labels = {"environment": "dev", "computed": "things"}
    _write(root / "sites" / "plant-a.yaml", _site(labels=labels))
    if not renames:
        _no_renames(root)
    assert Orchestrator(root).validate(manifest).diagnostics == ()
    outcome = _prepared_or_refused(root, manifest)
    assert outcome.startswith("refused: ") and SAME_NAME in outcome, outcome


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("renames", [True, False], ids=["content renames a parameter", "content renames none"])
@pytest.mark.parametrize("lower,upper,expected", [
    pytest.param(["unrelated: {obsolete: lower, shared: 0}\n"], ['unrelated: "{{ site.properties.box }}"\n'],
                 {"shared": 1, "retained": 1}, id="manifest mapping, step template"),
    pytest.param([], ['unrelated: "{{ site.properties.box }}"\n', "unrelated: {shared: 2}\n"], {"shared": 2},
                 id="step template, later step mapping"),
    pytest.param([], ["unrelated: {keep: lower}\n", 'unrelated: "{{ site.properties.box }}"\n'],
                 {"shared": 1, "retained": 1}, id="step mapping, later step template"),
])
def test_a_step_whole_object_template_replaces_lower_mapping_without_merging(root, renames, lower, upper, expected):
    """A step file's values resolve after the tiers merge, as in v1.0.0b7, so a template that gives a whole mapping
    replaces the mapping a lower source set, and a later mapping replaces the template, rather than merging member
    by member, whether or not the content renames a parameter."""
    _template_parameters(root, unrelated="object")
    manifest = _attach(root, lower, upper)
    _write(root / "sites" / "plant-a.yaml", _site(properties={"box": {"shared": 1, "retained": 1}}))
    if not renames:
        _no_renames(root)
    assert _prepared_or_refused(root, manifest) == {"unrelated": expected}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("renames,manifest_files,site_parameters,step_files,expected", [
    pytest.param(False, [], {}, ['unrelated: "prefix-{{ site.labels.missing? }}"\n', "unrelated: null\n"],
                 {"unrelated": None}, id="optional label in a string"),
    pytest.param(False, [], {}, ['unrelated: {"{{ site.labels.a }}": 1, "{{ site.labels.b }}": 2}\n',
                                 "unrelated: null\n"], {"unrelated": None}, id="two names that resolve the same"),
    pytest.param(False, [], {}, ['unrelated: {"{{ site.properties.box }}": 1}\n', "unrelated: null\n"],
                 {"unrelated": None}, id="a name that resolves to a mapping"),
    pytest.param(True, [f"{OLD}: true\n"], {VAULT: False},
                 ['unrelated: "prefix-{{ site.labels.missing? }}"\n', "unrelated: null\n"],
                 {VAULT: False, "unrelated": None}, id="optional label in a string, both names kept"),
    pytest.param(True, [f"{OLD}: true\n"], {VAULT: False},
                 ['unrelated: {"{{ site.labels.a }}": 1, "{{ site.labels.b }}": 2}\n', "unrelated: null\n"],
                 {VAULT: False, "unrelated": None}, id="two names that resolve the same, both names kept"),
    pytest.param(False, ['unrelated: "{{ site.properties.bad }}"\n'], {"unrelated": None}, [],
                 {"unrelated": None}, id="manifest value that a second pass would fail"),
    pytest.param(True, ['unrelated: "{{ site.properties.bad }}"\n'], {"unrelated": None}, [],
                 {"unrelated": None}, id="manifest value that a second pass would fail, with renames"),
])
def test_a_template_that_a_later_source_replaces_is_never_resolved(root, renames, manifest_files, site_parameters,
                                                                   step_files, expected):
    """The merged parameters resolve once, as in v1.0.0b7, so a template that cannot resolve, under a key that a
    later source replaces, never stops preparation, even when both names of a renamed parameter survive the merge."""
    _template_parameters(root, unrelated="object")
    manifest = _attach(root, manifest_files, step_files, site_parameters)
    _write(root / "sites" / "plant-a.yaml", _site(
        labels={"environment": "dev", "a": "same", "b": "same"}, parameters=site_parameters,
        properties={"box": {"shared": 1}, "bad": "prefix-{{ site.labels.missing? }}"},
    ))
    if not renames:
        _no_renames(root)
    assert _prepared_or_refused(root, manifest) == expected


# Labels and properties that compute the renamed parameter's names, once or in two passes.
_COMPUTING = {"labels": {"environment": "dev", "old": OLD, "new": VAULT},
              "properties": {"alias": "{{ site.labels.old }}"}}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("manifest_files,site_parameters,step_files,expected,refused", [
    pytest.param([], {VAULT: False}, ['"{{ site.properties.alias }}": true\n'], UNRESOLVED, False,
                 id="step over the Site's new name"),
    pytest.param([], {}, ['{"{{ site.properties.alias }}": true, "{{ site.labels.new }}": false}\n'],
                 UNRESOLVED, False, id="step file with both"),
    pytest.param(['{"{{ site.properties.alias }}": true, "{{ site.labels.new }}": false}\n'], {}, [],
                 None, True, id="manifest file with both"),
    pytest.param([f"{VAULT}: false\n", '"{{ site.properties.alias }}": true\n'], {}, [], SAME_NAME, False,
                 id="later manifest file over the new name"),
    pytest.param(['"{{ site.properties.alias }}": true\n'], {}, [], {VAULT: True}, False,
                 id="manifest file alone"),
])
def test_a_two_pass_computed_key_never_loses_its_writer_or_skips_conflict(root, manifest_files, site_parameters,
                                                                         step_files, expected, refused):
    """A name that needs two passes to resolve takes the passes the released merge gives it: a step file's
    resolves once, so it stays a template and stops preparation, and a manifest file's resolves twice, so it is the
    name it becomes, refused beside the other name in its own file or in another source, and settled alone."""
    manifest = _attach(root, manifest_files, step_files, site_parameters)
    _write(root / "sites" / "plant-a.yaml", _site(parameters=site_parameters, **_COMPUTING))
    codes = _codes(Orchestrator(root).validate(manifest))
    assert codes == (["content.site-path-conflict"] if refused else [])
    outcome = _prepared_or_refused(root, manifest)
    if isinstance(expected, dict):
        assert outcome == expected
    else:
        assert outcome.startswith("refused: ") and (expected is None or expected in outcome), outcome


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("lower,step_files,expected", [
    pytest.param({"site": {OLD: True}}, ['"{{ site.labels.old }}": false\n'], SAME_NAME, id="Site old, step old"),
    pytest.param({"site": {VAULT: False}}, ['"{{ site.labels.old }}": true\n'], SAME_NAME, id="Site new, step old"),
    pytest.param({"site": {OLD: True}}, ['"{{ site.labels.new }}": false\n'], SAME_NAME, id="Site old, step new"),
    pytest.param({"site": {VAULT: False}}, ['"{{ site.labels.new }}": true\n'], SAME_NAME, id="Site new, step new"),
    pytest.param({"manifest": [f"{OLD}: true\n"]}, ['"{{ site.labels.new }}": false\n'], SAME_NAME,
                 id="manifest old, step new"),
    pytest.param({}, [f"{VAULT}: true\n", '"{{ site.labels.old }}": false\n'], SAME_NAME,
                 id="earlier step new, step old"),
    pytest.param({}, ['"{{ site.labels.old }}": true\n', '"{{ site.labels.old }}": false\n'], {VAULT: False},
                 id="two step files, one template"),
    pytest.param({}, ['"{{ site.labels.old }}": false\n'], {VAULT: False}, id="step file alone"),
])
def test_a_computed_step_key_colliding_with_any_lower_tier_is_spelling_invariant(root, lower, step_files, expected):
    """A step file that computes a renamed parameter's name, beside another source that sets the parameter, stops
    preparation whichever name each of them uses, as the released merge stops one that computes the name another
    source sets. Two step files that compute it with the same template merge as one key, and a step file alone
    settles under the new name."""
    manifest = _attach(root, lower.get("manifest", []), step_files, lower.get("site"))
    _write(root / "sites" / "plant-a.yaml", _site(parameters=lower.get("site", {}), **_COMPUTING))
    outcome = _prepared_or_refused(root, manifest)
    if isinstance(expected, dict):
        assert outcome == expected
    else:
        assert outcome.startswith("refused: ") and expected in outcome, outcome


@pytest.mark.usefixtures("deterministic_local_tools")
def test_a_yaml_pairs_value_meets_preparation_as_without_a_rename(root):
    """A value that YAML loads as pairs, whose members are tuples, meets preparation the same whether or not the
    content renames a parameter, so the origins that the settle follows never stand in for a value."""
    _template_parameters(root, unrelated="array")
    manifest = _attach(root, [], ["unrelated: !!pairs [{a: 1}, {b: 2}]\n"])
    renamed = _prepared_or_refused(root, manifest)
    _no_renames(root)
    assert renamed == _prepared_or_refused(root, manifest)


def _template_parameters(root, **parameters):
    """Declare more parameters in the example template, each nullable."""
    path = root / "templates" / "widget.template.json"
    template = json.loads(path.read_text(encoding="utf-8"))
    template["parameters"].update({name: {"type": kind, "nullable": True} for name, kind in parameters.items()})
    path.write_text(json.dumps(template), encoding="utf-8")


NEVER = "{{ site.labels.never? }}"


def _renamed_collection(root, where=None, data=None, governed="things", renamed=True, sites=("plant-a",),
                        missing_source=False):
    """A Manifest that composes `governed` from a resource set, in content that renames oldThings to things and
    oldLegacy to legacyMode unless `renamed` is false, with `data` in a manifest file, a resource set, a static or a
    selected step file, or the Site, as `where` says."""
    if renamed:
        _interface(root, {"parameters.things": "none", "parameters.legacyMode": "none"},
                   [("parameters.oldThings", "parameters.things"), ("parameters.oldLegacy", "parameters.legacyMode")])
    _template_parameters(root, things="array", legacyMode="string")
    _write(root / "contracts" / "things.yaml", {
        "apiVersion": "siteops/v1", "kind": "ParameterComposition", "name": "things",
        "collections": {"things": {"path": governed, "identity": {"name": "name"}}},
    })
    _write(root / "parameters" / "sets" / "one.yaml", {governed: [{"name": "one"}]})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["parameterCompositions"] = ["contracts/things.yaml"]
    document["parameters"] = [{"path": "parameters/sets/one.yaml", "collections": ["things"]}]
    if missing_source:
        document["parameters"].append("parameters/missing.yaml")
    if where == "manifest":
        _write(root / "parameters" / "file.yaml", data)
        document["parameters"].append("parameters/file.yaml")
    elif where == "resource set":
        _write(root / "parameters" / "sets" / "file.yaml", data)
        document["parameters"].append({"path": "parameters/sets/file.yaml", "collections": ["things"]})
    elif where == "step":
        _write(root / "parameters" / "file.yaml", data)
        document["steps"][0]["parameters"] = ["parameters/file.yaml"]
    elif where == "selected step":
        _write(root / "parameters" / "file-dev.yaml", data)
        document["steps"][0]["parameters"] = ["parameters/file-{{ site.labels.environment }}.yaml"]
    if not sites:
        document.pop("selector", None)
        document["sites"] = []
    for name in sites:
        _write(root / "sites" / f"{name}.yaml", _site(
            name, parameters=data if where == "site" else {}, requiredFeatures=[FEATURE],
            labels={"environment": "dev", "flagName": "oldThings", "aliasLabel": "oldThings"},
            properties={"alias": "{{ site.labels.aliasLabel }}", "opt": NEVER}))
    return _write(root / "manifests" / "widget.yaml", document)


@pytest.mark.parametrize("where,data,options", [
    pytest.param("manifest", {"oldThings": [{"name": "two"}]}, {}, id="manifest file, old name"),
    pytest.param("manifest", {"oldThings": NEVER}, {}, id="manifest file, old name left out"),
    pytest.param("manifest", {"{{ site.labels.flagName }}": NEVER}, {}, id="manifest file, first-pass old name left out"),
    pytest.param("manifest", {"{{ site.properties.alias }}": "{{ site.properties.opt }}"}, {},
                 id="manifest file, second-pass old name left out"),
    pytest.param("resource set", {"oldThings": [{"name": "three"}]}, {}, id="resource set under the old name"),
    pytest.param("step", {"oldThings": NEVER}, {}, id="step file, old name left out"),
    pytest.param("step", {"{{ site.labels.flagName }}": NEVER}, {}, id="step file, computed old name left out"),
    pytest.param("selected step", {"oldThings": NEVER}, {}, id="selected step file, old name left out"),
    pytest.param("site", {"oldThings": [{"name": "two"}]}, {}, id="Site, old name"),
    pytest.param("step", {"oldThings": [{"name": "two"}]}, {"sites": ()}, id="no Sites"),
    pytest.param("step", {"oldThings": [{"name": "two"}]}, {"sites": ("plant-a", "plant-b")}, id="two Sites"),
    pytest.param("step", {"oldThings": [{"name": "two"}]}, {"missing_source": True}, id="a manifest source error"),
    pytest.param(None, None, {"governed": "oldThings"}, id="the contract governs the old name"),
    pytest.param("step", {"oldThings": [{"name": "two"}], "oldLegacy": "kept"}, {},
                 id="an unrefused rename in the same file"),
])
def test_a_manifest_whose_contract_governs_a_renamed_parameter_is_refused_once(root, caplog, where, data, options):
    """A composed collection keeps one name. A Manifest whose composition contract governs a parameter that the
    content renames, under either name, is refused once with `composition.invalid` on every route, with no Sites,
    one or several, and no parameter file warns for that rename. A file's other renames still warn."""
    manifest = _renamed_collection(root, where, data, **options)
    orchestrator = Orchestrator(root)
    with caplog.at_level(logging.WARNING, logger="siteops"):
        result = orchestrator.validate(manifest)
    refused = [item for item in result.diagnostics if item.code == "composition.invalid"]
    assert len(refused) == 1, result.diagnostics
    assert "A composed collection keeps one name" in refused[0].private_detail
    warned = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Parameter file")]
    assert [message for message in warned if "oldThings" in message] == []
    assert len([message for message in warned if "oldLegacy" in message]) == (1 if data and "oldLegacy" in data else 0)
    if options.get("sites", ("plant-a",)):
        assert "composition.invalid" in _codes(orchestrator.build_plan(manifest, intent=PlanIntent.EXECUTABLE))
        assert orchestrator.build_plan(manifest).status is not PlanStatus.PLANNED
        loaded = orchestrator.load_manifest(manifest)
        with pytest.raises(ContentError, match="A composed collection keeps one name"):
            orchestrator.resolve_parameters(loaded.steps[0], orchestrator.load_site("plant-a"), loaded)


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("case", ["a composed collection that the content does not rename",
                                  "a renamed parameter in a Manifest that composes nothing"])
def test_a_renamed_parameter_beside_composition_prepares_as_before(root, case):
    """The refusal reaches only a Manifest whose contract governs the renamed parameter."""
    if case == "a composed collection that the content does not rename":
        manifest = _renamed_collection(root, "step", {OLD: True}, renamed=False)
        expected = {VAULT: True, "things": [{"name": "one"}]}
    else:
        _interface(root, {"parameters.things": "none"}, [("parameters.oldThings", "parameters.things")])
        _template_parameters(root, things="array")
        manifest = _attach(root, ["oldThings: [{name: two}]\n"])
        _write(root / "sites" / "plant-a.yaml", _site(requiredFeatures=[FEATURE]))
        expected = {"things": [{"name": "two"}]}
    assert _codes(Orchestrator(root).validate(manifest)) == []
    assert _warnings(lambda: Orchestrator(root).validate(manifest)) == [(PARAMETER_PATH_RENAMED, "parameters", 1)]
    assert _prepared_or_refused(root, manifest) == expected


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("lower", ["newFlag", "oldFlag"], ids=["lower new name", "one name"])
def test_an_omitted_optional_label_member_replaces_a_lower_value_under_either_name(root, lower):
    """A later file's member under either name replaces what a lower tier set, and an absent optional label then
    leaves it out, so the computed step name that resolves to the old name gives the value, as under one name."""
    manifest = _attach(root, [f"{lower}: false\n"], ['"{{ site.labels.old }}": true\n',
                                                     'oldFlag: "{{ site.labels.missing? }}"\n'])
    _interface(root, {"parameters.newFlag": False}, [("parameters.oldFlag", "parameters.newFlag")])
    _template_parameters(root, oldFlag="bool", newFlag="bool")
    _write(root / "sites" / "plant-a.yaml", _site(labels={"environment": "dev", "old": "oldFlag"}))
    assert _prepared_or_refused(root, manifest) == {"newFlag": True}


def _bar(root, renamed=("parameters.oldFlag", "parameters.newFlag", False), m=(), s=None, t=()):
    """A Manifest whose step `widget` merges the manifest files `m`, the Site parameters `s` and the step files `t`,
    with content that renames `renamed[0]` to `renamed[1]`."""
    old, new, neutral = renamed
    _interface(root, {new: neutral}, [(old, new)])
    parameters = {"newFlag": "bool", "newBox": "object", "things": "array", "oldFlag": "bool", "oldBox": "object"}
    (root / "templates" / "widget.json").write_text(json.dumps({
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {key: {"type": kind, "nullable": True} for key, kind in parameters.items()},
        "resources": [],
    }), encoding="utf-8")
    for level, texts in (("m", m), ("t", t)):
        for index, data in enumerate(texts):
            _write(root / "parameters" / f"{level}-{index}.yaml", data)
    steps = [{"name": "widget", "template": "templates/widget.json", "scope": "resourceGroup",
              "parameters": [f"parameters/t-{index}.yaml" for index in range(len(t))]}]
    _write(root / "sites" / "plant-a.yaml", _site(parameters=s or {}, requiredFeatures=[FEATURE]))
    return _write(root / "manifests" / "bar.yaml", {
        "apiVersion": "siteops/v1", "kind": "Manifest", "name": "bar", "sites": ["plant-a"],
        "parameters": [f"parameters/m-{index}.yaml" for index in range(len(m))], "steps": steps,
    })


def _warnings(run):
    with recording_warnings() as recorder:
        run()
    return [(document["code"], document.get("subject"), document.get("occurrences", 1))
            for document in recorder.documents() if document["code"] == PARAMETER_PATH_RENAMED]


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("arguments,count", [
    pytest.param(dict(m=[{"oldFlag": True}]), 1, id="manifest file"),
    pytest.param(dict(t=[{"oldFlag": True}]), 1, id="step file"),
    pytest.param(dict(m=[{"oldFlag": True}], t=[{"oldFlag": False}]), 2, id="both levels"),
    pytest.param(dict(m=[{"{{ site.labels.old }}": True}]), 1, id="computed manifest name"),
    pytest.param(dict(t=[{"{{ site.labels.old }}": True}]), 1, id="computed step name"),
])
def test_a_parameter_file_with_an_old_name_warns_once_per_file_on_every_route(root, arguments, count):
    manifest = _bar(root, **arguments)
    _write(root / "sites" / "plant-a.yaml", _site(labels={"environment": "dev", "old": "oldFlag"},
                                                  requiredFeatures=[FEATURE]))
    expected = [(PARAMETER_PATH_RENAMED, "parameters", count)]
    orchestrator = Orchestrator(root, executor=_executor())
    assert _warnings(lambda: orchestrator.validate(manifest)) == expected
    # One Orchestrator warns once for each file and name, so a plan after validation adds none.
    assert _warnings(lambda: orchestrator.build_plan(manifest, intent=PlanIntent.EXECUTABLE)) == []
    assert _warnings(lambda: Orchestrator(root).build_plan(manifest, intent=PlanIntent.DESCRIBE)) == expected
    assert _warnings(lambda: Orchestrator(root, executor=_executor()).deploy(manifest)) == expected


def test_a_plain_plan_shows_the_parameter_file_warning(root, monkeypatch, capsys):
    _bar(root, m=[{"oldFlag": True}])
    assert _inputs(monkeypatch, "-w", str(root), "plan", "manifests/bar.yaml", "--describe") == 0
    assert (f"Warning: Parameter file parameters/m-0.yaml sets oldFlag, renamed newFlag. {STILL} {WHEN}, use the new "
            "name in that file.") in " ".join(capsys.readouterr().out.split())


@pytest.mark.usefixtures("deterministic_local_tools")
def test_resolving_one_step_warns_for_an_old_name_its_file_computes(root):
    manifest = _bar(root, t=[{"{{ site.labels.old }}": True}])
    _write(root / "sites" / "plant-a.yaml", _site(labels={"environment": "dev", "old": "oldFlag"},
                                                  requiredFeatures=[FEATURE]))
    orchestrator = Orchestrator(root)
    loaded = orchestrator.load_manifest(manifest)
    assert _warnings(lambda: orchestrator.resolve_parameters(
        loaded.steps[0], orchestrator.load_site("plant-a"), loaded)) == [(PARAMETER_PATH_RENAMED, "parameters", 1)]


def test_a_static_parameter_file_warns_with_no_site_selected(root):
    manifest = _bar(root, m=[{"oldFlag": True}])
    document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    document["sites"] = ["missing"]
    _write(manifest, document)
    assert _warnings(lambda: Orchestrator(root).validate(manifest)) == [(PARAMETER_PATH_RENAMED, "parameters", 1)]


def test_a_refused_parameter_file_does_not_also_warn(root):
    manifest = _bar(root, t=[{"oldFlag": True, "newFlag": True}])
    assert _warnings(lambda: Orchestrator(root).validate(manifest)) == []


def test_the_parameter_file_warning_is_local_or_redacted(root, monkeypatch, caplog):
    manifest = _bar(root, m=[{"oldFlag": True}])
    with caplog.at_level(logging.WARNING, logger="siteops"):
        Orchestrator(root).validate(manifest)
    assert [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()] == [
        f"Parameter file parameters/m-0.yaml sets oldFlag, renamed newFlag. {STILL} {WHEN}, use the new name in "
        "that file."]
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="siteops"):
        Orchestrator(root).validate(manifest)
    (message,) = [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()]
    assert "m-0.yaml" not in message and "requiredFeatures" not in message
    assert message.startswith("A parameter file uses a parameter name that the selected content renamed.")


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("command", [["validate"], ["plan", "--describe"], ["plan"]])
def test_the_published_parameter_file_warning_carries_registry_text(root, monkeypatch, capsys, command):
    _bar(root, m=[{"oldFlag": True}])
    code = _inputs(monkeypatch, "-w", str(root), *command[:1], "manifests/bar.yaml", *command[1:], "--output", "json")
    document = json.loads(capsys.readouterr().out)
    (record,) = [item for item in document["diagnostics"] if item["code"] == PARAMETER_PATH_RENAMED]
    entry = public_entry(REGISTRY[PARAMETER_PATH_RENAMED].member, "parameters")
    assert (record["subject"], record["summary"], record["guidance"]) == ("parameters", entry.summary, entry.guidance)
    assert "requiredFeatures" not in entry.guidance
    assert code in (0, 1)


def _for_each_sets(root, parent=None, own=None, local=None):
    """A Manifest that composes one resource set for each name in the Site property `sets`, which the content
    renamed from `oldSets`."""
    _interface(root, {"properties.sets": "none"}, [("properties.oldSets", "properties.sets")])
    _template_parameters(root, things="array")
    _write(root / "contracts" / "things.yaml", {
        "apiVersion": "siteops/v1", "kind": "ParameterComposition", "name": "things",
        "collections": {"things": {"path": "things", "identity": {"name": "name"}}},
    })
    _write(root / "parameters" / "sets" / "one.yaml", {"things": [{"name": "one"}]})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["parameterCompositions"] = ["contracts/things.yaml"]
    document["parameters"] = [{"path": "parameters/sets/{{ item }}.yaml", "forEach": "{{ site.properties.sets }}",
                               "collections": ["things"]}]
    fields = {"requiredFeatures": [FEATURE], "properties": own or {}}
    if parent is not None:
        _write(root / "sites" / "fleet.yaml", {"apiVersion": "siteops/v1", "kind": "SiteTemplate",
                                               "properties": parent})
        fields["inherits"] = "fleet.yaml"
    _write(root / "sites" / "plant-a.yaml", _site(**fields))
    if local is not None:
        _write(root / "sites.local" / "plant-a.yaml", {"properties": local})
    return _write(root / "manifests" / "widget.yaml", document)


@pytest.mark.parametrize("files,origin", [
    pytest.param(dict(own={"oldSets": ["one"]}), "sites/plant-a.yaml", id="the Site"),
    pytest.param(dict(parent={"oldSets": ["one"]}), "sites/fleet.yaml", id="its parent"),
    pytest.param(dict(parent={"oldSets": ["two"]}, local={"oldSets": ["one"]}), "sites.local/plant-a.yaml",
                 id="its overlay"),
])
def test_a_for_each_on_a_renamed_property_names_the_file_that_set_it(root, files, origin):
    manifest = _for_each_sets(root, **files)
    result = Orchestrator(root).build_plan(manifest, intent=PlanIntent.DESCRIBE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert [source.selected_by for source in result.plan.targets[0].composition.sources] == [origin]


@pytest.mark.parametrize("old,new", [
    ("parameters.oldBox.val", "parameters.newBox.val"),
    ("parameters.oldBox.val", "parameters.newVal"),
    ("parameters.oldVal", "parameters.newBox.val"),
])
def test_a_parameter_rename_names_top_level_parameters(old, new):
    """The parameter tiers carry a rename in each file before they merge, which gives the merge under one name only
    for a top-level parameter, so the content interface refuses a nested parameter rename when it loads."""
    document = {
        "apiVersion": "siteops/v1", "kind": "ContentInterface",
        "features": [{"name": FEATURE, "sitePaths": {new: "standard"}}],
        "deprecatedSitePaths": [{"path": old, "replacement": new}],
    }
    with pytest.raises(ContentInterfaceError) as raised:
        parse_content_interface(document)
    assert f"{old} and its replacement must each name a top-level parameter" in str(raised.value)


def test_a_nested_site_property_rename_still_loads():
    document = {
        "apiVersion": "siteops/v1", "kind": "ContentInterface",
        "features": [{"name": FEATURE, "sitePaths": {"properties.newBox.val": "standard"}}],
        "deprecatedSitePaths": [{"path": "properties.oldBox.val", "replacement": "properties.newBox.val"}],
    }
    assert [item.path for item in parse_content_interface(document).renamed] == ["properties.oldBox.val"]


def _one_name(texts):
    """The same parameter files with the renamed parameter under its old name only, as a v1.0.0b7 file writes it."""
    return [text.replace("newFlag", "oldFlag") for text in texts]


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("lower,site,upper", [
    pytest.param(["oldFlag: {a: 1}\n"], None, ["newFlag: {b: 2}\n"], id="manifest old mapping, step new mapping"),
    pytest.param(["newFlag: {a: 1}\n"], {"oldFlag": {"b": 2}}, [], id="manifest new mapping, Site old mapping"),
    pytest.param(["oldFlag: {a: 1}\n"], {"newFlag": False}, ["oldFlag: {b: 2}\n"], id="mapping, value, mapping"),
    pytest.param(["oldFlag: false\n"], None, ['newFlag: "{{ site.labels.missing? }}"\n'],
                 id="an optional label leaves out the other name"),
    pytest.param(["oldFlag: true\n"], None, ['oldFlag: "{{ site.labels.missing? }}"\n'], id="optional, one name"),
    pytest.param(["oldFlag: null\n"], {"newFlag": True}, [], id="manifest null, Site new"),
])
def test_a_renamed_parameter_merges_as_one_setting_whichever_name_each_file_uses(root, lower, site, upper):
    """Each file carries the rename before the tiers merge, so mappings under either name merge, and a later value
    or omission replaces an earlier one, exactly as when every file uses one name."""
    manifest = _attach(root, lower, upper)
    _interface(root, {"parameters.newFlag": False}, [("parameters.oldFlag", "parameters.newFlag")])
    _template_parameters(root, oldFlag="object", newFlag="object")
    _write(root / "sites" / "plant-a.yaml", _site(parameters=site or {}, requiredFeatures=[FEATURE]))
    prepared = _prepared_or_refused(root, manifest)
    one_name = _attach(root, _one_name(lower), _one_name(upper))
    _write(root / "sites" / "plant-a.yaml", _site(
        parameters={"oldFlag": value for value in (site or {}).values()}, requiredFeatures=[FEATURE]))
    assert prepared == _prepared_or_refused(root, one_name)


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("old_site,new_value,expected", [
    (False, True, True), (True, False, False),
], ids=["shared false, Site true", "shared true, Site false"])
def test_a_site_value_overrides_a_shared_old_name_under_either_name_and_from_python(root, old_site, new_value,
                                                                                     expected):
    """The reviewer's case: a shared manifest file keeps the old name, and the Site's value wins whichever name the
    Site uses, also for a Site that typed answers build in Python under the new name."""
    _write(root / "parameters" / "shared.yaml", {OLD: not expected})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["parameters"] = ["parameters/shared.yaml"]
    manifest = _write(root / "manifests" / "widget.yaml", document)
    for parameters in ({OLD: expected}, {VAULT: expected}):
        _write(root / "sites" / "plant-a.yaml", _site(parameters=parameters, requiredFeatures=[FEATURE]))
        assert _prepared_or_refused(root, manifest) == {VAULT: expected}
    typed = Site("plant-typed", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                 labels={"environment": "dev"}, parameters={VAULT: expected}, required_features=(FEATURE,))
    result = Orchestrator(root).build_plan(manifest, intent=PlanIntent.EXECUTABLE, sites=[typed])
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert _prepared_parameters(result.plan) == {VAULT: expected}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("computed", [OLD, VAULT], ids=["computes the old name", "computes the new name"])
@pytest.mark.parametrize("lower,authored", [
    pytest.param({"m": [{OLD: False}]}, OLD, id="manifest old name"),
    pytest.param({"s": {VAULT: False}}, VAULT, id="Site new name"),
    pytest.param({"s": {OLD: False}}, OLD, id="Site old name"),
    pytest.param({"m": [{OLD: False}], "s": {VAULT: True}}, VAULT, id="manifest old name, Site new name"),
])
def test_a_computed_step_name_beside_another_source_names_each_key_as_written(root, lower, authored, computed):
    """A step file's computed name that resolves to either name of a setting another source sets is refused as the
    merge refuses two keys that resolve to one name, naming the keys as their files wrote them."""
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    _write(root / "parameters" / "computed.yaml", {"{{ site.labels.name }}": True})
    _write(root / "parameters" / "lower.yaml", lower.get("m", [{}])[0])
    document["parameters"] = ["parameters/lower.yaml"] if "m" in lower else []
    document["steps"][0]["parameters"] = ["parameters/computed.yaml"]
    manifest = _write(root / "manifests" / "widget.yaml", document)
    _write(root / "sites" / "plant-a.yaml", _site(
        labels={"environment": "dev", "name": computed}, parameters=lower.get("s", {}), requiredFeatures=[FEATURE]))
    assert (f"Parameter names '{authored}' and '{{{{ site.labels.name }}}}' both resolve to the same name. Rename one, "
            "since keeping either would drop the other.") in _prepared_or_refused(root, manifest)


def _step_files(root, files, labels, properties=None):
    """Step parameter files for the example step, in order, with a Site whose labels name the parameters."""
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["steps"][0]["parameters"] = []
    for index, data in enumerate(files):
        _write(root / "parameters" / f"step-{index}.yaml", data)
        document["steps"][0]["parameters"].append(f"parameters/step-{index}.yaml")
    _template_parameters(root, unrelated="object")
    _write(root / "sites" / "plant-a.yaml", _site(
        labels={"environment": "dev", **labels}, properties=properties or {}, requiredFeatures=[FEATURE]))
    return _write(root / "manifests" / "widget.yaml", document)


@pytest.mark.usefixtures("deterministic_local_tools")
def test_validate_reads_only_a_step_files_names_so_an_unrelated_value_hides_no_warning(root):
    """S6a: validate resolves a step file's top-level names only, so a value that a later file replaces, and that
    could not resolve on its own, hides neither the computed old name's warning nor the plan."""
    manifest = _step_files(root, [{"{{ site.labels.old }}": True, "unrelated": {"{{ site.properties.aList }}": 1}},
                                  {"unrelated": None}], {"old": OLD}, {"aList": ["x"]})
    assert _warnings(lambda: Orchestrator(root).validate(manifest)) == [(PARAMETER_PATH_RENAMED, "parameters", 1)]
    assert _prepared_or_refused(root, manifest) == {VAULT: True, "unrelated": None}


@pytest.mark.usefixtures("deterministic_local_tools")
def test_one_step_file_whose_names_give_both_names_is_refused_beside_an_unrelated_value(root):
    """S6b: one file that writes the old name and computes the new one is refused by validate, without a warning,
    and by a direct `resolve_parameters`, whatever its unrelated values hold."""
    manifest = _step_files(root, [
        {OLD: True, "{{ site.labels.new }}": False, "unrelated": {"{{ site.properties.aList }}": 1}},
        {VAULT: True, "unrelated": None},
    ], {"new": VAULT}, {"aList": ["x"]})
    orchestrator = Orchestrator(root)
    warnings = _warnings(lambda: setattr(orchestrator, "result", orchestrator.validate(manifest)))
    assert ([item.code for item in orchestrator.result.diagnostics], warnings) == (["content.site-path-conflict"], [])
    loaded = orchestrator.load_manifest(manifest)
    with pytest.raises(ContentError) as raised:
        orchestrator.resolve_parameters(loaded.steps[0], orchestrator.load_site("plant-a"), loaded)
    assert raised.value.diagnostic.code == "content.site-path-conflict"


def test_a_static_step_file_refused_for_a_computed_name_does_not_warn_first(root):
    """S7: the file's literal old name warns only once no Site refuses the file."""
    manifest = _step_files(root, [{OLD: True, "{{ site.labels.new }}": False}], {"new": VAULT})
    orchestrator = Orchestrator(root)
    warnings = _warnings(lambda: setattr(orchestrator, "result", orchestrator.validate(manifest)))
    assert ([item.code for item in orchestrator.result.diagnostics], warnings) == (["content.site-path-conflict"], [])


def test_a_shared_file_that_one_site_refuses_warns_for_no_site(root):
    """N5: one Site's names pass, another Site's give both names, so the file is refused and warns for neither."""
    _write(root / "parameters" / "shared.yaml", {OLD: True, "{{ site.labels.name }}": False})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["parameters"] = ["parameters/shared.yaml"]
    manifest = _write(root / "manifests" / "widget.yaml", document)
    _template_parameters(root, other="bool")
    _write(root / "sites" / "plant-a.yaml", _site(labels={"environment": "dev", "name": "other"}))
    _write(root / "sites" / "plant-b.yaml", _site("plant-b", labels={"environment": "dev", "name": VAULT}))
    orchestrator = Orchestrator(root)
    warnings = _warnings(lambda: setattr(orchestrator, "result", orchestrator.validate(manifest)))
    assert ([item.code for item in orchestrator.result.diagnostics], warnings) == (["content.site-path-conflict"], [])


@pytest.mark.parametrize("both", [
    pytest.param({OLD: True, VAULT: True, "widgetName": "x-{{ site.labels.missing? }}"}, id="a value that cannot resolve"),
    pytest.param({OLD: True, VAULT: "{{ site.labels.missing? }}"}, id="an absent optional label under one name"),
])
def test_a_file_that_writes_both_names_is_refused_before_its_values_resolve(root, both):
    """A1: one file that writes both names is refused as written, before any value resolves, so neither a value
    that cannot resolve nor an optional label that leaves one name out hides the refusal."""
    _write(root / "parameters" / "both.yaml", both)
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["parameters"] = ["parameters/both.yaml"]
    manifest = _write(root / "manifests" / "widget.yaml", document)
    _write(root / "sites" / "plant-a.yaml", _site())
    assert [item.code for item in Orchestrator(root).validate(manifest).diagnostics] == ["content.site-path-conflict"]


@pytest.mark.parametrize("interface", ["none", "label rename only"])
def test_validate_resolves_no_parameter_name_for_content_that_renames_no_parameter(root, interface, monkeypatch):
    """S8: with no parameter rename, validate reads parameter files as before, resolving none of their names."""
    if interface == "none":
        (root / "contracts" / "content-interface.yaml").unlink()
    else:
        _no_renames(root)
        _interface(root, {"labels.widgetTier": "basic"}, [("labels.tier", "labels.widgetTier")])
    _write(root / "parameters" / "step.yaml", {"widgetName": "{{ site.name }}", "{{ site.labels.environment }}": 1})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["steps"][0]["parameters"] = ["parameters/step.yaml"]
    manifest = _write(root / "manifests" / "widget.yaml", document)
    _write(root / "sites" / "plant-a.yaml", _site())
    calls = []
    original = Orchestrator._resolve_template_strings

    def counted(self, value, *arguments, **options):
        calls.append(value)
        return original(self, value, *arguments, **options)

    monkeypatch.setattr(Orchestrator, "_resolve_template_strings", counted)
    Orchestrator(root).validate(manifest)
    assert [value for value in calls if "widgetName" in str(value) or "site.labels.environment" in str(value)] == []


LISTED = "{{ site.properties.names }}"
LEFT_OUT = "{{ site.labels.missing? }}"


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("m,t,prepared", [
    pytest.param([{LISTED: True}], [], None, id="manifest file, list"),
    pytest.param([{"{{ site.properties.box }}": True}], [], None, id="manifest file, mapping"),
    pytest.param([], [{LISTED: True}], None, id="step file, list"),
    pytest.param([], [{LISTED: 1}, {LISTED: LEFT_OUT}], {}, id="step file, list a later optional label leaves out"),
    pytest.param([], [{"{{ site.labels.old }}": True, LISTED: 1}, {LISTED: LEFT_OUT}], {"newFlag": True},
                 id="the same beside a computed old name"),
])
def test_a_parameter_name_that_resolves_to_a_list_or_mapping_is_read_as_for_content_that_renames_none(
        root, m, t, prepared):
    """A key whose template resolves to a list or a mapping cannot be a name. With a parameter rename, validate and
    plan read it as they do for content that renames no parameter: refused with `content.invalid-type`, or, where
    a later optional label leaves the member out, planned as in v1.0.0b7, never failing on it."""
    outcomes = []
    for renames in (False, True):
        manifest = _bar(root, m=m, t=t)
        if not renames:
            _no_renames(root)
        _write(root / "sites" / "plant-a.yaml", _site(
            labels={"environment": "dev", "old": "oldFlag"}, properties={"names": ["one"], "box": {"a": "b"}},
            requiredFeatures=[FEATURE]))
        outcomes.append((_codes(Orchestrator(root).validate(manifest)),
                         _codes(Orchestrator(root).build_plan(manifest, intent=PlanIntent.EXECUTABLE))))
    assert outcomes[1] == outcomes[0]
    if prepared is None:
        assert "content.invalid-type" in outcomes[0][1]
    else:
        assert _prepared_or_refused(root, manifest) == prepared


def test_the_name_reader_gives_only_string_names(root):
    """A key that is not a string, or whose template resolves to a list or a mapping, gives no name, so no reader
    of names can hash one, and a reader given one ignores it. The merge refuses such a template with
    `content.invalid-type`."""
    site = Site("plant-typed", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                labels={"environment": "dev", "old": "oldFlag"}, properties={"names": ["one"], "box": {"a": "b"}})
    names = Orchestrator(root)._top_level_parameter_keys(
        {LISTED: 1, "{{ site.properties.box }}": 2, 3: 4, "{{ site.labels.old }}": 5, "plain": 6}, site)
    assert names == {"{{ site.labels.old }}": "oldFlag", "plain": "plain"}
    interface = Orchestrator(root).content_interface()
    assert site_admission.renamed_parameter_conflicts([["one"], {"a": "b"}, OLD], interface, "p.yaml") == ()


def test_validate_reads_the_manifest_tier_once_for_each_site_when_the_content_renames_no_parameter(root, monkeypatch):
    """With no parameter rename, validate reads the manifest parameter tier once for each Site, as before."""
    _no_renames(root)
    _write(root / "sites" / "plant-a.yaml", _site())
    calls = {"tier": 0, "resolve": 0}
    tier, resolve = Orchestrator._manifest_parameter_tier, Orchestrator._resolve_manifest_parameters

    def counted_tier(self, *arguments, **options):
        calls["tier"] += 1
        return tier(self, *arguments, **options)

    def counted_resolve(self, *arguments, **options):
        calls["resolve"] += 1
        return resolve(self, *arguments, **options)

    monkeypatch.setattr(Orchestrator, "_manifest_parameter_tier", counted_tier)
    monkeypatch.setattr(Orchestrator, "_resolve_manifest_parameters", counted_resolve)
    assert _codes(Orchestrator(root).validate(root / "manifests" / "widget.yaml")) == []
    assert calls == {"tier": 1, "resolve": 1}


_PASS_SITE = dict(
    labels={"environment": "dev", "old": "oldFlag", "new": "newFlag"},
    properties={"opt": "{{ site.labels.absent? }}", "aliasOld": "{{ site.labels.old }}",
                "aliasNew": "{{ site.labels.new }}", "p2list": "{{ site.properties.arr }}", "arr": ["a", "b"]},
    requiredFeatures=[FEATURE])
SECOND_OLD = '"{{ site.properties.aliasOld }}"'
LEFT_OUT_LATER = '"{{ site.properties.opt }}"'


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("text,validated,warned,planned", [
    pytest.param(f"newFlag: {LEFT_OUT_LATER}\n{SECOND_OLD}: true\n", [], 1, {"newFlag": True},
                 id="new name left out in the second pass"),
    pytest.param(f"newFlag: true\n{SECOND_OLD}: {LEFT_OUT_LATER}\n", [], 0, {"newFlag": True},
                 id="second-pass old name left out"),
    pytest.param(f'"{{{{ site.labels.old }}}}": {LEFT_OUT_LATER}\n', [], 0, {},
                 id="first-pass old name left out in the second pass"),
    pytest.param(f'oldFlag: {LEFT_OUT_LATER}\n"{{{{ site.properties.aliasNew }}}}": true\n', [], 0,
                 {"newFlag": True}, id="literal old name left out beside a second-pass new name"),
    pytest.param('"{{ site.labels.old }}": true\n', [], 1, {"newFlag": True}, id="first-pass old name"),
    pytest.param("oldFlag: true\n", [], 1, {"newFlag": True}, id="literal old name"),
    pytest.param('"{{ site.properties.p2list }}": true\n', [], 0, "content.invalid-type",
                 id="second-pass list"),
    pytest.param(f'"{{{{ site.properties.p2list }}}}": {LEFT_OUT_LATER}\n', [], 0, {},
                 id="second-pass list left out"),
    pytest.param(f'newFlag: true\n{SECOND_OLD}: true\nbad: "x-{{{{ site.labels.environment? }}}}"\n',
                 ["content.other"], 0, "content.other", id="first-pass error before both names in the second pass"),
    pytest.param(f"newFlag: true\n{SECOND_OLD}: true\n", ["content.site-path-conflict"], 0,
                 "content.site-path-conflict", id="both names in the second pass"),
])
def test_a_manifest_files_second_pass_names_are_read_from_its_first_pass(root, text, validated, warned, planned):
    """A manifest file resolves once on its own and once more in the merge. The rename check for each pass reads
    the members and names that pass reads, so a member that the second pass leaves out gives no name, no refusal and
    no warning, as under one name, and an error in the first pass comes first, as without a rename."""
    _interface(root, {"parameters.newFlag": False}, [("parameters.oldFlag", "parameters.newFlag")])
    _template_parameters(root, newFlag="bool", oldFlag="bool")
    manifest = _attach(root, [text])
    _write(root / "sites" / "plant-a.yaml", _site(**_PASS_SITE))
    assert _codes(Orchestrator(root).validate(manifest)) == validated
    assert _warnings(lambda: Orchestrator(root).validate(manifest)) == (
        [(PARAMETER_PATH_RENAMED, "parameters", warned)] if warned else [])
    if isinstance(planned, dict):
        assert _prepared_or_refused(root, manifest) == planned
    else:
        assert planned in _codes(Orchestrator(root).build_plan(manifest, intent=PlanIntent.EXECUTABLE))


@pytest.mark.parametrize("container,parent,child,renamed", [
    pytest.param("parameters", {VAULT: False, "widgetName": "c1"}, {OLD: True}, None, id="parameter"),
    pytest.param("labels", {"widgetTier": "gold", "environment": "dev"}, {"tier": "silver"},
                 ("labels.tier", "labels.widgetTier", "basic"), id="label"),
    pytest.param("properties", {"newBox": None, "other": 1}, {"oldBox": {"val": "y"}},
                 ("properties.oldBox.val", "properties.newBox.val", "x"), id="property under a null"),
])
def test_an_admitted_site_reads_back_in_the_order_its_files_wrote(root, caplog, container, parent, child, renamed):
    """A parent sets the new name, or a null above it, before another key, and a child sets the old name.
    Admission replaces the parent's value in place, and reading the admitted Site back restores it in place, so
    the Site reads back in its own order, admitting it again gives the same Site in the same order, and its
    warning logs once."""
    if renamed:
        _interface(root, {renamed[1]: renamed[2]}, [(renamed[0], renamed[1])])
    _fleet(root, **{container: parent})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", requiredFeatures=[FEATURE],
                                                  **{container: child}))
    orchestrator = Orchestrator(root)
    site = orchestrator.load_site("plant-a")
    with caplog.at_level(logging.WARNING, logger="siteops"):
        admitted = orchestrator.admitted_site(site)
        again = orchestrator.admitted_site(admitted)
        cold = Orchestrator(root).admitted_site(admitted)
    interface = orchestrator.content_interface()
    assert list(getattr(site_admission.written_site(admitted, interface), container)) == list(
        getattr(site, container))
    assert list(getattr(again, container)) == list(getattr(cold, container)) == list(getattr(admitted, container))
    assert len([record for record in caplog.records if "renamed" in record.getMessage()]) == 2


def _typed(**fields):
    return Site("plant-typed", "00000000-0000-0000-0000-000000000001", "rg", "eastus", **fields)


def _prepared_by(engine, manifest, site):
    result = engine.build_plan(manifest, intent=PlanIntent.EXECUTABLE, sites=[site])
    if result.status is PlanStatus.PLANNED:
        return _prepared_parameters(result.plan)
    return sorted(item.code for item in result.diagnostics)


CHAINED = {"first": "{{ site.labels.second }}", "second": OLD}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("interface", [True, False], ids=["content renames a parameter", "no content interface"])
@pytest.mark.parametrize("case", ["mapping inside a manifest value", "chained labels in a manifest path",
                                  "chained labels in a step file name"])
def test_a_warm_orchestrator_prepares_each_site_as_a_cold_one(root, case, interface):
    """Two Sites that differ only in the order of a mapping prepare differently, since label templates resolve in
    order and a mapping inside text keeps its order. Through one Orchestrator, in either order, each prepares as it
    does alone, as in v1.0.0b7, which kept no admission cache and whose composition cache this fixes too."""
    if case == "mapping inside a manifest value":
        manifest = _attach(root, ['widgetName: "x-{{ site.properties.box }}"\n'])
        sites = [_typed(labels={"environment": "dev"}, properties={"box": box})
                 for box in ({"a": 1, "b": 2}, {"b": 2, "a": 1})]
    else:
        if case == "chained labels in a manifest path":
            _write(root / "parameters" / f"m-{OLD}.yaml", {"widgetName": "from-file"})
            document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
            document["parameters"] = ["parameters/m-{{ site.labels.first }}.yaml"]
            manifest = _write(root / "manifests" / "widget.yaml", document)
        else:
            manifest = _attach(root, (), ['"{{ site.labels.first }}": true\n'])
        sites = [_typed(labels={"environment": "dev", **dict(order)})
                 for order in (list(CHAINED.items()), list(CHAINED.items())[::-1])]
    if not interface:
        (root / "contracts" / "content-interface.yaml").unlink()
    cold = [_prepared_by(Orchestrator(root), manifest, site) for site in sites]
    assert cold[0] != cold[1]
    # The Sites are equal as mappings, so each is chosen by its position.
    for order in ((0, 1), (1, 0)):
        engine = Orchestrator(root)
        assert [_prepared_by(engine, manifest, sites[index]) for index in order] == [cold[index] for index in order]


@pytest.mark.usefixtures("deterministic_local_tools")
def test_two_sources_that_compute_one_setting_from_one_expression_are_named_once(root):
    """F4: a manifest file and a step file that compute a renamed parameter with the same expression are refused,
    with a message that names the setting and the expression once."""
    manifest = _attach(root, ['"{{ site.labels.k }}": false\n'], ['"{{ site.labels.k }}": true\n'])
    _write(root / "sites" / "plant-a.yaml", _site(labels={"environment": "dev", "k": OLD},
                                                  requiredFeatures=[FEATURE]))
    refused = _prepared_or_refused(root, manifest)
    assert (f"More than one parameter source computes the parameter {VAULT} from '{{{{ site.labels.k }}}}'. Keep "
            "it in one source, since keeping both would drop one.") in refused
    assert "both resolve to the same name" not in refused


def test_the_manifest_tier_is_copied_once_by_each_caller(root):
    """R7-4: the cached manifest tier is shared, and each caller that changes its parameters copies them once, so
    neither a caller's change nor the merge of the Site's parameters reaches the cache."""
    _write(root / "parameters" / "shared.yaml", {"widgetName": "shared"})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["parameters"] = ["parameters/shared.yaml"]
    path = _write(root / "manifests" / "widget.yaml", document)
    _write(root / "sites" / "plant-a.yaml", _site(parameters={"widgetSize": 3}))
    orchestrator = Orchestrator(root)
    manifest = orchestrator.load_manifest(path)
    site = orchestrator.admitted_site(orchestrator.load_site("plant-a"))
    tier = orchestrator._manifest_parameter_tier(manifest, site)
    assert orchestrator._manifest_parameter_tier(manifest, site) is tier
    orchestrator._resolve_manifest_parameters(manifest, site)[0]["widgetName"] = "changed"
    orchestrator._merge_known_parameters(manifest.steps[0], site, manifest)["widgetName"] = "changed"
    assert orchestrator._manifest_parameter_tier(manifest, site).parameters == {"widgetName": "shared"}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("step", [
    pytest.param({"oldFlag": LEFT_OUT}, id="an old name an optional label leaves out"),
    pytest.param({"oldFlag": LEFT_OUT, "{{ site.labels.old }}": True}, id="the same beside a computed old name"),
])
def test_validate_reads_a_static_step_file_for_each_site_when_there_are_sites(root, caplog, step):
    """N-1: with Sites, validate reads a static step file's names for each Site only, as the merge does, so a member
    that an absent optional label leaves out does not warn, and a computed old name warns with its Site."""
    manifest = _bar(root, t=[step])
    _write(root / "sites" / "plant-a.yaml", _site(labels={"environment": "dev", "old": "oldFlag"},
                                                  requiredFeatures=[FEATURE]))
    with caplog.at_level(logging.WARNING, logger="siteops"):
        assert _codes(Orchestrator(root).validate(manifest)) == []
    warned = [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()]
    if len(step) == 1:
        assert warned == []
    else:
        assert len(warned) == 1 and "once its templates resolve for Site 'plant-a'" in warned[0]
