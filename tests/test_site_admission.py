"""Site admission: renamed settings, listed values, the feature ratchet and the admitted Site's handoff."""

import argparse
import copy
import itertools
import json
import logging
import shutil
import sys
import threading
import time
import tracemalloc
from collections import Counter, OrderedDict, defaultdict, deque, namedtuple
from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime, timedelta, timezone, tzinfo
from enum import Enum, IntEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
import yaml

from siteops import cli, site_admission, yamlio
from siteops import orchestrator as orchestrator_module
from siteops.content_interface import (
    ContentInterfaceError,
    parse_content_interface,
)
from siteops.diagnostics import (
    REGISTRY,
    SITE_PATH_NEAR_MISS,
    SITE_PATH_RENAMED,
    ContentError,
    public_entry,
    recording_warnings,
    warning_code,
    warning_site,
)
from siteops.executor import DeploymentResult
from siteops.guided_inputs import load_contract, load_direct_site
from siteops.models import (
    SITE_VALUE_ABSENT,
    DeploymentStep,
    Manifest,
    ParameterSource,
    Site,
    SiteLayer,
    read_site_features,
    read_site_value,
    site_containers,
    without_site_features,
)
from siteops.orchestrator import Orchestrator
from siteops.planning import (
    DeploymentOperation,
    LiteralValue,
    PlanIntent,
    PlanNotExecutableError,
    PlanStatus,
    resolve_plan_value,
)
from siteops.site_admission import admit_site, carried_site
from tests.site_documents import _site, _write

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "interface-workspace"
FEATURE = "example.widget-control/v1"
ALL, VAULT, OLD = "skipAllWidgetGrants", "skipVaultWidgetGrant", "skipWidgetGrant"
INTERFACE = parse_content_interface(
    yaml.safe_load((FIXTURE / "contracts" / "content-interface.yaml").read_text(encoding="utf-8"))
)
PARAMETER_PATH_RENAMED = "deprecation.parameter-path-renamed"
# More digits than Python writes as decimal text. A YAML file can hold it in hexadecimal.
HUGE = 16 ** 4000
STILL = "The old name still works, and content from before the rename reads only it."
WHEN = "Once every pipeline that reads that file uses content with the new name"
ENGINE = "Site Ops v1.0.0b8 or later"


@pytest.fixture
def root(tmp_path):
    workspace = tmp_path / "workspace"
    shutil.copytree(FIXTURE, workspace)
    return workspace


def _validate(root, selector=None, **options):
    return Orchestrator(root).validate(root / "manifests" / "widget.yaml", selector, **options)


def _codes(result):
    return [diagnostic.code for diagnostic in result.diagnostics]


def _admits(admission, interface):
    """What an admission refuses, and the parameters that templates receive from the Site it admits."""
    return admission.diagnostics, carried_site(admission.site, interface).parameters


def _resolve_step(orchestrator, manifest, site):
    return orchestrator.resolve_parameters(manifest.steps[0], site, manifest)


def _contract(root):
    contract = load_contract(root / "manifests" / "widget.yaml")
    assert contract is not None
    return contract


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
    assert summary == ("A Site uses a template in a parameter name where the content declares settings that "
                       "validation checks.")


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
    loaded = orchestrator.load_site("plant-a")
    assert orchestrator.admitted_site(loaded).parameters == {OLD: value}
    assert orchestrator.carried_site(loaded).parameters == {VAULT: value}


def test_an_unselected_site_neither_warns_nor_fails(root, caplog):
    _write(root / "sites" / "plant-a.yaml", _site())
    _write(root / "sites" / "plant-b.yaml", _site("plant-b", labels={"environment": "prod"},
                                                   parameters={OLD: True, VAULT: True}))
    _write(root / "sites" / "plant-c.yaml", _site("plant-c", labels={"environment": "prod"}, parameters={OLD: True}))
    with caplog.at_level(logging.WARNING, logger="siteops"):
        result = _validate(root, "environment=dev")
    assert _codes(result) == []
    assert "renamed" not in caplog.text


def _executor() -> Any:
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
    assert isinstance(operation.details, DeploymentOperation) and operation.details.parameters is not None
    return {
        entry.key.value: resolve_plan_value(entry.value, {}) for entry in operation.details.parameters.entries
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
    """A value reads a renamed parameter under either name when the Site writes the old name, and the Site keeps
    the names its file wrote."""
    _write(root / "parameters" / "gold.yaml", {
        "widgetName": f"x-{{{{ site.parameters.{VAULT} }}}}", ALL: f"{{{{ site.parameters.{OLD} }}}}",
    })
    manifest = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    manifest["steps"][0].update({
        "parameters": ["parameters/{{ site.labels.tier }}.yaml"],
        "when": "{{ site.labels.tier == 'gold' }}",
    })
    _write(root / "manifests" / "widget.yaml", manifest)
    _write(root / "sites" / "plant-a.yaml", _site(
        labels={"environment": "dev", "tier": "gold"}, parameters={OLD: True},
    ))
    orchestrator = Orchestrator(root)
    result = orchestrator.build_plan(root / "manifests" / "widget.yaml", intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert _parameters(result.plan) == {"widgetName": "x-True", ALL: True, VAULT: True}
    assert orchestrator.admitted_site(orchestrator.load_site("plant-a")).parameters == {OLD: True}


def _selected(orchestrator, manifest, selector):
    return sorted(site.name for site in orchestrator.resolve_sites(orchestrator.load_manifest(manifest), selector))


def _labelled(root, *extra):
    """Sites that set the label `tier`, which no content renames."""
    _write(root / "sites" / "plant-a.yaml", _site("plant-a", labels={"environment": "dev", "tier": "gold"}))
    _write(root / "sites" / "plant-b.yaml", _site("plant-b", labels={"environment": "dev", "tier": "gold"}))
    _write(root / "sites" / "plant-c.yaml", _site("plant-c", labels={"environment": "dev", "tier": "silver"}))
    for name, fields in extra:
        _write(root / "sites" / f"{name}.yaml", _site(name, **fields))
    return root / "manifests" / "widget.yaml"


def test_a_site_file_past_the_value_limit_fails_to_load_and_a_built_site_is_selected_by_its_labels(root):
    """A Site file past the limit fails to load, as any Site file that cannot be read does, so a selector run
    reports it with the incomplete target set. Selection reads a Site built in Python by its labels as written, so
    it fails no selection, and validation refuses it once it is selected."""
    # Written out once, the list keeps the aliases that YAML writes for the repeats within the parser's rule.
    value: object = list(range(4000))
    for _ in range(5):
        value = {"left": value, "right": value}
    manifest = _labelled(root, ("plant-x", {"labels": {"environment": "dev", "tier": "bronze"},
                                            "properties": {"box": value}}))
    orchestrator = Orchestrator(root)
    assert _selected(orchestrator, manifest, "tier=gold") == ["plant-a", "plant-b"]
    for selector in ("tier=gold", "tier=bronze"):
        assert _codes(orchestrator.validate(manifest, selector)) == ["content.site-too-large", "plan.target-set-incomplete"]
    (root / "sites" / "plant-x.yaml").unlink()
    built = Site("plant-x", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                 labels={"environment": "dev", "tier": "bronze"}, properties={"box": value})
    orchestrator = Orchestrator(root)
    assert built.matches_selector({"tier": ["bronze"]})
    assert _codes(orchestrator.validate(manifest, sites=[built])) == ["content.site-too-large"]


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


@pytest.mark.parametrize("edit,origin", [
    pytest.param(lambda properties: properties.update(count=2), "<runtime site state>", id="1 to 2"),
    pytest.param(lambda properties: properties.update(count=True), "<runtime site state>", id="1 to true"),
    pytest.param(lambda properties: properties.update(tags=frozenset({1})), "<runtime site state>",
                 id="a set to a frozenset"),
    pytest.param(lambda properties: properties.update(box={"b": 2, "a": 1}), "<runtime site state>",
                 id="a mapping reordered"),
    pytest.param(lambda properties: properties["huge"].append(1), "<runtime site state>", id="beside a huge integer"),
    pytest.param(lambda properties: properties["huge"].__setitem__(0, -HUGE), "<runtime site state>",
                 id="a huge integer's sign"),
    pytest.param(lambda properties: None, "sites/plant-a.yaml", id="unchanged"),
])
def test_composition_origins_name_runtime_state_for_any_change_to_a_site_value(root, edit, origin):
    """The plan names a composition file that a Site value chose as runtime state when the Site differs from its
    file in any way the value form tells apart: a value, a type, a set's kind or a mapping's order."""
    _write(root / "parameters" / "sets" / "one.yaml", {"widgetSize": 2})
    (root / "sites").mkdir(exist_ok=True)
    (root / "sites" / "plant-a.yaml").write_text(yaml.safe_dump(_site(), sort_keys=False) + (
        "properties:\n  sets: [one]\n  count: 1\n  tags: !!set {1: null}\n  box: {a: 1, b: 2}\n"
        f"  huge: [{HUGE:#x}]\n"), encoding="utf-8")
    orchestrator = Orchestrator(root)
    site = orchestrator.admitted_site(orchestrator.load_site("plant-a"))
    edit(site.properties)
    manifest = Manifest(name="widget", description="", sites=["plant-a"], steps=[], parameters=[
        ParameterSource("parameters/sets/{{ item }}.yaml", "{{ site.properties.sets }}", ("sets",)),
    ])
    assert orchestrator._composition_source_origins(manifest, site) == {Path("parameters/sets/one.yaml"): origin}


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
    site = _contract(root).resolve(inline=[*(value for value in ANSWERS if value != "--input"), f"{ALL}=true"])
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
            carried = carried_site(admission.site, INTERFACE)
            assert OLD not in carried.parameters, stack
            vaults = [value for _, vault, old in stack for value in (vault, old) if value is not None]
            assert carried.parameters.get(VAULT) == (vaults[-1] if vaults else None), stack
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


BAG_OLD, BAG_NEW = "parameters.oldBag", "parameters.newBag"


def _bag_site(root, written):
    """Load a Site whose template sets the old name to `written`, YAML text, and whose own file sets the new name.

    Read file by file, the new name in the later file wins with no conflict. Read as one layer of the Site's
    values, it sets both names.
    """
    interface = _interface(root, {BAG_NEW: False}, [(BAG_OLD, BAG_NEW)])
    (root / "sites").mkdir(exist_ok=True)
    (root / "sites" / "fleet.yaml").write_text(
        f"apiVersion: siteops/v1\nkind: SiteTemplate\nparameters:\n  oldBag: {written}\n", encoding="utf-8")
    _write(root / "sites" / "plant-a.yaml", _site(
        inherits="fleet.yaml", requiredFeatures=[FEATURE], parameters={"newBag": False},
    ))
    return interface, Orchestrator(root).load_site("plant-a")


@pytest.mark.parametrize("written,edit", [
    pytest.param("{a: 1}", lambda bag: bag["oldBag"].update(a=2), id="mapping, inside"),
    pytest.param("{a: 1}", lambda bag: bag["oldBag"].update(a=True), id="mapping, inside, 1 to true"),
    pytest.param("{a: 1}", lambda bag: bag.update(oldBag={"b": 1}), id="mapping, at"),
    pytest.param("{a: 1, b: 2}", lambda bag: bag.update(oldBag={"b": 2, "a": 1}), id="mapping, reordered"),
    pytest.param("[{a: 1}]", lambda bag: bag["oldBag"][0].update(a=True), id="mapping in a list, 1 to true"),
    pytest.param("[1]", lambda bag: bag["oldBag"].append(2), id="list, inside"),
    pytest.param("[1]", lambda bag: bag["oldBag"].__setitem__(0, True), id="list, inside, 1 to true"),
    pytest.param("[1]", lambda bag: bag.update(oldBag=[2]), id="list, at"),
    pytest.param("!!set {1}", lambda bag: bag["oldBag"].add(2), id="set, inside"),
    pytest.param("!!set {1}", lambda bag: (bag["oldBag"].clear(), bag["oldBag"].add(True)), id="set, inside, 1 to true"),
    pytest.param("!!set {1}", lambda bag: bag.update(oldBag={2}), id="set, at"),
    pytest.param("!!pairs [{a: 1}]", lambda bag: bag["oldBag"].__setitem__(0, ("a", True)),
                 id="pairs, inside, 1 to true"),
    pytest.param("!!pairs [{a: 1}]", lambda bag: bag.update(oldBag=[("b", 1)]), id="pairs, at"),
    pytest.param("1", lambda bag: bag.update(oldBag=True), id="number, at, 1 to true"),
    pytest.param(f"{HUGE:#x}", lambda bag: bag.update(oldBag=HUGE + 1), id="huge integer, at"),
    pytest.param(f"[{HUGE:#x}]", lambda bag: bag["oldBag"].__setitem__(0, HUGE + 1), id="huge integer, in a list"),
    pytest.param(f"!!pairs [{{a: {HUGE:#x}}}]", lambda bag: bag["oldBag"].__setitem__(0, ("a", HUGE + 1)),
                 id="huge integer, in pairs"),
    pytest.param(f"!!set {{{HUGE:#x}}}", lambda bag: bag.update(oldBag={HUGE + 1}), id="huge integer, in a set"),
])
def test_a_site_whose_value_at_or_inside_a_setting_changed_after_loading_is_read_as_one_layer(root, written, edit):
    """Admission reads the whole value of a renamed setting, so the Site's files say what the Site holds only while
    merging them gives that whole value, type for type, inside every collection the loader builds. A Site that a
    caller changed there is read as one layer of its own values, which sets both names."""
    interface, loaded = _bag_site(root, written)
    admission = admit_site(loaded, interface, interface.feature_names)
    assert _admits(admission, interface) == ((), {"newBag": False})
    edit(loaded.parameters)
    assert [(item.code, item.private_detail) for item in
            admit_site(loaded, interface, interface.feature_names).diagnostics] == [(
        "content.site-path-conflict",
        f"Site 'plant-a' sets {BAG_OLD} and {BAG_NEW}. Keep {BAG_NEW} and remove {BAG_OLD} in that file.",
    )]


def test_a_mapping_that_files_merge_under_an_old_name_keeps_the_files_when_admitted_again(root):
    """The files' mappings merge key by key, as the Site merge does, so a Site whose old name holds a mapping that
    two files set is read file by file, and so is the Site that admission gives."""
    interface = _interface(root, {BAG_NEW: False}, [(BAG_OLD, BAG_NEW)])
    _fleet(root, parameters={"oldBag": {"a": 1}})
    _write(root / "sites" / "plant-a.yaml", _site(
        inherits="fleet.yaml", requiredFeatures=[FEATURE], parameters={"oldBag": {"b": 2}},
    ))
    _write(root / "sites.local" / "plant-a.yaml", {"parameters": {"newBag": False}})
    first = admit_site(Orchestrator(root).load_site("plant-a"), interface, interface.feature_names)
    assert first.site is not None
    again = admit_site(first.site, interface, interface.feature_names)
    for admission in (first, again):
        assert _admits(admission, interface) == ((), {"newBag": False})
        assert [warning.split(", renamed")[0] for warning in admission.renamed] == [
            f"sites/fleet.yaml and sites/plant-a.yaml set {BAG_OLD}",
        ]


def test_a_change_to_a_key_that_admission_does_not_read_keeps_the_files(root):
    """Above a setting, admission reads only that a mapping leads to it, so a caller's change to another key in
    that mapping leaves the Site read file by file, and the new name in the Site's own file still wins."""
    interface = _interface(root, {"properties.widget.mode": "standard"})
    _fleet(root, parameters={OLD: True}, properties={"widget": {"mode": "standard", "note": "x"}})
    _write(root / "sites" / "plant-a.yaml", _site(
        inherits="fleet.yaml", requiredFeatures=[FEATURE], parameters={VAULT: False},
    ))
    loaded = Orchestrator(root).load_site("plant-a")
    loaded.properties["widget"]["note"] = "y"
    admission = admit_site(loaded, interface, interface.feature_names)
    assert _admits(admission, interface) == ((), {VAULT: False})


@pytest.mark.parametrize("written,origin", [
    pytest.param({VAULT: True}, "Site 'plant-a'", id="a templated name added"),
    pytest.param({TEMPLATED: True}, "sites/plant-a.yaml", id="the value under a templated name changed"),
])
def test_a_caller_change_to_templated_names_is_read_by_the_names(root, written, origin):
    """Admission refuses a templated parameter name whatever its value, so the Site's files say which file names it
    while merging them gives the Site's templated names, and a caller that adds one reads the Site as one layer."""
    _write(root / "sites" / "plant-a.yaml", _site(parameters=written))
    loaded = Orchestrator(root).load_site("plant-a")
    loaded.parameters[TEMPLATED] = False
    assert [(item.code, item.private_detail.split(" names")[0]) for item in
            admit_site(loaded, INTERFACE, INTERFACE.feature_names).diagnostics] == [
        ("content.site-path-templated", origin),
    ]


def test_a_renamed_parameter_keeps_its_place_among_the_site_parameters(root):
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: True, "widgetName": "c1"}, requiredFeatures=[FEATURE]))
    assert list(_admitted(root).parameters) == [OLD, "widgetName"]
    assert list(_carried(root).parameters) == [VAULT, "widgetName"]


def test_a_caller_change_of_type_above_a_listed_setting_reads_the_site_as_one_layer(root):
    """Above a setting, a value that is not a mapping is compared type for type too, so `[1]` changed to `[true]`
    reads the Site as one layer of its own values."""
    interface = _interface(root, {"properties.widget.mode": "standard"})
    _fleet(root, properties={"widget": [1]})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml"))
    loaded = Orchestrator(root).load_site("plant-a")
    origin = [item.private_detail.split(" sets")[0] for item in
              admit_site(loaded, interface, interface.feature_names).diagnostics]
    loaded.properties["widget"] = [True]
    assert [origin, [item.private_detail.split(" sets")[0] for item in
                     admit_site(loaded, interface, interface.feature_names).diagnostics]] == [
        ["sites/fleet.yaml"], ["Site 'plant-a'"]]


def test_a_deep_value_under_a_renamed_setting_is_admitted_without_recursion(root):
    """The value form that admission compares is built without recursion, so a value that nests 90 mappings,
    near the depth limit, is admitted, and a wide nested value costs about its size rather than its size times its
    depth."""
    interface = _interface(root, {BAG_NEW: False}, [(BAG_OLD, BAG_NEW)])
    node: dict = {"n": 1}
    for depth in range(90):
        node = {f"n{depth}": node}
    wide = {f"k{index}": index for index in range(20000)}
    for depth in range(90):
        wide = {f"n{depth}": wide}
    for deep in (node, wide):
        layers = (SiteLayer("sites/fleet.yaml", {"parameters": {"oldBag": copy.deepcopy(deep)}}),
                  SiteLayer("sites/plant-a.yaml", {"parameters": {"newBag": False}}))
        site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                    parameters={"oldBag": copy.deepcopy(deep), "newBag": False}, required_features=(FEATURE,),
                    _layers=layers)
        started = time.perf_counter()
        admission = admit_site(site, interface, interface.feature_names)
        assert _admits(admission, interface) == ((), {"newBag": False})
        assert time.perf_counter() - started < 5


def test_the_value_form_tells_types_order_and_members_apart():
    """One ordered value form serves the reuse check, the cache key and the runtime-state check."""
    from siteops.models import value_digest

    point = namedtuple("point", "x")
    pairs = [(HUGE, HUGE + 1), (HUGE, -HUGE), (HUGE, f"{HUGE:#x}"), ({HUGE: 1}, {HUGE + 1: 1}),
             ({"a": 1, "b": 2}, {"b": 2, "a": 1}), ({"a": 1}, OrderedDict(a=1)), ((1,), point(1)), (0.0, -0.0),
             (1, True), (1, 1.0), ("x", Path("x")), ({1}, frozenset({1})), ([1], (1,))]
    assert all(value_digest(first) != value_digest(second) for first, second in pairs)
    colliding = {1 + index * (2 ** 61 - 1) for index in range(5)}
    assert value_digest(colliding) == value_digest(copy.deepcopy(colliding))
    nested = frozenset({1})
    pairs: list = [("n", 1)]
    for depth in range(2000):
        nested = frozenset({nested})
        pairs = [(f"n{depth}", pairs)]
    assert value_digest(nested) != value_digest(frozenset({nested}))
    assert value_digest(pairs) != value_digest([("n", pairs)])
    cyclic: list = []
    cyclic.append(cyclic)
    with pytest.raises(ValueError, match="contains itself"):
        value_digest(cyclic)


# Two features and two renamed parameters, so one Site can meet every rule at once.
_GATE = "example.gate/v1"
_EVERY_RULE = parse_content_interface({
    "apiVersion": "siteops/v1", "kind": "ContentInterface",
    "features": [
        {"name": FEATURE, "sitePaths": {"parameters.newMode": "standard", "parameters.box.on": False,
                                        "labels.tier": "base"}},
        {"name": _GATE, "sitePaths": {"parameters.newCount": 0, "properties.gate.open": False}},
    ],
    "deprecatedSitePaths": [{"path": "parameters.oldMode", "replacement": "parameters.newMode"},
                            {"path": "parameters.oldCount", "replacement": "parameters.newCount"}],
})


def _two_files(fleet, plant, features=(), **fields):
    """Admit a Site that merges two files, so each refusal can name the one it is about."""
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", required_features=features,
                _layers=tuple(SiteLayer(f"sites/{name}.yaml", data, path=Path(f"sites/{name}.yaml"))
                              for name, data in (("fleet", fleet), ("plant-a", plant))), **fields)
    return admit_site(site, _EVERY_RULE, _EVERY_RULE.feature_names)


def test_a_site_that_breaks_every_file_rule_is_refused_file_by_file_and_rule_by_rule():
    """The features come first, then each file in merge order, each with its rules in the documented order."""
    templated = "{{ site.name }}"
    admission = _two_files(
        {"parameters": {templated: 1, "oldMode": "x", "newMode": "y", "box": 3}, "properties": {"gate": [1]}},
        {"parameters": {"newCount": None, "box": {"on": "yes", templated: 2}}, "labels": {"tier": 7}},
        ("Bad", "step-reports/v9", "example.other/v1"),
        parameters={templated: 1, "oldMode": "x", "newMode": "y", "box": {"on": "yes", templated: 2}, "newCount": None},
        properties={"gate": [1]}, labels={"tier": 7},
    )
    fleet, plant = Path("sites/fleet.yaml"), Path("sites/plant-a.yaml")
    expected = [
        ("content.invalid-type", None, "Site 'plant-a' lists an invalid feature name, 'Bad'"),
        ("content.site-feature-unsupported", None, "Site 'plant-a' needs step-reports/v9, which this Site Ops engine"),
        ("content.site-feature-unsupported", None, "Site 'plant-a' needs example.other/v1, which the selected content"),
        ("content.site-path-templated", fleet, f"sites/fleet.yaml names the parameter '{templated}' with a template, under "
                                               "parameters, where"),
        ("content.site-path-conflict", fleet, "sites/fleet.yaml sets parameters.oldMode and parameters.newMode."),
        ("content.invalid-type", fleet, "sites/fleet.yaml sets parameters.box to a number. It contains"),
        ("content.invalid-type", fleet, "sites/fleet.yaml sets properties.gate to a list. It contains"),
        ("content.site-path-templated", plant, f"sites/plant-a.yaml names the parameter '{templated}' with a template, "
                                               "under parameters.box, where"),
        ("content.invalid-type", plant, "sites/plant-a.yaml sets parameters.box.on to a string. It takes a boolean."),
        ("content.invalid-type", plant, "sites/plant-a.yaml sets labels.tier to a number. It takes a string."),
        ("content.invalid-type", plant, "sites/plant-a.yaml sets parameters.newCount to null."),
    ]
    assert [(item.code, item.source_path) for item in admission.diagnostics] == [item[:2] for item in expected]
    assert [item.private_detail[:len(text)] for item, (_, _, text) in zip(admission.diagnostics, expected)] == [
        text for _, _, text in expected]
    # A refused file leaves the later rules unread.
    assert (admission.site, admission.renamed, admission.needed) == (None, (), ())
    assert admission.copy is not None
    assert [layer.origin for layer in admission.copy._layers] == ["sites/fleet.yaml", "sites/plant-a.yaml"]


def test_a_site_warns_for_each_rename_and_needs_each_feature_in_the_interface_s_order():
    admission = _two_files(
        {"parameters": {"oldCount": 3, "oldMode": "fast"}},
        {"parameters": {"newMode": "slow", "box": {"on": True}}, "properties": {"gate": {"open": True}}},
        parameters={"oldCount": 3, "oldMode": "fast", "newMode": "slow", "box": {"on": True}},
        properties={"gate": {"open": True}},
    )
    assert [(item.code, item.source_path, item.private_detail.split(". ")[0]) for item in admission.diagnostics] == [
        ("content.site-feature-undeclared", None, f"Site 'plant-a' {text}") for text in (
            f"sets parameters.newMode, which overrides parameters.oldMode from sites/fleet.yaml and needs {FEATURE}",
            f"sets parameters.box.on, which needs {FEATURE}",
            f"sets properties.gate.open, which needs {_GATE}",
        )]
    assert [text.split(". The old name")[0] for text in admission.renamed] == [
        "sites/fleet.yaml sets parameters.oldMode, renamed parameters.newMode",
        "sites/fleet.yaml sets parameters.oldCount, renamed parameters.newCount"]
    assert admission.needed == (FEATURE, _GATE)


# One file of a Site in each shape a reader can meet, before anything validates it: the features it lists, the file
# without them, and the containers that it sets.
_ENGINE_FEATURE = "step-reports/v1"
_LISTED = {"requiredFeatures": [_ENGINE_FEATURE]}
_FILE_SHAPES = {
    "flat": ({"labels": {"a": "b"}, "parameters": None, **_LISTED}, (_ENGINE_FEATURE,),
             {"labels": {"a": "b"}, "parameters": None}, {"labels": {"a": "b"}, "parameters": None}),
    "nested": ({"metadata": {"labels": None}, "spec": {"parameters": {"p": 1}, "properties": [1], **_LISTED}},
               (_ENGINE_FEATURE,), {"metadata": {"labels": None}, "spec": {"parameters": {"p": 1}, "properties": [1]}},
               {"parameters": {"p": 1}, "properties": [1], "labels": None}),
    "metadata alone": ({"metadata": {"labels": {"a": "b"}}, "parameters": {"p": 1}, **_LISTED}, (), None,
                       {"labels": {"a": "b"}}),
    "both shapes": ({"labels": {"a": "b"}, "spec": {"properties": {"p": 1}, **_LISTED}, "requiredFeatures": 3},
                    (_ENGINE_FEATURE,),
                    {"labels": {"a": "b"}, "spec": {"properties": {"p": 1}}, "requiredFeatures": 3},
                    {"properties": {"p": 1}}),
    "null spec": ({"spec": None, **_LISTED}, (), None, {"parameters": None, "properties": None}),
    "spec that is a list": ({"spec": [1]}, (), None, {"parameters": None, "properties": None}),
    "null metadata": ({"metadata": None, "spec": {}}, (), None, {"labels": None}),
    "metadata that is text": ({"metadata": "x"}, (), None, {"labels": None}),
    "empty": ({}, (), {}, {}),
    "a list": ([1], (), None, {}),
}


@pytest.mark.parametrize("shape", _FILE_SHAPES)
def test_each_reader_of_one_site_file_keeps_its_own_rule_for_every_shape(shape):
    document, features, without, containers = _FILE_SHAPES[shape]
    given = copy.deepcopy(document)
    assert read_site_features(document, "The file") == features
    stripped = without_site_features(document)
    assert stripped == (document if without is None else without) and (stripped is document) is (without is None)
    found = site_admission._containers(document)
    assert found == containers and list(found) == list(containers)
    assert document == given


@pytest.mark.parametrize("value,kind", [
    (None, None), (True, "a boolean"), (3, "a number"), (0.5, "a number"), ("x", "a string"), ({}, "a mapping"),
    ([], "a list"), ({1}, "a set"), ((1,), "a tuple"), (b"x", "a bytes"), (date(2026, 1, 2), "a date"),
])
def test_each_refusal_names_the_kind_of_a_value_and_never_the_value(value, kind):
    """A listed setting has its own text for null."""
    if not isinstance(value, list):
        with pytest.raises(ContentError) as refused:
            read_site_features({"requiredFeatures": value}, "The file")
        assert str(refused.value) == (
            f"The file sets requiredFeatures to {kind or 'null'}. It takes a list of feature names.")
    interface = parse_content_interface({
        "apiVersion": "siteops/v1", "kind": "ContentInterface",
        "features": [{"name": FEATURE, "sitePaths": {"parameters.box.on": False, "parameters.count": 7}}]})

    def details(parameters):
        site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters=parameters)
        return [item.private_detail for item in admit_site(site, interface, interface.feature_names).diagnostics]

    if type(value) is not int:
        assert details({"count": value}) == [
            "Site 'plant-a' sets parameters.count to null. Remove it to inherit the value, or set a whole number."
            if value is None else
            f"Site 'plant-a' sets parameters.count to {kind}. It takes a whole number. Write a whole number without "
            "quotes."]
    assert details({"box": value}) == ([] if value is None or value == {} else [
        f"Site 'plant-a' sets parameters.box to {kind}. It contains parameters.box.on, so it takes a mapping."])


BOX_NEW = "properties.newBox.val"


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


def _admitted(root, name="plant-a"):
    orchestrator = Orchestrator(root)
    return orchestrator.admitted_site(orchestrator.load_site(name))


def _carried(root, name="plant-a"):
    orchestrator = Orchestrator(root)
    return orchestrator.carried_site(orchestrator.load_site(name))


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
    carried = _carried(root)
    assert (carried.parameters, carried.properties) == ({VAULT: True}, {"widget": None})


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
    _interface(root, {BOX_NEW: "a"})
    _fleet(root, properties={"newBox": {"val": "custom"}})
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


def test_a_mapping_under_an_old_name_keeps_what_every_file_merged(root):
    _fleet(root, parameters={OLD: {"a": 1}})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", parameters={OLD: {"b": 2}}))
    assert _carried(root).parameters == {VAULT: {"a": 1, "b": 2}}


def test_a_caller_change_above_a_listed_setting_reads_the_site_as_one_layer(root):
    interface = _interface(root, {BOX_NEW: "a"})
    _write(root / "sites" / "plant-a.yaml", _site(properties={"newBox": {"val": "custom"}}))
    changed = copy.copy(Orchestrator(root).load_site("plant-a"))
    changed.properties = {"newBox": "scalar"}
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
        assert orchestrator.carried_site(site).parameters == {VAULT: True}
        others[0].join()
    assert len([record for record in caplog.records if "renamed" in record.getMessage()]) == 1


def _python_site(renamed):
    """A Site whose admission renames a setting, or leaves the Site as it is."""
    return Site(
        "plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"},
        parameters={OLD: True} if renamed else {ALL: True}, properties={"widget": {"mode": "standard", "items": ["one"]}},
        required_features=() if renamed else (FEATURE,),
    )


def _carried_state(renamed):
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
    # Each admission gives a Site of the caller's own, and so does each Site it carries.
    for _ in range(2):
        _change(orchestrator.admitted_site(site))
        _change(orchestrator.carried_site(site))
    admitted = orchestrator.admitted_site(site)
    # An admitted Site admits as the Site it came from.
    _change(orchestrator.carried_site(admitted))
    for later in (site, _python_site(renamed), admitted):
        assert _state(orchestrator.carried_site(later)) == _carried_state(renamed)
    assert _state(site) == _state(_python_site(renamed))


@pytest.mark.parametrize("renamed", [True, False], ids=["renamed", "unchanged"])
def test_a_caller_that_changes_its_site_after_admission_changes_no_later_admission(root, renamed):
    orchestrator = Orchestrator(root)
    site = _python_site(renamed)
    orchestrator.admitted_site(site)
    _change(site)
    assert _state(orchestrator.carried_site(_python_site(renamed))) == _carried_state(renamed)
    assert _state(orchestrator.carried_site(site)) == (
        "westus", {"environment": "prod"}, {VAULT: False} if renamed else {ALL: False},
        {"widget": {"mode": "changed", "items": ["one", "extra"]}},
    )


def test_a_change_while_a_site_is_admitted_reaches_no_other_callers_outcome(root, monkeypatch):
    orchestrator = Orchestrator(root)
    original = site_admission.feature_diagnostics
    reached, edited = threading.Event(), threading.Event()

    def paused(*arguments):
        if not reached.is_set():
            reached.set()
            assert edited.wait(10)
        return original(*arguments)

    def plant(value):
        return Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters={OLD: value})

    # Admission pauses once it has copied the Site, before it reads anything.
    monkeypatch.setattr(site_admission, "feature_diagnostics", paused)
    site, results = plant(True), []
    admitting = threading.Thread(target=lambda: results.append(orchestrator.carried_site(site).parameters))
    admitting.start()
    assert reached.wait(10)
    # Another thread of the caller changes the Site while the admission runs.
    site.parameters[OLD] = False
    site.name = "plant-b"
    edited.set()
    admitting.join(10)
    for value in (True, False):
        assert orchestrator.carried_site(plant(value)).parameters == {VAULT: value}
    # The caller gets the Site as it was when the call began, and its warning names that Site.
    assert results == [{VAULT: True}]
    assert {name for name, _ in orchestrator._warned_site_renames} == {"plant-a"}


@pytest.mark.parametrize("refused", [False, True], ids=["admitted", "refused"])
def test_a_rename_warning_names_the_site_that_admission_read(root, monkeypatch, caplog, refused):
    """RUP4-A: a caller that renames its Site as admission returns changes neither the warning's Site nor the
    record that logs it once, whether admission admits the Site or refuses it beside the warning."""
    orchestrator = Orchestrator(root)
    original = orchestrator_module.admit_site

    def admit_then_rename(site, *arguments):
        admission = original(site, *arguments)
        site.name = "plant-b"
        return admission

    monkeypatch.setattr(orchestrator_module, "admit_site", admit_then_rename)
    # The new global skip without its feature refuses the Site, and the old name still warns.
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                parameters={OLD: True, **({ALL: True} if refused else {})})
    with caplog.at_level(logging.WARNING, logger="siteops"):
        admission = orchestrator._admit(site)
    assert [item.code for item in admission.diagnostics] == (["content.site-feature-undeclared"] if refused else [])
    assert all(item.private_detail.startswith("Site 'plant-a' ") for item in admission.diagnostics)
    assert [warning_site(record) for record in caplog.records if warning_code(record) == SITE_PATH_RENAMED] == [
        "plant-a"]
    assert {name for name, _ in orchestrator._warned_site_renames} == {"plant-a"}


@pytest.mark.usefixtures("deterministic_local_tools")
def test_a_plan_uses_the_site_it_validated_when_the_caller_changes_it_meanwhile(root, monkeypatch):
    orchestrator = Orchestrator(root)
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                labels={"environment": "dev", "roleSkip": ALL})
    validate = orchestrator._validate_and_admit

    def validate_then_change(*arguments, **options):
        result = validate(*arguments, **options)
        # Another thread of the caller adds a skip that validation never saw.
        site.parameters[TEMPLATED] = True
        return result

    monkeypatch.setattr(orchestrator, "_validate_and_admit", validate_then_change)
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
    # RUP2-A: a key that admission does not read, written before the renamed parameter.
    "parameter prepended": lambda site: setattr(site, "parameters", {"widgetSize": 3, **site.parameters}),
}


def _outcome(admission, interface):
    site = admission.site
    return (
        [(item.code, item.private_detail) for item in admission.diagnostics], admission.renamed, admission.needed,
        None if site is None else (site.location, site.labels, site.parameters, site.properties,
                                   list(carried_site(site, interface).parameters.items())),
    )


@pytest.mark.parametrize("change", _FIELD_CHANGES)
@pytest.mark.parametrize("case", [
    "built in Python", "one file", "any old value", "new name over old", "old name over new",
])
def test_an_admitted_site_admits_as_the_site_it_came_from_on_a_hit_or_a_miss(root, caplog, case, change):
    """An admitted Site keeps the names its files wrote, so the outcome, diagnostics, values, carried parameters and
    warnings are the same for the Site and the Site admitted from it, with or without a change elsewhere, whichever
    is admitted first, on a new Orchestrator or one that admitted the other first."""
    load = _legacy(root, case)
    admitted = Orchestrator(root).admitted_site(load())

    def changed(site):
        site = copy.deepcopy(site)
        _FIELD_CHANGES[change](site)
        return site

    interface = Orchestrator(root).content_interface()
    expected = _outcome(admit_site(changed(load()), interface, interface.feature_names), interface)
    assert _outcome(admit_site(changed(admitted), interface, interface.feature_names), interface) == expected
    for first, second in ((load(), admitted), (admitted, load())):
        orchestrator = Orchestrator(root)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="siteops"):
            assert [_outcome(orchestrator._admit(changed(site)), interface) for site in (first, second)] == [
                expected] * 2
        # The Site and the Site admitted from it log its warnings once.
        assert [record.getMessage() for record in caplog.records if "renamed" in record.getMessage()] == list(
            expected[1])
    validated = Orchestrator(root).validate(root / "manifests" / "widget.yaml", sites=[changed(admitted)])
    assert _codes(validated) == [code for code, _ in expected[0]]


def _plant_with_boxes(shared):
    """A Site whose old name and another parameter hold a mapping each, as one mapping in two places or as two."""
    box = {"k": "v"}
    return Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                labels={"environment": "dev"}, parameters={OLD: box, "widgetBox": box if shared else dict(box)})


@pytest.mark.parametrize("shared_first", [True, False], ids=["shared first", "separate first"])
def test_a_mapping_in_two_places_admits_as_two_mappings_in_either_order(root, shared_first):
    """YAML aliases and Python references can put one mapping at two paths. Admission's copy holds it at each path,
    so the parameter carried under its new name never shares a mapping with the other path."""
    carried = {VAULT: {"k": "v"}, "widgetBox": {"k": "v"}}
    interface = Orchestrator(root).content_interface()
    for shared in (True, False):
        admission = admit_site(_plant_with_boxes(shared), interface, interface.feature_names)
        assert _admits(admission, interface) == ((), carried)
    orchestrator = Orchestrator(root)
    for shared in (shared_first, not shared_first):
        admitted = orchestrator.admitted_site(_plant_with_boxes(shared))
        assert admitted.parameters[OLD] is not admitted.parameters["widgetBox"]
        for again in (orchestrator, Orchestrator(root)):
            view = again.carried_site(admitted)
            assert view.parameters == carried and view.parameters[VAULT] is not view.parameters["widgetBox"]


# Integers whose hashes are equal, so a copy of a set of them can iterate in another order.
_COLLIDING = [1 + index * (2 ** 61 - 1) for index in range(5)]


@pytest.mark.parametrize("value", [
    pytest.param(lambda: set(_COLLIDING), id="set"),
    pytest.param(lambda: {"box": [set(_COLLIDING)]}, id="set in a list in a mapping"),
    pytest.param(lambda: {tuple(_COLLIDING), tuple(_COLLIDING[:4])}, id="tuples in a set"),
    pytest.param(None, id="YAML !!set"),
])
def test_a_set_under_an_old_name_admits_again_as_it_was_admitted(root, value):
    """4986694008: copying a set can change the order it iterates in, and so its repr, without changing its value.
    Admission compares the value in a form that does not depend on that order, so a Site admitted with a set under
    an old name admits again as it was admitted, and carries the same value under the new name."""
    _interface(root, {"parameters.newBag": "x"}, [("parameters.oldBag", "parameters.newBag")])
    orchestrator = Orchestrator(root)
    if value is None:
        members = ", ".join(str(member) for member in _COLLIDING)
        (root / "sites").mkdir(exist_ok=True)
        (root / "sites" / "plant-a.yaml").write_text(
            SITE_HEADER + f"requiredFeatures: [{FEATURE}]\nparameters:\n  oldBag: !!set {{{members}}}\n",
            encoding="utf-8")
        site = orchestrator.load_site("plant-a")
    else:
        site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"},
                    parameters={"oldBag": value()}, required_features=(FEATURE,))
    admitted = orchestrator.admitted_site(site)
    assert orchestrator.admitted_site(admitted).parameters == admitted.parameters
    assert orchestrator.carried_site(admitted).parameters == {"newBag": admitted.parameters["oldBag"]}


DEEP = "holds a value that nests more than 100 levels deep. Write it with fewer levels."
_NESTINGS = {
    "list": lambda value: [value],
    "mapping": lambda value: {"k": value},
    "tuple": lambda value: (value,),
    "tuples in a set": lambda value: (value,),
    "pairs": lambda value: [("k", value)],
}


def _nested_value(kind, depth=1_200):
    value = "leaf"
    for _ in range(depth):
        value = _NESTINGS[kind](value)
    return {value} if kind == "tuples in a set" else value


@pytest.mark.parametrize("kind", _NESTINGS)
def test_a_value_nested_past_the_depth_limit_is_refused_on_every_admission_route(root, kind):
    """4990596708: the walk checks the depth before it reads into a collection, so a Site built in Python whose
    value nests 1,200 levels deep is refused with a diagnostic by admission, by the Orchestrator and by validation,
    rather than exhausting the stack."""
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"},
                properties={"box": _nested_value(kind)})
    expected = [("content.site-too-large", f"Site 'plant-a' {DEEP}")]
    with pytest.raises(ContentError) as refused:
        admit_site(site, INTERFACE, INTERFACE.feature_names)
    assert [(refused.value.diagnostic.code, str(refused.value))] == expected
    orchestrator = Orchestrator(root)
    assert [(item.code, item.private_detail) for item in orchestrator._admit(site).diagnostics] == expected
    result = orchestrator.validate(root / "manifests" / "widget.yaml", sites=[site])
    assert [(item.code, item.private_detail) for item in result.diagnostics] == expected


PLAIN = ("Use plain mappings, lists, tuples, sets, strings, numbers, booleans, null, dates or bytes, not a subclass of "
         "one.")
UNSUPPORTED = "holds a {role} of type {kind} at {place}, which no Site file can hold. {remedy}"


class _Opaque:
    """An object of a type that the Site loader never builds, holding lists nested 1,200 deep."""

    def __init__(self):
        self.payload = _nested_value("list")


def _unsupported(kind, place, role="value"):
    remedy = "Give the time a fixed offset without a name, or none." if kind.startswith("datetime with") else PLAIN
    return UNSUPPORTED.format(role=role, kind=kind, place=place, remedy=remedy)


def _deep_key():
    key = "k"
    for _ in range(600):
        key = (key,)
    return key


# Values that only a Site built in Python can hold, each past the Site value limits or of a type that no Site
# file holds, with the code and message that refuse it.
_TOO_DEEP = {
    "nested lists": (lambda: {"properties": {"box": _nested_value("list", 1_215)}}, "content.site-too-large", DEEP),
    "a key of nested tuples under an old name": (
        lambda: {"parameters": {OLD: {_deep_key(): 1}}}, "content.site-too-large", DEEP),
    "an object holding nested lists": (lambda: {"properties": {"box": _Opaque()}}, "content.invalid-type",
                                       _unsupported("_Opaque", "properties.box")),
    # RUP7-A: an object as a mapping key, under the old name, so the carried view copies it too.
    "an object as a mapping key under an old name": (
        lambda: {"parameters": {OLD: {_Opaque(): 1}}}, "content.invalid-type",
        _unsupported("_Opaque", f"parameters.{OLD}", role="mapping key")),
    # RUP7-C: ordinary lists, nested deep, in requiredFeatures.
    "nested lists in requiredFeatures": (
        lambda: {"required_features": (_nested_value("list", 1_215), _nested_value("list", 1_215))},
        "content.site-too-large", DEEP),
    "a subclass of a type a Site file holds": (
        lambda: {"properties": {"box": OrderedDict(k=1)}}, "content.invalid-type",
        _unsupported("OrderedDict", "properties.box")),
    "a subclass of Site": (lambda: _watched_site(), "content.invalid-type", None),
}
SITE_TYPE = ("A Site passed from Python is of type {kind}. Pass a plain `siteops.models.Site` that holds the same "
             "values.")
_ROUTES = ["admit_site", "_admit", "validate", "plan --describe", "plan", "deploy", "admitted_site", "carried_site",
           "site_to_save", "declare_needed_features", "resolve_parameters"]


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("shape", _TOO_DEEP)
def test_a_site_value_no_site_file_can_hold_is_refused_on_every_public_route(root, shape, route):
    """RUP6-A, RUP6-B, RUP7-A and RUP7-C: every public route that reads a Site a caller passes copies it under the
    Site value limits first, its `requiredFeatures` included, so a value too deep, in a value or a mapping key, ends in
    `content.site-too-large`, and an object of a type that no Site file holds, or a Site of another class, ends in
    `content.invalid-type`, rather than in `RecursionError`."""
    build, code, detail = _TOO_DEEP[shape]
    built = build()
    site = built if isinstance(built, Site) else Site(
        "plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"}, **built)
    expected = (code, SITE_TYPE.format(kind="_Watched") if detail is None else f"Site 'plant-a' {detail}")
    manifest = root / "manifests" / "widget.yaml"
    executor = _executor()
    orchestrator = Orchestrator(root, executor=executor)
    if route in ("_admit", "validate"):
        result = orchestrator._admit(site) if route == "_admit" else orchestrator.validate(manifest, sites=[site])
        assert [(item.code, item.private_detail) for item in result.diagnostics] == [expected]
    elif route == "deploy":
        # Deploy prepares the plan and refuses one that cannot execute, before any deployment starts.
        with pytest.raises(PlanNotExecutableError) as refused:
            orchestrator.deploy(manifest, sites=[site])
        assert expected in [(item.code, item.detail) for item in refused.value.result.diagnostics]
        assert executor.deployments == []
    elif route.startswith("plan"):
        intent = PlanIntent.DESCRIBE if route == "plan --describe" else PlanIntent.EXECUTABLE
        result = orchestrator.build_plan(manifest, intent=intent, sites=[site])
        assert result.status is PlanStatus.INVALID
        assert expected in [(item.code, item.detail) for item in result.diagnostics]
    else:
        loaded = orchestrator.load_manifest(manifest)
        call = {
            "admit_site": lambda: admit_site(site, INTERFACE, INTERFACE.feature_names),
            "admitted_site": lambda: orchestrator.admitted_site(site),
            "carried_site": lambda: orchestrator.carried_site(site),
            "site_to_save": lambda: orchestrator.site_to_save(site),
            "declare_needed_features": lambda: orchestrator.declare_needed_features(site),
            "resolve_parameters": lambda: _resolve_step(orchestrator, loaded, site),
        }[route]
        with pytest.raises(ContentError) as refused:
            call()
        assert (refused.value.diagnostic.code, str(refused.value)) == expected



def _types(value, found: set) -> set:
    """Every type of a value, its mapping keys and its members, at any depth."""
    found.add(type(value))
    if isinstance(value, dict):
        for key, item in value.items():
            _types(key, found)
            _types(item, found)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _types(item, found)
    return found


def test_a_site_holds_exactly_the_types_the_site_loaders_build():
    """R-1: the types a Site may hold are what the YAML loader's constructors build, which LOADER_FIXTURES pins to its
    constructor table, with a date and time beside a date, and the JSON loaders build a subset of them."""
    built: set = set()
    for tag, (_, text, _) in LOADER_FIXTURES.items():
        _types(yamlio.load(f"{{key: !<{tag}> {text}}}"), built)
    moments = yamlio.load("[2026-01-01T10:00:00+02:00, 2026-01-01 10:00:00.5 -3:30, 2026-01-01T10:00:00Z, "
                          "2026-01-01T10:00:00]")
    _types(moments, built)
    assert site_admission.bounded_site_value(moments, "The file") == moments
    assert built == {*site_admission._SITE_SCALARS, *site_admission._SITE_COLLECTIONS}
    assert _types(json.loads('{"a": [1, 1.5, "s", true, null, {}]}'), set()) <= built


class _Tier(str, Enum):
    GOLD = "gold"


class _Count(IntEnum):
    TWO = 2


class _Zone(tzinfo):
    """A time zone of a type that YAML never builds."""

    def utcoffset(self, moment):
        return timedelta(hours=2)

    def dst(self, moment):
        return timedelta(0)


_Point = namedtuple("_Point", "x y")
_OFFSET = timezone(timedelta(hours=2))


class _Watching(type):
    """The type of a class whose code, and whose own metaclass's code, fails the test once `armed`."""

    armed = False

    def __getattribute__(cls, name):
        assert not _Watching.armed, f"{name} of the class was read"
        return super().__getattribute__(name)

    def __eq__(cls, other):
        assert not _Watching.armed, "The class was compared"
        return cls is other

    def __hash__(cls):
        assert not _Watching.armed, "The class was hashed"
        return 1

    def __instancecheck__(cls, instance):
        raise AssertionError("The class was asked about an instance")

    __subclasscheck__ = __instancecheck__


def _checked(name):
    def method(self, *arguments):
        assert not _Watching.armed, f"{name} ran"
        return getattr(super(type(self), self), name)(*arguments)
    return method


def _watched(base):
    """A subclass of `base` whose own methods fail the test once `_Watching.armed` is set."""
    names = {"__getattribute__", "__iter__", "__len__", "__eq__", "__hash__", "__repr__", "__str__", "__bool__",
             "__contains__", "__getitem__", "items", "keys", "values", "get", "__int__", "__index__", "__format__",
             "utcoffset", "isoformat"}
    return _Watching("_Watched", (base,), {
        name: _checked(name) for name in names
        if hasattr(base, name) and (name != "__hash__" or base.__hash__ is not None)
    })


@pytest.fixture
def armed(monkeypatch):
    """Start the watch after a test has built its values."""
    yield lambda: monkeypatch.setattr(_Watching, "armed", True)


class _Watched(Site):
    """A Site whose class fails the test when any of its attributes is read."""

    def __getattribute__(self, name):
        raise AssertionError(f"{name} was read")


def _watched_site():
    site = object.__new__(_Watched)
    plain = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"})
    object.__getattribute__(site, "__dict__").update(vars(plain))
    return site


# A value of a type that no Site loader builds, and its type.
_OTHER_TYPES = {
    "OrderedDict": (lambda: OrderedDict(b=1, a=2), "OrderedDict"),
    "defaultdict": (lambda: defaultdict(list, a=[1]), "defaultdict"),
    "Counter": (lambda: Counter("aab"), "Counter"),
    "a list subclass": (lambda: type("_Tags", (list,), {})(["a"]), "_Tags"),
    "a namedtuple": (lambda: _Point(1, [2]), "_Point"),
    "frozenset": (lambda: frozenset({"a"}), "frozenset"),
    "a string subclass": (lambda: type("_Text", (str,), {})("a"), "_Text"),
    "a string enum": (lambda: _Tier.GOLD, "_Tier"),
    "an integer enum": (lambda: _Count.TWO, "_Count"),
    "a float subclass": (lambda: type("_Ratio", (float,), {})(0.5), "_Ratio"),
    "a bytes subclass": (lambda: type("_Raw", (bytes,), {})(b"x"), "_Raw"),
    "a date subclass": (lambda: type("_Day", (date,), {})(2026, 1, 2), "_Day"),
    "a datetime subclass": (lambda: type("_Moment", (datetime,), {})(2026, 1, 2, 3, tzinfo=_OFFSET), "_Moment"),
    "another time zone": (lambda: datetime(2026, 1, 2, 3, tzinfo=_Zone()), "datetime with a _Zone time zone"),
    "a named fixed offset": (lambda: datetime(2026, 1, 2, 3, tzinfo=timezone(timedelta(hours=2), "CET")),
                             "datetime with a named time zone"),
}


@pytest.mark.parametrize("case", _OTHER_TYPES)
def test_a_type_that_no_site_loader_builds_is_refused_by_its_place_and_type(case):
    """A Site holds only what its loaders build, so nothing has to guess whether a class stores what it shows."""
    build, kind = _OTHER_TYPES[case]
    with pytest.raises(ContentError) as refused:
        site_admission.bounded_site_value({"properties": {"box": [1, build()]}}, "Site 'plant-a'")
    assert (refused.value.diagnostic.code, str(refused.value)) == (
        "content.invalid-type", f"Site 'plant-a' {_unsupported(kind, 'properties.box[1]')}")


_HASHABLE_BASES = (tuple, frozenset, str, int, float, bytes, date, datetime, object)


@pytest.mark.parametrize("base,role", [
    *((base, "value") for base in (dict, list, set, *_HASHABLE_BASES)),
    *((base, "mapping key") for base in _HASHABLE_BASES),
])
def test_a_refused_type_runs_none_of_its_code(armed, base, role):
    arguments = {date: (2026, 1, 2), datetime: (2026, 1, 2)}.get(base, ())
    value = _watched(base)(*arguments)
    document = {"box": value} if role == "value" else {"box": {value: 1}}
    armed()
    with pytest.raises(ContentError, match=f"holds a {role} of type _Watched at box, which no Site file can hold"):
        site_admission.bounded_site_value(document, "Site 'plant-a'")


def test_a_time_zone_runs_none_of_its_code(armed):
    zones = [_watched(tzinfo)(), timezone(_watched(timedelta)(hours=2)), timezone(timedelta(0), _watched(str)("UTC"))]
    documents = [{"box": datetime(2026, 1, 2, tzinfo=zone)} for zone in zones]
    armed()
    for document in documents:
        with pytest.raises(ContentError, match="of type datetime with a (_Watched|named) time zone at box"):
            site_admission.bounded_site_value(document, "Site 'plant-a'")


class _Claims:
    """An object whose `__class__` claims a type it is not, so `isinstance` would take it for one."""

    def __init__(self, claimed):
        self._claimed = claimed

    @property
    def __class__(self):  # pyright: ignore[reportIncompatibleMethodOverride]
        return self._claimed


@pytest.mark.parametrize("value,kind,place,role", [
    pytest.param(lambda: Path("x"), type(Path("x")).__name__, "box", "value", id="path"),
    pytest.param(lambda: deque([1]), "deque", "box", "value", id="deque"),
    pytest.param(lambda: {"a": {_Opaque(): 1}}, "_Opaque", "box.a", "mapping key", id="object key"),
    pytest.param(lambda: {1: {"a": _Opaque()}}, "_Opaque", "box", "value", id="below a key that is not text"),
    pytest.param(lambda: {("a", (_Opaque(),)): 1}, "_Opaque", "box", "value", id="inside a tuple key"),
    pytest.param(lambda: {(_Opaque(),)}, "_Opaque", "box", "value", id="inside a set member"),
    pytest.param(lambda: ({"a": 1}, {"b": [_Opaque()]}), "_Opaque", "box[1].b[0]", "value", id="deep"),
    *(pytest.param(lambda claimed=claimed: _Claims(claimed), "_Claims", "box", "value",
                   id=f"an object that claims {claimed.__name__}") for claimed in (str, int, bytes, list, dict)),
])
def test_a_value_no_site_file_can_hold_is_refused_with_the_supported_forms(value, kind, place, role):
    """The place stops at the last mapping key that is text or list position that leads to the value."""
    with pytest.raises(ContentError) as refused:
        site_admission.bounded_site_value({"box": value()}, "Site 'plant-a'")
    assert (refused.value.diagnostic.code, str(refused.value)) == (
        "content.invalid-type", f"Site 'plant-a' {_unsupported(kind, place, role=role)}")


_TEXT = type("_Text", (str,), {})


@pytest.mark.parametrize("field,value,owner,place,held", [
    ("name", _TEXT("plant-a"), "A Site passed from Python", "name", "value of type _Text"),
    *((field, _TEXT("x"), "Site 'plant-a'", field, "value of type _Text") for field in ("subscription", "resource_group", "location")),
    ("labels", {_TEXT("a"): "b"}, "Site 'plant-a'", "labels", "mapping key of type _Text"),
    ("labels", OrderedDict(a="b"), "Site 'plant-a'", "labels", "value of type OrderedDict"),
    ("properties", {"a": _TEXT("b")}, "Site 'plant-a'", "properties.a", "value of type _Text"),
    ("parameters", {"a": [_TEXT("b")]}, "Site 'plant-a'", "parameters.a[0]", "value of type _Text"),
    ("required_features", (_TEXT(FEATURE),), "Site 'plant-a'", "required_features[0]", "value of type _Text"),
    ("required_features", _Point(FEATURE, FEATURE), "Site 'plant-a'", "required_features", "value of type _Point"),
    ("_layers", (SiteLayer(_TEXT("sites/a.yaml"), {}),), "Site 'plant-a'", "origin", "value of type _Text"),
    ("_layers", (SiteLayer("sites/a.yaml", {"parameters": {"a": _TEXT("b")}}),), "sites/a.yaml", "parameters.a", "value of type _Text"),
    ("_layers", (SiteLayer("sites/a.yaml", {}, (_TEXT(FEATURE),)),), "sites/a.yaml", "required_features[0]", "value of type _Text"),
])
def test_every_field_of_a_site_holds_only_the_types_its_loaders_build(field, value, owner, place, held):
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus")
    setattr(site, field, value)
    with pytest.raises(ContentError) as refused:
        site_admission.private_site_copy(site)
    assert str(refused.value).startswith(f"{owner} holds a {held} at {place}, which no Site file can hold.")


@pytest.mark.parametrize("kind,build", [
    ("_Watched", lambda: _watched_site()), ("_Claims", lambda: _Claims(Site)), ("dict", lambda: {"name": "plant-a"}),
])
def test_only_a_plain_site_is_read(kind, build):
    with pytest.raises(ContentError) as refused:
        site_admission.private_site_copy(build())
    assert (refused.value.diagnostic.code, str(refused.value)) == ("content.invalid-type", SITE_TYPE.format(kind=kind))


@pytest.mark.parametrize("layers", [
    lambda layer: [layer],
    lambda layer: (type("_Layer", (SiteLayer,), {})(layer.origin, layer.data),),
    lambda layer: (SiteLayer(layer.origin, layer.data, path=cast(Path, "sites/fleet.yaml")),),
], ids=["a list", "a SiteLayer subclass", "a path that is text"])
def test_layers_that_loading_does_not_build_are_refused(layers):
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                _layers=layers(SiteLayer("sites/fleet.yaml", {})))
    with pytest.raises(ContentError) as refused:
        site_admission.private_site_copy(site)
    assert (refused.value.diagnostic.code, str(refused.value)) == (
        "content.invalid-type",
        "Site 'plant-a' carries file layers in a form that Site Ops does not build. Load the Site again, or build it "
        "without `_layers`.")


@pytest.mark.parametrize("features,kind", [(FEATURE, "str"), ({FEATURE: 1}, "dict"), (3, "int")])
def test_required_features_that_are_not_a_sequence_of_names_are_refused(features, kind):
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus")
    site.required_features = features
    with pytest.raises(ContentError) as refused:
        site_admission.private_site_copy(site)
    assert (refused.value.diagnostic.code, str(refused.value)) == (
        "content.invalid-type",
        f"Site 'plant-a' holds required features of type {kind}. Use a tuple of feature names.")


@pytest.mark.parametrize("route", ["validate", "plan"])
def test_a_refused_site_is_checked_on_the_copy_that_admission_read(root, monkeypatch, route):
    """A Site that admission refuses after it took its copy stays in the later checks as that copy, so a caller that
    changes its own Site meanwhile changes nothing they read."""
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"},
                parameters={ALL: True})
    orchestrator, manifest = Orchestrator(root), root / "manifests" / "widget.yaml"
    seen, admissions = [], []
    tier, admit = orchestrator._resolve_manifest_parameters, orchestrator._admit

    def recorded(manifest, checked):
        seen.append(checked)
        return tier(manifest, checked)

    monkeypatch.setattr(orchestrator, "_resolve_manifest_parameters", recorded)
    monkeypatch.setattr(orchestrator, "_admit", lambda given: admissions.append(admit(given)) or admissions[-1])
    result = (orchestrator.validate if route == "validate" else orchestrator.build_plan)(manifest, sites=[site])
    assert [code for code in _codes(result) if code != "validation.failed"] == ["content.site-feature-undeclared"]
    # The plan passes validation a copy of the caller's Site, so only the admission's own copy tells the two apart.
    (checked,), (admission,) = seen, admissions
    assert checked is admission.copy


def test_a_plan_reads_the_site_that_validation_admitted(root, monkeypatch):
    """Validation and the plan admit each Site once, so they cannot read two different admissions of it."""
    orchestrator, manifest = Orchestrator(root), root / "manifests" / "widget.yaml"
    admissions, planned = [], []
    admit, skipped = orchestrator._admit, orchestrator._static_step_skip_reason
    monkeypatch.setattr(orchestrator, "_admit", lambda given: admissions.append(admit(given)) or admissions[-1])
    monkeypatch.setattr(orchestrator, "_static_step_skip_reason",
                        lambda step, given: planned.append(given) or skipped(step, given))
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"})
    assert orchestrator.build_plan(manifest, sites=[site]).status is PlanStatus.PLANNED
    (admission,) = admissions
    assert planned and all(given is admission.copy for given in planned)


def test_declared_features_come_with_values_that_the_caller_cannot_change(root):
    site = _python_site(False)
    site.required_features = ()
    declared = Orchestrator(root).declare_needed_features(site)
    _change(site)
    assert declared.required_features == (FEATURE,) and _state(declared) == _state(_python_site(False))


def test_feature_names_are_compared_only_as_text(root):
    """RUP7-C: a name that is not text is refused as an invalid name, each one, with no comparison that reads into
    it, and a name listed twice is read once."""
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", labels={"environment": "dev"},
                required_features=cast(Any, ([1], [1], "step-reports/v1", "step-reports/v1")))
    diagnostics = admit_site(site, INTERFACE, INTERFACE.feature_names).diagnostics
    assert [(item.code, item.private_detail.split(".")[0]) for item in diagnostics] == [
        ("content.invalid-type", "Site 'plant-a' lists an invalid feature name, of another type"),
    ] * 2


def test_site_from_data_copies_the_callers_data_under_the_limits():
    """RUP7-D: data a caller passes without layers is read under the Site value limits, and the Site keeps its own
    copy, so a later change to the caller's data changes nothing."""
    data = {"name": "plant-a", "subscription": "00000000-0000-0000-0000-000000000001", "location": "eastus",
            "labels": {"environment": "dev"}}
    site = Site.from_data(data, source="python", default_name="plant-a")
    data["labels"]["environment"] = "prod"
    assert site.labels == {"environment": "dev"} and site._layers[0].data["labels"] == {"environment": "dev"}
    with pytest.raises(ContentError) as refused:
        Site.from_data({**data, "properties": {"box": _nested_value("list")}}, source="python", default_name="x")
    assert (refused.value.diagnostic.code, str(refused.value)) == ("content.site-too-large", f"Site 'python' {DEEP}")


EVERY_TAG = (
    "properties:\n"
    "  binary: !!binary eA==\n  flag: true\n  ratio: 0.5\n  count: 7\n  box: {a: [b]}\n  nothing: null\n"
    "  ordered: !!omap [{a: 1}, {b: 2}]\n  pairs: !!pairs [{a: 1}, {a: 2}]\n  items: [a, [b]]\n"
    "  members: !!set {a, b}\n  text: text\n  day: 2026-01-01\n  moment: 2026-01-01T10:00:00+02:00\n"
)


@pytest.mark.parametrize("route", ["Site file", "--site-file", "answer file", "JSON answer file", "saved Site"])
def test_every_input_route_reads_what_the_site_loaders_build(root, tmp_path, route):
    """R-1: a Site file that holds a value of every YAML tag, a Site read with `--site-file`, answers from a YAML or
    JSON file, and a Site that `inputs` saves are each admitted with the values and types they hold."""
    orchestrator = Orchestrator(root)
    if route in ("Site file", "--site-file"):
        path = root / "sites" / "plant-a.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(SITE_HEADER + EVERY_TAG, encoding="utf-8")
        site = orchestrator.load_site("plant-a") if route == "Site file" else load_direct_site(path)
    else:
        answers = {"siteName": "plant-a", "subscription": "00000000-0000-0000-0000-000000000001",
                   "resourceGroup": "rg-plant-a", "location": "eastus", ALL: False}
        values = tmp_path / ("answers.json" if route == "JSON answer file" else "answers.yaml")
        document = {"apiVersion": "siteops.inputs/v1", "kind": "SiteInputValues", "values": answers}
        values.write_text(json.dumps(document) if route == "JSON answer file" else yaml.safe_dump(document),
                          encoding="utf-8")
        site = _contract(root).resolve(values_file=values)
        if route == "saved Site":
            saved = tmp_path / "saved.yaml"
            saved.write_text(yaml.safe_dump(cli._site_for_file(orchestrator.site_to_save(site)), sort_keys=False),
                             encoding="utf-8")
            site = load_direct_site(saved)
    admitted = orchestrator.admitted_site(site)
    assert _shape(site_containers(admitted)) == _shape(site_containers(site))
    assert orchestrator.validate(root / "manifests" / "widget.yaml", sites=[site]).diagnostics == ()


def test_the_depth_limit_reads_a_value_at_the_limit_and_refuses_one_level_more():
    """The limit counts the collections on the way to a value, so 100 nested lists are read, and 101 are not."""
    assert site_admission.bounded_site_value(_nested_value("list", 100), "Site 'plant-a'") == _nested_value("list", 100)
    with pytest.raises(ContentError, match=DEEP):
        site_admission.bounded_site_value(_nested_value("list", 101), "Site 'plant-a'")


def test_a_site_file_nested_past_the_depth_limit_fails_to_load(root):
    """A Site file written past the nesting limit is refused as the parser reads it, naming the file."""
    (root / "sites").mkdir(exist_ok=True)
    path = root / "sites" / "plant-a.yaml"
    path.write_text(SITE_HEADER + "properties:\n  box: " + "[" * 150 + "leaf" + "]" * 150 + "\n", encoding="utf-8")
    with pytest.raises(ContentError) as refused:
        Orchestrator(root).load_site("plant-a")
    assert (refused.value.diagnostic.code, str(refused.value)) == (
        "content.yaml-too-deep",
        "sites/plant-a.yaml nests more than 100 levels deep as written. Write it with fewer levels. "
        "Reading stopped at line 9.",
    )
    assert [item.code for item in _validate(root).diagnostics if item.code == "content.yaml-too-deep"] == [
        "content.yaml-too-deep"]


@pytest.mark.parametrize("kind", ["itself", "repeated"])
def test_admission_refuses_a_value_that_contains_itself_or_repeats_past_the_limit(root, kind):
    if kind == "itself":
        value: Any = {"k": "v"}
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
    site_file = root / "sites" / "plant-a.yaml"
    site_file.parent.mkdir(parents=True, exist_ok=True)
    site_file.write_text(
        "apiVersion: siteops/v1\nkind: Site\nname: plant-a\nsubscription: 00000000-0000-0000-0000-000000000001\n"
        "resourceGroup: rg-plant-a\nlocation: eastus\nlabels: {environment: dev}\nproperties:\n" + _doubled(5),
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


def test_a_tuple_or_set_in_a_site_keeps_its_value_through_admission(root):
    """The walk reads into a tuple or set and gives it back with its type, as admission did before. It reads a
    mapping key that is a tuple too, and keeps it and every other key as the Site holds it."""
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                properties={"box": ("a", ["b"]), "kept": {"c", ("d",)},
                            "keyed": {("e", ("f",)): 1, 2: "two", None: 3}})
    admitted = Orchestrator(root).admitted_site(site).properties
    assert admitted["box"] == ("a", ["b"])
    assert type(admitted["kept"]) is set and admitted["kept"] == {"c", ("d",)}
    assert admitted["keyed"] == {("e", ("f",)): 1, 2: "two", None: 3}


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


@pytest.mark.parametrize("members", [set])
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
    members = _members(value)
    if members is not None:
        found.add(type(value))
        for member in members:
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
            try:
                copied = site_admission.bounded_site_value(document, "Site 'plant-a'")
            except ContentError:
                problems.append(f"The walk refuses what {tag} builds.")
                continue
            if _shape(copied) != _shape(document):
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
    ("[1, 2]", "refuses"),
])
def test_the_loader_guard_needs_a_fixture_with_members_that_the_walk_counts(monkeypatch, text, problem):
    """A fixture for the deque constructor that builds an empty deque shows nothing, and one with members shows
    that the walk refuses a deque, a type that no Site file holds."""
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
    shallow, deep = _walk_peak(30), _walk_peak(90)
    assert deep <= 2_000 * 90 and deep < 4.5 * shallow, (shallow, deep)


def test_yaml_pairs_count_toward_the_value_limit(root):
    """!!pairs loads as a list of tuples, so aliases inside it count each use, as they do in a mapping."""
    (root / "sites").mkdir(exist_ok=True)
    (root / "sites" / "plant-b.yaml").write_text(
        "apiVersion: siteops/v1\nkind: Site\nname: plant-b\nsubscription: 00000000-0000-0000-0000-000000000001\n"
        "resourceGroup: rg-plant-b\nlocation: eastus\nlabels: {environment: dev}\nproperties:\n"
        + _doubled(5, pairs=True),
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
    cyclic: dict[str, Any] = {"k": "v"}
    cyclic["self"] = cyclic
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", properties={"box": "small"},
                _layers=(SiteLayer("sites/fleet.yaml", {"properties": {"box": cyclic}}),))
    with pytest.raises(ContentError, match="sites/fleet.yaml holds a mapping or list that contains itself.") as refused:
        Orchestrator(root).admitted_site(site)
    assert refused.value.diagnostic.code == "content.site-too-large"
    fleet = root / "sites" / "fleet.yaml"
    fleet.parent.mkdir(parents=True, exist_ok=True)
    fleet.write_text(
        "apiVersion: siteops/v1\nkind: SiteTemplate\nproperties:\n  box:\n" + _doubled(5, indent="    "),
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


def test_an_admitted_site_carries_a_rename_only_while_the_content_renames_it(root):
    """The carried parameters are read from the Site and the content each time, so content that no longer renames
    a parameter reads the Site's old name as written."""
    admitted = Orchestrator(root).admitted_site(Site(
        "plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters={OLD: True},
        required_features=(FEATURE,),
    ))
    assert Orchestrator(root).carried_site(admitted).parameters == {VAULT: True}
    _without_renames(root)
    assert Orchestrator(root).carried_site(admitted).parameters == {OLD: True}


def test_admission_keeps_its_own_copy_of_the_files_a_site_merged(root):
    _write(root / "sites" / "plant-a.yaml", _site(parameters={OLD: True}))
    orchestrator = Orchestrator(root)
    site = orchestrator.load_site("plant-a")
    orchestrator.admitted_site(site)
    site._layers[0].data["parameters"][OLD] = False
    again = orchestrator.admitted_site(orchestrator.load_site("plant-a"))
    assert again._layers[0].data["parameters"] == {OLD: True}


def test_reading_a_renamed_parameter_leaves_the_site_unchanged(root):
    """Each consumer reads a renamed parameter through a view computed from the Site and the content, so no read
    changes the Site or the files it merged. A reference to the old name reads the value the merge keeps."""
    _fleet(root, parameters={OLD: {"a": 1}, "widgetSize": 2})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", parameters={VAULT: True},
                                                  requiredFeatures=[FEATURE]))
    admitted = _admitted(root)

    def state(site):
        return list(site.parameters.items()), site.labels, site.properties, [layer.data for layer in site._layers]

    before = copy.deepcopy(state(admitted))
    interface = Orchestrator(root).content_interface()
    assert admit_site(admitted, interface, interface.feature_names).diagnostics == ()
    assert list(carried_site(admitted, interface).parameters.items()) == [(VAULT, True), ("widgetSize", 2)]
    assert site_admission.carried_parameters(admitted, interface) == ({VAULT: True, "widgetSize": 2}, {})
    assert list(site_admission.reference_parameters(admitted, interface).items()) == [
        (VAULT, True), (OLD, True), ("widgetSize", 2)]
    assert site_admission.changed_settings(admitted, interface) == ((f"parameters.{VAULT}", True),)
    assert state(admitted) == before


def test_the_single_step_api_admits_its_site(root):
    orchestrator = Orchestrator(root)
    manifest = orchestrator.load_manifest(root / "manifests" / "widget.yaml")
    site = Site("plant-a", "00000000-0000-0000-0000-000000000001", "rg", "eastus", parameters={OLD: True})
    parameters = _resolve_step(orchestrator, manifest, site)
    assert parameters[VAULT] is True and OLD not in parameters
    conflicted = Site("plant-b", "00000000-0000-0000-0000-000000000001", "rg", "eastus",
                      parameters={OLD: True, VAULT: True})
    with pytest.raises(ContentError) as caught:
        _resolve_step(orchestrator, manifest, conflicted)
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
    assert orchestrator.carried_site(renamed).parameters == orchestrator.carried_site(native).parameters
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
    # Python writes no integer of more than 4,300 digits in decimal.
    (f"[{HUGE:#x}, {{? {-HUGE:#x} : a}}]", [f"{HUGE:#x}", {f"{-HUGE:#x}": "a"}]),
    ("[.nan, {2026-01-01: .inf}]", [".nan", {"2026-01-01": ".inf"}]),
    (f"[!!set {{b, a, {HUGE:#x}, .inf, 2026-01-01, 2, true}}]", [[".inf", f"{HUGE:#x}", "2026-01-01", "a", "b", 2, True]]),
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
    """YAML for a mapping under `key` that holds 71,080 values once its aliases expand.

    A thousand of them are written out, so aliases supply less of the document than the parser's alias rule
    refuses.
    """
    numbers = ", ".join(str(number) for number in range(1000))
    return (f"  {key}:\n    a: &{prefix}a [{numbers}]\n    b: &{prefix}b [{', '.join([f'*{prefix}a'] * 10)}]\n"
            f"    c: [{', '.join([f'*{prefix}b'] * 6)}]\n")


def _doubled(levels, indent="  ", pairs=False):
    """YAML for values `v0` to `v<levels>`, each holding the one before it twice, from 4,000 written numbers.

    They hold about 4,000 times 2 to the power `levels + 1` values once the aliases expand, and the written
    numbers keep aliases below the share of the document that the parser's alias rule refuses.
    """
    numbers = ", ".join(str(number) for number in range(4000))
    entry = "!!pairs [left: *v{p}, right: *v{p}]" if pairs else "{{left: *v{p}, right: *v{p}}}"
    return f"{indent}v0: &v0 [{numbers}]\n" + "".join(
        f"{indent}v{n}: &v{n} " + entry.format(p=n - 1) + "\n" for n in range(1, levels + 1))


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
    selects Sites by label reports it with the incomplete target set, whether or not the selector would match it."""
    files, owner, source = _MERGED_ROUTES[route]
    manifest = _labelled(root)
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
    for selector in ("tier=gold", "tier=silver", "environment=dev", "environment=prod"):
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
    manifest = _labelled(root)
    _cyclic_files(root, {
        "sites/fleet.yaml": TEMPLATE_HEADER + "properties:\n" + _aliased("f", "box"),
        "sites/plant-x.yaml": _SITE_X + "inherits: fleet.yaml\nproperties:\n  box: small\n" + _aliased("x", "siteBox"),
    })
    orchestrator = Orchestrator(root)
    assert orchestrator.load_site("plant-x").properties["box"] == "small"
    assert _selected(orchestrator, manifest, "tier=gold") == ["plant-a", "plant-b", "plant-x"]


def test_a_site_file_read_on_its_own_is_read_under_the_value_limit(tmp_path):
    path = tmp_path / "plant-a.yaml"
    path.write_text(SITE_HEADER + "properties:\n" + _doubled(5), encoding="utf-8")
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
        segments = path.split(".")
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
    assert isinstance(operation.details, DeploymentOperation) and operation.details.parameters is not None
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
    old, new = item.path.split(".")[1:], item.replacement.split(".")[1:]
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
        _resolve_step(orchestrator, loaded, orchestrator.load_site("plant-0"))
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
        _resolve_step(orchestrator, loaded, orchestrator.load_site("plant-1"))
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
            _resolve_step(orchestrator, loaded, orchestrator.load_site("plant-a"))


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
    assert _warnings(lambda: _resolve_step(orchestrator, loaded, orchestrator.load_site("plant-a"))) == [
        (PARAMETER_PATH_RENAMED, "parameters", 1)]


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
    """A Manifest that composes one resource set for each name in the Site property `sets`."""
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
    pytest.param(dict(own={"sets": ["one"]}), "sites/plant-a.yaml", id="the Site"),
    pytest.param(dict(parent={"sets": ["one"]}), "sites/fleet.yaml", id="its parent"),
    pytest.param(dict(parent={"sets": ["two"]}, local={"sets": ["one"]}), "sites.local/plant-a.yaml",
                 id="its overlay"),
])
def test_a_for_each_on_a_property_names_the_file_that_set_it(root, files, origin):
    """A forEach reads the Site's properties as its files wrote them, so the plan names the file that chose each
    composition source."""
    manifest = _for_each_sets(root, **files)
    result = Orchestrator(root).build_plan(manifest, intent=PlanIntent.DESCRIBE)
    assert result.status is PlanStatus.PLANNED and result.plan is not None, result.diagnostics
    composition = result.plan.targets[0].composition
    assert composition is not None and [source.selected_by for source in composition.sources] == [origin]


@pytest.mark.parametrize("old,new", [
    ("parameters.oldBox.val", "parameters.newBox.val"),
    ("parameters.oldBox.val", "parameters.newVal"),
    ("parameters.oldVal", "parameters.newBox.val"),
    ("labels.tier", "labels.widgetTier"),
    ("properties.oldMode", "properties.newMode"),
    ("properties.oldBox.val", "properties.newBox.val"),
])
def test_a_rename_names_top_level_parameters_only(old, new):
    """A Site reads a renamed setting through a view of its top-level parameters, so the content interface refuses
    any other rename when it loads, and validate and package build refuse it with the interface."""
    document = {
        "apiVersion": "siteops/v1", "kind": "ContentInterface",
        "features": [{"name": FEATURE, "sitePaths": {new: "standard"}}],
        "deprecatedSitePaths": [{"path": old, "replacement": new}],
    }
    with pytest.raises(ContentInterfaceError) as raised:
        parse_content_interface(document)
    assert (raised.value.diagnostic.code, str(raised.value)) == ("content.invalid-type", (
        "The content interface contracts/content-interface.yaml is invalid: deprecatedSitePaths supports only "
        f"top-level parameters, such as parameters.oldName to parameters.newName, not {old} to {new}. Use "
        "top-level parameters, or install a newer Site Ops engine if this content needs one."))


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
    codes = []
    assert _warnings(lambda: codes.extend(_codes(orchestrator.validate(manifest)))) == []
    assert codes == ["content.site-path-conflict"]
    loaded = orchestrator.load_manifest(manifest)
    with pytest.raises(ContentError) as raised:
        _resolve_step(orchestrator, loaded, orchestrator.load_site("plant-a"))
    assert raised.value.diagnostic.code == "content.site-path-conflict"


def test_a_static_step_file_refused_for_a_computed_name_does_not_warn_first(root):
    """S7: the file's literal old name warns only once no Site refuses the file."""
    manifest = _step_files(root, [{OLD: True, "{{ site.labels.new }}": False}], {"new": VAULT})
    orchestrator = Orchestrator(root)
    codes = []
    assert _warnings(lambda: codes.extend(_codes(orchestrator.validate(manifest)))) == []
    assert codes == ["content.site-path-conflict"]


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
    codes = []
    assert _warnings(lambda: codes.extend(_codes(orchestrator.validate(manifest)))) == []
    assert codes == ["content.site-path-conflict"]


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


@pytest.mark.parametrize("interface", ["none", "no rename"])
def test_validate_resolves_no_parameter_name_for_content_that_renames_no_parameter(root, interface, monkeypatch):
    """S8: with no parameter rename, validate reads parameter files as before, resolving none of their names."""
    if interface == "none":
        (root / "contracts" / "content-interface.yaml").unlink()
    else:
        _no_renames(root)
        _interface(root, {"labels.widgetTier": "basic"})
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


def test_an_admitted_site_keeps_the_order_its_files_wrote(root, caplog):
    """A parent sets the new name before another key, and a child sets the old name. The admitted Site keeps the
    order its files wrote, admitting it again gives the same Site in the same order, the carried parameters keep
    the setting at the first place either name holds, and its warning logs once for each Orchestrator."""
    _fleet(root, parameters={VAULT: False, "widgetName": "c1"})
    _write(root / "sites" / "plant-a.yaml", _site(inherits="fleet.yaml", requiredFeatures=[FEATURE],
                                                  parameters={OLD: True}))
    orchestrator = Orchestrator(root)
    site = orchestrator.load_site("plant-a")
    with caplog.at_level(logging.WARNING, logger="siteops"):
        admitted = orchestrator.admitted_site(site)
        again = orchestrator.admitted_site(admitted)
        cold = Orchestrator(root).admitted_site(admitted)
    assert [list(item.parameters.items()) for item in (admitted, again, cold)] == [
        [(VAULT, False), ("widgetName", "c1"), (OLD, True)]] * 3
    assert list(orchestrator.carried_site(admitted).parameters.items()) == [(VAULT, True), ("widgetName", "c1")]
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


def test_sites_whose_files_give_a_renamed_parameter_different_values_resolve_as_each_does_alone(root):
    """Two Sites can hold the same parameters in the same order while their files give a renamed parameter
    different values, since the last file that sets either name gives it. The cache keys on the parameters that a
    reference reads, so through one Orchestrator, in either order, each resolves as it does alone."""
    _write(root / "parameters" / "common.yaml", {"widgetName": f"v-{{{{ site.parameters.{VAULT} }}}}"})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["parameters"] = ["parameters/common.yaml"]
    path = _write(root / "manifests" / "widget.yaml", document)
    layers = (SiteLayer("sites/fleet.yaml", {"parameters": {VAULT: False}}),
              SiteLayer("sites/plant-typed.yaml", {"parameters": {OLD: True}}))
    sites = [_typed(labels={"environment": "dev"}, parameters={OLD: True, VAULT: False}, required_features=(FEATURE,),
                    _layers=files) for files in (layers, layers[::-1])]

    def resolved(engine, manifest, site):
        return engine._resolve_manifest_parameters(manifest, engine.admitted_site(site))[0]["widgetName"]

    cold = []
    for site in sites:
        engine = Orchestrator(root)
        cold.append(resolved(engine, engine.load_manifest(path), site))
    assert cold == ["v-True", "v-False"]
    for order in ((0, 1), (1, 0)):
        engine = Orchestrator(root)
        manifest = engine.load_manifest(path)
        assert [resolved(engine, manifest, sites[index]) for index in order] == [cold[index] for index in order]


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["metadata Site first", "metadata Site second"])
def test_metadata_under_an_overridden_old_name_plans_as_its_carried_parameters_cold_or_warm(root, order):
    """VS-1: a parent's value under an old name that the child's new name overrides never reaches the merge, so
    the check for composition metadata reads the carried parameters, as the cache key does. A Site whose
    overridden old name holds `_siteops` plans as one whose overridden old name holds false, through a new
    Orchestrator or one that planned the other first."""
    _template_parameters(root, things="array")
    _write(root / "contracts" / "things.yaml", {
        "apiVersion": "siteops/v1", "kind": "ParameterComposition", "name": "things",
        "collections": {"things": {"path": "things", "identity": {"name": "name"}}},
    })
    _write(root / "resource-sets" / "a.yaml", {"things": [{"name": "a1"}]})
    document = yaml.safe_load((root / "manifests" / "widget.yaml").read_text(encoding="utf-8"))
    document["parameterCompositions"] = ["contracts/things.yaml"]
    document["parameters"] = [{"path": "resource-sets/a.yaml", "collections": ["things"]}]
    manifest = _write(root / "manifests" / "widget.yaml", document)
    sites = [_typed(labels={"environment": "dev"}, parameters={OLD: old, VAULT: True}, required_features=(FEATURE,),
                    _layers=(SiteLayer("sites/fleet.yaml", {"parameters": {OLD: old}}),
                             SiteLayer("sites/plant-typed.yaml", {"parameters": {VAULT: True}})))
             for old in ({"_siteops": {}}, False)]
    cold = [_prepared_by(Orchestrator(root), manifest, site) for site in sites]
    engine = Orchestrator(root)
    assert [_prepared_by(engine, manifest, sites[index]) for index in order] == [cold[index] for index in order]
    assert cold == [{"things": [{"name": "a1"}], VAULT: True}] * 2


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
    orchestrator._merge_known_parameters(cast(DeploymentStep, manifest.steps[0]), site, manifest)["widgetName"] = "changed"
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
