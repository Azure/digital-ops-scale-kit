"""How Site files are read: the values they deliver and the refusals they give.

The tests pin what configured and saved Sites deliver to preparation, from the
file through overlays and templates, and how the Site readers refuse a file
they cannot read, on every route that reads one.
"""

import json
import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from siteops import cli, yamlio
from siteops.content_interface import read_content_interface
from siteops.diagnostics import REGISTRY, ContentError, public_entry, warning_code
from siteops.executor import DeploymentResult
from siteops.guided_inputs import load_direct_site
from siteops.models import Site
from siteops.orchestrator import Orchestrator
from siteops.planning import PlanIntent, PlanStatus, resolve_plan_value
from siteops.results import SiteStatus
from siteops.site_admission import bounded_site_value

SUB = "00000000-0000-0000-0000-000000000001"
HEAD = f"apiVersion: siteops/v1\nkind: Site\nname: plant\nsubscription: '{SUB}'\nresourceGroup: rg-plant\nlocation: eastus\n"
TEMPLATE = {
    "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
    "contentVersion": "1.0.0.0",
    "resources": [],
    "parameters": {
        "copied": {"type": "object", "nullable": True},
        "rendered": {"type": "string", "nullable": True},
        "tierName": {"type": "string", "nullable": True},
    },
}


class _Executor:
    def bind_tool_paths(self, **kwargs):
        pass

    def deploy_resource_group(self, **kwargs):
        return DeploymentResult(success=True, site_name=kwargs["site_name"], step_name=kwargs["step_name"],
                                deployment_name=kwargs["deployment_name"], outputs={})

    def close(self):
        pass


def _write(root: Path, relative: str, content) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(content, str):
        content = json.dumps(content) if path.suffix == ".json" else yaml.safe_dump(content, sort_keys=False)
    path.write_text(content, encoding="utf-8")
    return path


def _workspace(root: Path, site: str = HEAD, *, parameters=None, sites=("plant",), when=None) -> Path:
    """A workspace with one Site, one step and one manifest parameter file, returning the manifest path."""
    _write(root, "sites/plant.yaml", site)
    _write(root, "templates/widget.json", TEMPLATE)
    _write(root, "parameters/shared.yaml", parameters or {"tierName": "{{ site.labels.tier? }}"})
    step = {"name": "widget", "template": "templates/widget.json", "scope": "resourceGroup"}
    if when is not None:
        step["when"] = when
    manifest = {"apiVersion": "siteops/v1", "kind": "Manifest", "name": "widget",
                "parameters": ["parameters/shared.yaml"], "steps": [step]}
    if sites is not None:
        manifest["sites"] = list(sites)
    return _write(root, "manifests/widget.yaml", manifest)


def _engine(root: Path, **options) -> Orchestrator:
    return Orchestrator(root, executor=cast(Any, _Executor()), **options)


def _prepared(plan):
    """The parameters preparation gives the first step of the first target."""
    return resolve_plan_value(plan.targets[0].operations[0].details.parameters, {})


def _plan(root: Path, manifest: Path, **options):
    """The parameters preparation gives the first target, or the diagnostic codes when it refuses."""
    result = _engine(root, **options.pop("engine", {})).build_plan(
        manifest, intent=PlanIntent.EXECUTABLE, **options,
    )
    if result.status is not PlanStatus.PLANNED:
        return [item.code for item in result.diagnostics]
    assert result.plan is not None
    return _prepared(result.plan) if result.plan.targets and result.plan.targets[0].operations else {}


def _cli(monkeypatch, capsys, *arguments):
    """Run the CLI in this process and return its exit code, stdout and stderr."""
    monkeypatch.setattr(sys, "argv", ["siteops", *arguments])
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("No tool runs while Sites are read"))
    with pytest.raises(SystemExit) as exit_:
        cli.main()
    captured = capsys.readouterr()
    return exit_.value.code, captured.out, captured.err


def _nested(depth: int) -> str:
    """A flow list that nests `depth` lists deep."""
    return "[" * depth + "1" + "]" * depth


def _alias_chain(levels: int, per: int = 4) -> str:
    """Properties whose last value nests `levels * per` lists deep through aliases, at a shallow syntax depth."""
    lines = ["properties:", "  a0: &a0 " + _nested(per)]
    lines += [f"  a{i}: &a{i} " + "[" * per + f"*a{i - 1}" + "]" * per for i in range(1, levels)]
    return "\n".join(lines) + "\n"


# Values that configured and saved Sites deliver to preparation.

@pytest.mark.usefixtures("deterministic_local_tools")
def test_an_anchored_metadata_mapping_delivers_its_normalized_labels_through_an_alias(tmp_path):
    """Normalization runs on the file as loaded, so a bare `labels:` reads as `{}` wherever the alias leads."""
    site = (
        "apiVersion: siteops/v1\nkind: Site\nmetadata: &meta\n  name: plant\n  labels:\n"
        f"spec:\n  subscription: '{SUB}'\n  resourceGroup: rg-plant\n  location: eastus\n"
        "  properties:\n    copy: *meta\n"
    )
    manifest = _workspace(tmp_path, site, parameters={"copied": "{{ site.properties.copy }}"})
    assert _plan(tmp_path, manifest) == {"copied": {"name": "plant", "labels": {}}}


@pytest.mark.parametrize("overlay", ["# only a comment\n", "", "null\n", "[]\n"], ids=["comment", "empty", "null", "empty-list"])
def test_an_overlay_without_values_changes_nothing(tmp_path, overlay):
    _workspace(tmp_path, HEAD + "labels:\n  tier: gold\nproperties:\n  kept: 1\n")
    before = Orchestrator(tmp_path).load_site("plant")
    _write(tmp_path, "sites.local/plant.yaml", overlay)
    after = Orchestrator(tmp_path).load_site("plant")
    assert (after.labels, after.properties, after.parameters) == (before.labels, before.properties, before.parameters)


@pytest.mark.parametrize("content", ["false\n", "0\n", "''\n"], ids=["false", "zero", "empty text"])
@pytest.mark.parametrize("relative", ["sites/plant.yaml", "sites.local/plant.yaml", "sites/fleet.yaml", "saved.yaml"])
def test_a_site_file_that_holds_an_empty_value_other_than_null_is_refused(
    tmp_path, monkeypatch, capsys, relative, content,
):
    """`or {}` read each as an empty file, so an overlay changed nothing and a plan went on without it."""
    manifest = _workspace(tmp_path, HEAD + ("inherits: fleet.yaml\n" if relative == "sites/fleet.yaml" else ""))
    path = _write(tmp_path, relative, content)
    options = ["--site-file", str(path)] if relative == "saved.yaml" else []
    if options:
        _workspace(tmp_path, sites=None)
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "validate", str(manifest), *options)
    text = " ".join((out + err).split())
    assert code == 1 and "a mapping" in text and relative.rsplit("/")[-1] in text


# A set has no fixed order, so no template may write one into text.

_SET_ROUTES = ["configured", "saved", "python"]


def _set_site(root: Path, route: str, fields: str) -> dict:
    """Give the Site `fields`, YAML text, on one route, and return the options that select it."""
    if route == "configured":
        # A parent holds them, so the Site is one that a merge builds.
        _write(root, "sites/fleet.yaml", "apiVersion: siteops/v1\nkind: SiteTemplate\n" + fields)
        _write(root, "sites/plant.yaml", HEAD + "inherits: fleet.yaml\n")
        return {}
    if route == "saved":
        return {"sites": [load_direct_site(_write(root, "saved.yaml", HEAD + fields))]}
    return {"sites": [Site("plant", SUB, "rg-plant", "eastus", **yaml.safe_load(fields))]}


def _set_refusal(where: str, setting: str, use: str = "a template writes into text") -> str:
    return (
        f"Site 'plant' holds a set at {where}, which {use}. A set has no fixed order, so the text could change from "
        f"one run to the next. Write it as a list, or write {setting} as the exact text."
    )


_SETS_IN_TEXT = {
    "a property": ("properties:\n  tags: !!set {b, a}\n", "x {{ site.properties.tags }}", "properties.tags",
                   "properties.tags"),
    "a parameter": ("parameters:\n  tags: !!set {b, a}\n", "x {{ site.parameters.tags }}", "parameters.tags",
                    "parameters.tags"),
    "a mapping that holds one": (
        "properties:\n  box:\n    inner: [1, {tags: !!set {b, a}}]\n", "x {{ site.properties.box }}",
        "properties.box.inner[1].tags", "properties.box"),
    "pairs that hold one": (
        "parameters:\n  box: !!pairs [{k: !!set {b, a}}]\n", "x {{ site.parameters.box }}",
        "parameters.box[0][1]", "parameters.box"),
}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("route", _SET_ROUTES)
@pytest.mark.parametrize("case", _SETS_IN_TEXT)
@pytest.mark.parametrize("tier", ["manifest", "step"])
def test_a_set_that_a_template_writes_into_text_is_refused(tmp_path, route, case, tier):
    """A set of text values prints in another order in each run, so the text, such as a resource name, would too."""
    fields, template, where, setting = _SETS_IN_TEXT[case]
    manifest = _workspace(tmp_path, parameters={"rendered": template} if tier == "manifest" else {"tierName": "x"})
    if tier == "step":
        document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        document["steps"][0]["parameters"] = ["parameters/step.yaml"]
        _write(tmp_path, "parameters/step.yaml", {"rendered": template})
        _write(tmp_path, "manifests/widget.yaml", document)
    options = _set_site(tmp_path, route, fields)
    result = _engine(tmp_path).build_plan(manifest, intent=PlanIntent.EXECUTABLE, **options)
    assert not result.executable
    refused = {(item.code, item.detail) for item in result.diagnostics if item.content_diagnostic}
    assert refused == {("content.site-set-in-text", _set_refusal(where, setting))}


@pytest.mark.parametrize("sink", ["parameter name", "manifest path", "step path", "kubectl file", "condition",
                                  "condition in any"])
@pytest.mark.parametrize("route", _SET_ROUTES)
def test_a_set_that_any_other_template_reads_as_text_is_refused_by_validation(tmp_path, route, sink):
    template = "x-{{ site.properties.tags }}"
    manifest = _workspace(tmp_path, parameters={template: 1} if sink == "parameter name" else {"tierName": "x"})
    document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    (step,) = document["steps"]
    if sink == "manifest path":
        document["parameters"] = [f"parameters/{template}.yaml"]
    elif sink == "step path":
        step["parameters"] = [f"parameters/{template}.yaml"]
    elif sink == "kubectl file":
        document["steps"].append({"name": "apply", "type": "kubectl", "operation": "apply",
                                  "arc": {"name": "c", "resourceGroup": "rg"}, "files": [f"files/{template}.yaml"]})
    elif sink.startswith("condition"):
        condition = "{{ site.properties.tags == 'x' }}"
        step["when"] = condition if sink == "condition" else {"any": ["{{ site.properties.on == true }}", condition]}
    _write(tmp_path, "manifests/widget.yaml", document)
    options = _set_site(tmp_path, route, "properties:\n  tags: !!set {b, a}\n")
    use = "a condition compares as text" if sink.startswith("condition") else "a template writes into text"
    result = Orchestrator(tmp_path).validate(manifest, **options)
    assert {(item.code, item.subject) for item in result.diagnostics} == {("content.site-set-in-text", "site")}
    assert all(_set_refusal("properties.tags", "properties.tags", use) in item.private_detail
               for item in result.diagnostics)


@pytest.mark.parametrize("template", ["x {{ site.labels.tier }}", "{{ site.labels.tier? }}"])
def test_a_set_that_a_python_site_gives_as_a_label_is_refused_where_text_reads_it(tmp_path, template):
    """A Site file's labels must be text, so only a Site built in Python can hold one."""
    manifest = _workspace(tmp_path, parameters={"rendered": template})
    site = Site("plant", SUB, "rg-plant", "eastus", labels=cast(Any, {"tier": {"a", "b"}, "unread": {"c"}}))
    (refused,) = Orchestrator(tmp_path).validate(manifest, sites=[site]).diagnostics
    assert (refused.code, refused.private_detail) == (
        "content.site-set-in-text", _set_refusal("labels.tier", "labels.tier"))
    unread = _workspace(tmp_path, parameters={"rendered": "x {{ site.name }}"})
    assert Orchestrator(tmp_path).validate(unread, sites=[site]).diagnostics == ()


@pytest.mark.parametrize("route", _SET_ROUTES)
def test_a_set_that_a_template_passes_whole_keeps_its_value(tmp_path, route):
    """A value that is one template keeps its type, a condition can ask whether a set is empty, and a value beside a
    set in the same mapping is still written into text."""
    fields = "properties:\n  tags: !!set {b, a}\n  box: {tags: !!set {c}, name: gold}\n"
    parameters = {"whole": "{{ site.properties.tags }}", "box": "{{ site.properties.box }}",
                  "text": "x {{ site.properties.box.name }}"}
    manifest = _workspace(tmp_path, parameters=parameters, when="{{ site.properties.tags }}")
    options = _set_site(tmp_path, route, fields)
    engine = Orchestrator(tmp_path)
    assert engine.validate(manifest, **options).diagnostics == ()
    loaded = engine.load_manifest(manifest)
    (site,) = options.get("sites") or engine.resolve_sites(loaded)
    assert engine._resolve_manifest_parameters(loaded, site)[0] == {
        "whole": {"a", "b"}, "box": {"tags": {"c"}, "name": "gold"}, "text": "x gold"}


@pytest.mark.parametrize("redacted", [False, True], ids=["local", "redacted"])
def test_json_gives_the_remedy_for_a_set_that_a_template_writes_into_text(tmp_path, monkeypatch, capsys, redacted):
    manifest = _workspace(tmp_path, HEAD + "properties:\n  tags: !!set {b, a}\n",
                          parameters={"rendered": "x {{ site.properties.tags }}"})
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "validate", str(manifest), "--output", "json")
    (item,) = json.loads(out)["diagnostics"]
    assert (code, item["code"]) == (1, "content.site-set-in-text")
    assert "Write the setting as a list, or as the exact text" in item["guidance"]
    assert ("properties.tags" in err + out) is False or not redacted


# Python writes no integer past a digit limit, 4,300 by default, in decimal, so no template or deployment can.
# YAML reads one written in hexadecimal.

LIMIT = 10 ** 4300


@pytest.fixture
def digit_limit():
    """Change Python's digit limit for one test."""
    released = sys.get_int_max_str_digits()
    yield sys.set_int_max_str_digits
    sys.set_int_max_str_digits(released)


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("value", ["{n}", "{{box: [{n}]}}", "!!pairs [{{k: {n}}}]", "!!set {{{n}}}", "{{? {n} : 1}}"],
                         ids=["whole", "nested", "pairs", "set", "key"])
@pytest.mark.parametrize("container", ["properties", "parameters"])
def test_a_huge_integer_that_nothing_deploys_stops_no_command(tmp_path, container, value):
    """The cache key formatted every Site value, so one that nothing read stopped each command."""
    held = value.format(n=f"{LIMIT:#x}")
    manifest = _workspace(tmp_path, HEAD + f"{container}:\n  unread: {held}\n", parameters={"tierName": "x"})
    assert Orchestrator(tmp_path).validate(manifest).diagnostics == ()
    assert _plan(tmp_path, manifest) == {"tierName": "x"}
    (deployed,) = _engine(tmp_path).deploy(manifest).sites
    assert deployed.status is SiteStatus.SUCCEEDED


@pytest.mark.parametrize("wrap", [
    lambda n: n, lambda n: {"k": [n]}, lambda n: [("k", n)], lambda n: {n}, lambda n: {n: 1},
], ids=["whole", "nested", "pairs", "set", "key"])
def test_sites_that_differ_in_a_huge_integer_share_no_cached_parameters(tmp_path, wrap):
    manifest = _workspace(tmp_path, parameters={"copied": "{{ site.properties.held }}"})
    engine = Orchestrator(tmp_path)
    loaded = engine.load_manifest(manifest)
    for number in (LIMIT, LIMIT + 1, -LIMIT, LIMIT):
        site = Site("plant", SUB, "rg-plant", "eastus", properties={"held": wrap(number)})
        assert engine._resolve_manifest_parameters(loaded, site)[0] == {"copied": wrap(number)}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("written,place", [
    (".nan", "copied"), ("-.inf", "copied"), ("{k: [1.5, .inf]}", "copied.k[1]"),
])
def test_a_number_that_is_not_finite_is_refused_where_a_deployment_receives_it(tmp_path, written, place):
    """The parameter file is JSON, which has no such number, so the plan called ready what it could not send as JSON."""
    held = HEAD + f"properties:\n  held: {written}\n  unread: .nan\n"
    manifest = _workspace(tmp_path, held, parameters={"copied": "{{ site.properties.held }}"})
    result = _engine(tmp_path).build_plan(manifest, intent=PlanIntent.EXECUTABLE)
    assert not result.executable
    assert {(item.code, item.detail) for item in result.diagnostics if item.content_diagnostic} == {(
        "content.value-not-deployable",
        f"Plan value at 'plant.widget.parameters.{place}' holds a number that is not finite, which deployment cannot encode. Write a finite number or a string.",
    )}
    finite = _workspace(tmp_path, held.replace(written, "{k: [1.5, 1.0e+300]}", 1),
                        parameters={"copied": "{{ site.properties.held }}"})
    assert _plan(tmp_path, finite) == {"copied": {"k": [1.5, 1e300]}}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("written,template", [
    (".nan", "{{ site.properties.held }}"), (f"{10 ** 4300:#x}", "{{ site.properties.held }}"),
    ("!!set {b, a}", "x {{ site.parameters.held }}"),
], ids=["not finite", "huge integer", "set in text"])
def test_the_command_that_a_value_refusal_names_repeats_it(tmp_path, monkeypatch, capsys, written, template):
    """A CI log is redacted, so its reader depends on the command that the guidance names."""
    _workspace(tmp_path, HEAD + f"properties: {{held: {written}}}\nparameters: {{held: {written}}}\n")
    manifest = tmp_path / "manifests" / "widget.yaml"
    document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    document["steps"][0]["parameters"] = ["parameters/step.yaml"]
    _write(tmp_path, "manifests/widget.yaml", document)
    _write(tmp_path, "parameters/step.yaml", {"copied": template})

    def run(command, *output):
        code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), command, str(manifest), *output)
        return code, out, err

    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    code, out, _ = run("plan", "--output", "json")
    guidance = [item["guidance"] for item in json.loads(out)["diagnostics"] if item["code"].startswith("content.")]
    assert code == 1 and len(guidance) == 1
    named = re.findall(r"`siteops (\w+) <manifest>`", guidance[0])
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    for command in named:
        code, text, detail = run(command)
        text += detail
        assert (code, "Write it as a" in text or "Write a finite number" in text) == (1, True), command
    assert named == ["plan"]


# Each kind of authored file that a run of the Manifest opens.
_OPENED_FILES = {
    "Site": "sites/plant.yaml", "SiteTemplate": "sites/base.yaml", "overlay": "sites.local/plant.yaml",
    "Manifest parameters": "parameters/shared.yaml", "step parameters": "parameters/step.yaml",
    "include": "manifests/more.yaml", "composition": "compositions/set.yaml",
}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("command", ["validate", "plan", "deploy", "sites"])
@pytest.mark.parametrize("kind", _OPENED_FILES)
def test_a_file_that_cannot_be_opened_is_a_refusal_in_every_command(tmp_path, monkeypatch, capsys, kind, command):
    """A folder in place of a file raised `PermissionError` or `IsADirectoryError` with its full path."""
    root = tmp_path / "PRIVATE_WORKSPACE"
    manifest = _workspace(root, HEAD + "inherits: base.yaml\n")
    _write(root, "sites/base.yaml", "apiVersion: siteops/v1\nkind: SiteTemplate\nlabels: {environment: dev}\n")
    _write(root, "parameters/step.yaml", {"tierName": "x"})
    document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    document["steps"][0]["parameters"] = ["parameters/step.yaml"]
    if kind == "include":
        document["steps"].append({"include": "more.yaml"})
    if kind == "composition":
        document["parameterCompositions"] = ["compositions/set.yaml"]
    _write(root, "manifests/widget.yaml", document)
    broken = root / _OPENED_FILES[kind]
    broken.unlink(missing_ok=True)
    broken.mkdir(parents=True)
    arguments = {"sites": ["plant"], "deploy": [str(manifest), "--yes"]}.get(command, [str(manifest)])
    for redacted in ("0", "1"):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", redacted)
        code, out, err = _cli(monkeypatch, capsys, "-w", str(root), command, *arguments)
        if command == "sites" and kind not in ("Site", "SiteTemplate", "overlay"):
            continue
        assert code == 1
        if redacted == "1":
            assert "PRIVATE" not in out + err
        else:
            assert broken.name in out + err


HUGE_DETAIL = "holds an integer with more than {limit} digits, which"


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("held,place", [
    (lambda n: n, ""), (lambda n: {"k": [1, n]}, ".k[1]"), (lambda n: {"k": {n: 1}}, ".k.<key>"),
], ids=["whole", "nested", "key"])
@pytest.mark.parametrize("sign", [1, -1])
def test_a_huge_integer_that_a_deployment_would_send_is_refused_by_the_plan(tmp_path, held, place, sign):
    """The deployment's parameters are JSON, which Python would not write, after the plan called them ready."""
    manifest = _workspace(tmp_path, parameters={"copied": "{{ site.properties.n }}"})

    def planned(number):
        site = Site("plant", SUB, "rg-plant", "eastus", properties={"n": held(number)})
        return _engine(tmp_path).build_plan(
            manifest, intent=PlanIntent.EXECUTABLE, sites=[site])

    accepted = planned(sign * (LIMIT - 1))
    assert accepted.status is PlanStatus.PLANNED, accepted.diagnostics
    json.dumps(_prepared(accepted.plan))
    result = planned(sign * LIMIT)
    assert not result.executable
    assert {(item.code, item.detail) for item in result.diagnostics if item.content_diagnostic} == {(
        "content.value-not-deployable",
        f"Plan value at 'plant.widget.parameters.copied{place}' {HUGE_DETAIL.format(limit='4,300')} deployment cannot "
        "encode. Write it as a string.")}


@pytest.mark.parametrize("sink", ["text", "nested text", "parameter text", "label", "manifest path", "condition"])
def test_a_huge_integer_that_a_template_reads_as_text_is_refused_by_validation(tmp_path, sink):
    template, setting = {
        "text": ("x {{ site.properties.n }}", "properties.n"),
        "nested text": ("x {{ site.properties.box }}", "properties.box.k[0]"),
        "parameter text": ("x {{ site.parameters.n }}", "parameters.n"),
        "label": ("x {{ site.labels.n }}", "labels.n"),
        "manifest path": ("x", "properties.n"), "condition": ("x", "properties.n"),
    }[sink]
    manifest = _workspace(tmp_path, parameters={"rendered": template},
                          when="{{ site.properties.n == 'x' }}" if sink == "condition" else None)
    if sink == "manifest path":
        document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        document["parameters"] = ["parameters/x-{{ site.properties.n }}.yaml"]
        _write(tmp_path, "manifests/widget.yaml", document)

    def codes(number):
        site = Site("plant", SUB, "rg-plant", "eastus", labels={"n": number} if sink == "label" else {},
                    properties={"n": number, "box": {"k": [number]}}, parameters={"n": number})
        return [(item.code, item.subject, item.private_detail.split(" (step")[0])
                for item in Orchestrator(tmp_path).validate(manifest, sites=[site]).diagnostics]

    assert codes(LIMIT) == [(
        "content.value-not-deployable", "site",
        f"Site 'plant' {setting} {HUGE_DETAIL.format(limit='4,300')} Site Ops cannot write as text. Write it as a "
        "string.")]
    if sink != "manifest path":
        assert codes(LIMIT - 1) == []


def test_a_condition_can_ask_whether_a_huge_integer_is_set(tmp_path):
    site = Site("plant", SUB, "rg-plant", "eastus", properties={"n": LIMIT})
    assert Orchestrator(tmp_path)._evaluate_condition("{{ site.properties.n }}", site) is True


def _conditioned(root: Path, when, *, scope="resourceGroup", kind=None) -> Path:
    """A workspace whose one step carries `when`."""
    manifest = _workspace(root, parameters={"tierName": "x"}, when=when)
    document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    document["steps"][0]["scope"] = scope
    if kind == "kubectl":
        document["steps"] = [{"name": "widget", "type": "kubectl", "operation": "apply", "when": when,
                              "arc": {"name": "c", "resourceGroup": "rg"},
                              "files": ["files/{{ site.name }}-a.yaml", "files/{{ site.name }}-b.yaml"]}]
        for name in ("a", "b"):
            _write(root, f"files/plant-{name}.yaml", "kind: ConfigMap\n")
    return _write(root, "manifests/widget.yaml", document)


_UNCOMPARED = {"a set": ({"b", "a"}, "content.site-set-in-text"), "a huge integer": (LIMIT, "content.value-not-deployable")}
_COMPARED = "{{ site.properties.held == 'x' }}"


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("value", _UNCOMPARED)
@pytest.mark.parametrize("first,refused", [("true", False), ("false", True)])
def test_when_any_refuses_a_comparison_only_when_it_reaches_it(tmp_path, value, first, refused):
    """v1.0.0b7 stops at the first expression that passes, so one after it compares nothing."""
    held, code = _UNCOMPARED[value]
    manifest = _conditioned(tmp_path, {"any": [f"{{{{ site.properties.on == {first} }}}}", _COMPARED]})
    site = Site("plant", SUB, "rg-plant", "eastus", properties={"on": True, "held": held})
    assert [item.code for item in Orchestrator(tmp_path).validate(manifest, sites=[site]).diagnostics] == (
        [code] if refused else [])
    result = _engine(tmp_path).build_plan(
        manifest, intent=PlanIntent.EXECUTABLE, sites=[site])
    assert result.executable is not refused
    if not refused:
        assert result.plan is not None and result.plan.targets[0].operations[0].skip_reason is None


@pytest.mark.parametrize("value", _UNCOMPARED)
@pytest.mark.parametrize("scope,others,refused", [
    # A step in a resource group does not apply to a Site at subscription level.
    ("resourceGroup", None, False),
    # A step at subscription scope runs for the Site at subscription level, and reads this one's condition only
    # when there is no such Site, to decide whether the step needs one.
    ("subscription", ["shared"], False),
    ("subscription", [], True),
])
def test_a_step_that_does_not_apply_to_a_site_compares_nothing(tmp_path, value, scope, others, refused):
    held, code = _UNCOMPARED[value]
    manifest = _conditioned(tmp_path, _COMPARED, scope=scope)
    sites = [Site("plant", SUB, "" if others is None else "rg-plant", "eastus", properties={"held": held})]
    sites += [Site(name, SUB, "", "eastus", properties={"held": "x"}) for name in others or []]
    diagnostics = Orchestrator(tmp_path).validate(manifest, sites=sites).diagnostics
    assert [(item.code, item.subject, item.private_detail.endswith("(step: widget)")) for item in diagnostics] == (
        [(code, "site", True)] if refused else [])


@pytest.mark.parametrize("value", _UNCOMPARED)
def test_a_refused_condition_of_a_kubectl_step_is_reported_once(tmp_path, value):
    """Validation also reads the condition to choose which of the step's files to check."""
    held, code = _UNCOMPARED[value]
    manifest = _conditioned(tmp_path, _COMPARED, kind="kubectl")
    site = Site("plant", SUB, "rg-plant", "eastus", properties={"held": held})
    assert [item.code for item in Orchestrator(tmp_path).validate(manifest, sites=[site]).diagnostics] == [code]


@pytest.mark.parametrize("limit,digits,refused", [(700, 700, None), (700, 701, "700"), (0, 5000, None)])
def test_the_digit_limit_is_the_one_python_runs_with(tmp_path, digit_limit, limit, digits, refused):
    digit_limit(limit)
    manifest = _workspace(tmp_path, parameters={"rendered": "x {{ site.properties.n }}"})
    site = Site("plant", SUB, "rg-plant", "eastus", properties={"n": 10 ** (digits - 1)})
    details = [item.private_detail for item in Orchestrator(tmp_path).validate(manifest, sites=[site]).diagnostics]
    assert [HUGE_DETAIL.format(limit=refused) in detail for detail in details] == ([True] if refused else [])


def test_a_python_without_a_digit_limit_has_none(tmp_path, monkeypatch, digit_limit):
    """Python 3.10 gained the limit in a patch release."""
    digit_limit(0)
    monkeypatch.delattr(sys, "get_int_max_str_digits")
    manifest = _workspace(tmp_path, parameters={"rendered": "x {{ site.properties.n }}"})
    site = Site("plant", SUB, "rg-plant", "eastus", properties={"n": LIMIT})
    assert Orchestrator(tmp_path).validate(manifest, sites=[site]).diagnostics == ()


# A nested overlay or template that writes a bare `labels:` without `spec` keeps
# clearing the labels before it, as v1.0.0b7 does. `spec: {}` keeps them.

def _layered(root: Path, route: str, *, with_spec: bool) -> dict:
    """Write a Site whose labels a later nested file clears, and return the Orchestrator options for the route."""
    clearing = "apiVersion: siteops/v1\nkind: {kind}\nmetadata:\n  labels:\n" + ("spec: {{}}\n" if with_spec else "")
    nested = (
        f"apiVersion: siteops/v1\nkind: Site\nmetadata:\n  name: plant\n  labels:\n    tier: gold\n"
        f"spec:\n  subscription: '{SUB}'\n  resourceGroup: rg-plant\n  location: eastus\n"
    )
    _workspace(root, nested)
    if route == "local overlay":
        _write(root, "sites.local/plant.yaml", clearing.format(kind="Site"))
        return {}
    if route == "extra directory":
        _write(root, "extra/plant.yaml", clearing.format(kind="Site"))
        return {"extra_trusted_sites_dirs": [root / "extra"]}
    _write(root, "sites/grand.yaml", "apiVersion: siteops/v1\nkind: SiteTemplate\nmetadata:\n  labels:\n    tier: gold\n")
    _write(root, "sites/parent.yaml", clearing.format(kind="SiteTemplate") + "inherits: grand.yaml\n")
    _write(root, "sites/plant.yaml", nested.replace("  labels:\n    tier: gold\n", "") + "inherits: parent.yaml\n")
    return {}


ROUTES = ["local overlay", "extra directory", "template chain"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("with_spec", [False, True], ids=["bare", "with-spec"])
def test_a_bare_nested_labels_key_keeps_its_released_effect(tmp_path, route, with_spec):
    options = _layered(tmp_path, route, with_spec=with_spec)
    labels = Orchestrator(tmp_path, **options).load_site("plant").labels
    assert labels == ({"tier": "gold"} if with_spec else {})


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("with_spec", [False, True], ids=["bare", "with-spec"])
def test_cleared_labels_decide_selection_conditions_and_optional_labels_as_released(tmp_path, with_spec):
    _layered(tmp_path, "local overlay", with_spec=with_spec)
    by_label = _workspace(tmp_path, (tmp_path / "sites/plant.yaml").read_text(encoding="utf-8"), sites=None)
    selected = _plan(tmp_path, by_label, selector="tier=gold")
    assert selected == ({"tierName": "gold"} if with_spec else ["plan.targeting.empty"])
    named = _workspace(tmp_path, (tmp_path / "sites/plant.yaml").read_text(encoding="utf-8"))
    assert _plan(tmp_path, named) == ({"tierName": "gold"} if with_spec else {})
    gated = _workspace(
        tmp_path, (tmp_path / "sites/plant.yaml").read_text(encoding="utf-8"),
        when="{{ site.labels.tier == 'gold' }}",
    )
    result = _engine(tmp_path).build_plan(gated, intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED and result.plan is not None
    (operation,) = result.plan.targets[0].operations
    assert (operation.skip_reason is None) is with_spec


@pytest.mark.parametrize("with_spec", [False, True], ids=["bare", "with-spec"])
def test_show_sources_reports_the_released_labels(tmp_path, monkeypatch, capsys, with_spec):
    _layered(tmp_path, "local overlay", with_spec=with_spec)
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "sites", "plant", "--show-sources")
    assert code == 0, err
    assert ("tier" in out) is with_spec


CLEARED = "warning.site-labels-cleared"


def _cleared(file: str, earlier: str) -> str:
    return (f"{file} writes `labels:` with no value under `metadata` and has no `spec` mapping, so it clears the "
            f"labels that {earlier} set. Add `spec: {{}}` to keep them, or remove `labels:`.")


def _label_warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if warning_code(record) == CLEARED]


@pytest.mark.parametrize("route,file,earlier", [
    ("local overlay", "sites.local/plant.yaml", "sites/plant.yaml"),
    ("extra directory", "extra/plant.yaml", "sites/plant.yaml"),
    ("template chain", "sites/parent.yaml", "sites/grand.yaml"),
])
@pytest.mark.parametrize("with_spec", [False, True], ids=["bare", "with-spec"])
def test_a_file_that_clears_labels_warns_once_for_its_site(tmp_path, caplog, route, file, earlier, with_spec):
    engine = Orchestrator(tmp_path, **_layered(tmp_path, route, with_spec=with_spec))
    engine.load_site("plant")
    engine.load_all_sites()
    engine.load_site_with_provenance("plant")
    assert _label_warnings(caplog) == ([] if with_spec else [_cleared(file, earlier)])


def test_a_template_with_a_bare_spec_key_beside_its_bare_labels_warns_too(tmp_path, caplog):
    _layered(tmp_path, "template chain", with_spec=False)
    _write(tmp_path, "sites/parent.yaml", (tmp_path / "sites/parent.yaml").read_text(encoding="utf-8") + "spec:\n")
    assert Orchestrator(tmp_path).load_site("plant").labels == {}
    assert _label_warnings(caplog) == [_cleared("sites/parent.yaml", "sites/grand.yaml")]


@pytest.mark.parametrize("content", [
    "apiVersion: siteops/v1\nkind: Site\nlabels:\n", "apiVersion: siteops/v1\nkind: Site\nmetadata:\n  labels: {}\n",
], ids=["flat", "an empty mapping"])
def test_a_labels_key_that_clears_nothing_does_not_warn(tmp_path, caplog, content):
    """The flat shape reads a bare key as an empty mapping, and an empty mapping merges."""
    _workspace(tmp_path, HEAD + "labels:\n  tier: gold\n" if "metadata" not in content else (
        f"apiVersion: siteops/v1\nkind: Site\nmetadata:\n  name: plant\n  labels:\n    tier: gold\nspec:\n"
        f"  subscription: '{SUB}'\n  resourceGroup: rg-plant\n  location: eastus\n"))
    _write(tmp_path, "sites.local/plant.yaml", content)
    assert Orchestrator(tmp_path).load_site("plant").labels == {"tier": "gold"}
    assert _label_warnings(caplog) == []


def test_a_bare_labels_key_with_no_labels_before_it_does_not_warn(tmp_path, caplog):
    _workspace(tmp_path, HEAD.replace("name: plant\n", "metadata:\n  name: plant\n").replace(
        "subscription:", "spec:\n  subscription:").replace("resourceGroup", "  resourceGroup").replace(
        "location", "  location"))
    _write(tmp_path, "sites.local/plant.yaml", "apiVersion: siteops/v1\nkind: Site\nmetadata:\n  labels:\n")
    assert Orchestrator(tmp_path).load_site("plant").labels == {}
    assert _label_warnings(caplog) == []


@pytest.mark.parametrize("command", [["validate"], ["plan", "--describe"]])
def test_a_selector_that_the_cleared_labels_no_longer_match_still_gives_the_warning(
    tmp_path, monkeypatch, capsys, command,
):
    """The Site leaves the target set because of the labels it lost, so the warning is what explains the refusal."""
    _layered(tmp_path, "local overlay", with_spec=False)
    manifest = _workspace(tmp_path, (tmp_path / "sites/plant.yaml").read_text(encoding="utf-8"), sites=None)
    arguments = ["-w", str(tmp_path), command[0], str(manifest), *command[1:], "-l", "tier=gold"]
    # Without pytest's own handler, the CLI installs the one that writes warnings to stderr.
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    code, out, err = _cli(monkeypatch, capsys, *arguments)
    assert code == 1
    # `plan` shows warnings in the plan, and `validate` on stderr.
    shown = out if command[0] == "plan" else err
    assert " ".join(shown.split()).count(_cleared("sites.local/plant.yaml", "sites/plant.yaml")) == 1
    code, out, err = _cli(monkeypatch, capsys, *arguments, "--output", "json")
    diagnostics = json.loads(out)["diagnostics"]
    assert code == 1 and any(item["code"].startswith("plan.targeting") for item in diagnostics)
    (warned,) = [item for item in diagnostics if item["code"] == CLEARED]
    entry = public_entry(REGISTRY[CLEARED].member, "site")
    assert (warned["severity"], warned["guidance"]) == ("warning", entry.guidance)
    assert "Add `spec: {}`" in entry.guidance


def test_a_shared_template_that_clears_labels_warns_once_for_each_site(tmp_path, monkeypatch, capsys):
    options = _layered(tmp_path, "template chain", with_spec=False)
    assert options == {}
    second = (tmp_path / "sites/plant.yaml").read_text(encoding="utf-8").replace("name: plant", "name: other")
    _write(tmp_path, "sites/other.yaml", second)
    _write(tmp_path, "sites/apart.yaml", HEAD.replace("name: plant", "name: apart") + "labels:\n  tier: gold\n")
    manifest = _workspace(tmp_path, (tmp_path / "sites/plant.yaml").read_text(encoding="utf-8"), sites=None)
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "validate", str(manifest), "-l", "tier=gold",
                          "--output", "json")
    (warned,) = json.loads(out)["diagnostics"]
    assert (code, warned["code"], warned["occurrences"]) == (0, CLEARED, 2)


def test_a_redacted_labels_warning_names_no_file(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    _layered(tmp_path, "local overlay", with_spec=False)
    Orchestrator(tmp_path).load_site("plant")
    (message,) = _label_warnings(caplog)
    assert "plant" not in message and "Add `spec: {}`" in message


# Limits that the Site, parameter and inspection readers keep.

def test_sites_reports_a_file_it_cannot_load_on_stderr_beside_a_readable_site(tmp_path, monkeypatch, capsys):
    _workspace(tmp_path)
    _write(tmp_path, "sites/other.yaml", HEAD.replace("name: plant", "name: other") + _alias_chain(26))
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "sites", "--output", "json")
    assert (code, out) == (1, "")
    assert "other: sites/other.yaml holds a value that nests more than 100 levels deep" in err
    assert "listing is incomplete" in err


def test_a_site_nested_past_the_decoded_limit_through_aliases_keeps_its_text(tmp_path):
    _workspace(tmp_path, HEAD + _alias_chain(26))
    with pytest.raises(ContentError) as error:
        Orchestrator(tmp_path).load_site("plant")
    assert error.value.diagnostic.code == "content.site-too-large"
    assert str(error.value) == (
        "sites/plant.yaml holds a value that nests more than 100 levels deep. Write it with fewer levels."
    )


@pytest.mark.parametrize("levels,refused", [(24, False), (25, True)])
def test_a_parameter_file_keeps_its_decoded_depth_limit_through_aliases(tmp_path, levels, refused):
    """The root mapping and four lists per alias level: 24 levels nest 97 containers, 25 levels 101."""
    path = _write(tmp_path, "parameters/deep.yaml", _alias_chain(levels).replace("properties:", "values:"))
    engine = Orchestrator(tmp_path)
    if not refused:
        assert engine.load_parameters(path)["values"]
        return
    with pytest.raises(ContentError, match=r"cannot be read: it nests deeper than 100 levels\.$"):
        engine.load_parameters(path)


@pytest.mark.parametrize("depth,refused", [(40, False), (41, True)])
def test_the_inspection_reader_keeps_its_depth(depth, refused):
    if not refused:
        assert yamlio.load_bounded(_nested(depth)) is not None
        return
    with pytest.raises(yamlio.YamlStructureLimitError, match="inspection limit"):
        yamlio.load_bounded(_nested(depth))


@pytest.mark.parametrize("count,refused", [(4999, False), (5000, True)])
def test_the_inspection_reader_keeps_its_node_count(count, refused):
    """A mapping of `count` pairs holds the mapping, each key and each value: 1 + 2 * count nodes."""
    document = "{" + ", ".join(f"k{i}: {i}" for i in range(count)) + "}"
    if not refused:
        assert len(yamlio.load_bounded(document)) == count
        return
    with pytest.raises(yamlio.YamlStructureLimitError):
        yamlio.load_bounded(document)


@pytest.mark.parametrize("depth,refused", [(4, False), (5, True)])
def test_the_content_interface_keeps_its_depth(tmp_path, depth, refused):
    """The interface document nests three levels before a neutral value, so a value of `depth` lists adds that many."""
    path = _write(tmp_path, "contracts/content-interface.yaml", (
        "apiVersion: siteops/v1\nkind: ContentInterface\nfeatures:\n  - name: example.widget/v1\n"
        f"    sitePaths:\n      parameters.widget: {_nested(depth)}\n"
    ))
    with pytest.raises(ContentError) as error:
        read_content_interface(path)
    expected = "within the size limits" if refused else "neutral value"
    assert expected in str(error.value)

# The parser limits that every Site reader applies, as each route reports them.

SYNTAX = "nests more than 100 levels deep as written. Write it with fewer levels."


def _deep_site(root: Path, position: str, depth: int = 1000, body: str | None = None) -> dict:
    """Write a Site file nested `depth` lists deep as written in `position`, or with `body`, returning the CLI options
    it needs."""
    body = body or f"properties:\n  deep: {_nested(depth)}\n"
    _workspace(root)
    if position == "base":
        _write(root, "sites/plant.yaml", HEAD + body)
    elif position == "template":
        _write(root, "sites/fleet.yaml", "apiVersion: siteops/v1\nkind: SiteTemplate\n" + body)
        _write(root, "sites/plant.yaml", HEAD + "inherits: fleet.yaml\n")
    elif position == "overlay":
        _write(root, "sites.local/plant.yaml", "apiVersion: siteops/v1\nkind: Site\n" + body)
    elif position == "extra directory":
        _write(root, "extra/plant.yaml", "apiVersion: siteops/v1\nkind: Site\n" + body)
        return {"options": ["--extra-sites-dir", str(root / "extra")]}
    else:
        _write(root, "sites/other.yaml", HEAD.replace("name: plant", "name: other") + body)
        _workspace(root, sites=None)
        return {"selector": ["-l", "location=eastus"]}
    return {}


COMMANDS = {
    "validate": ["validate"], "plan": ["plan"], "deploy": ["deploy", "--yes"],
}


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("position", ["base", "template", "overlay", "extra directory", "unselected"])
def test_a_site_file_nested_past_the_limit_as_written_is_refused_on_every_route(
    tmp_path, monkeypatch, capsys, command, position,
):
    """Composing 490 or more levels raised `RecursionError` through each route, with no JSON."""
    setup = _deep_site(tmp_path, position)
    code, out, err = _cli(
        monkeypatch, capsys, "-w", str(tmp_path), *setup.get("options", ()), *COMMANDS[command],
        str(tmp_path / "manifests/widget.yaml"), *setup.get("selector", ()), "--output", "json",
    )
    document = json.loads(out)
    assert code == 1, err
    # JSON keeps local text out of its documents. The parser's line marks a refusal made as the file was read.
    expected = {"base": "sites/plant.yaml", "template": "sites/fleet.yaml", "overlay": "sites.local/plant.yaml",
                "extra directory": "extra/plant.yaml", "unselected": "sites/other.yaml"}[position]
    found = [
        (item["code"], Path(item["context"]["sourcePath"]).relative_to(tmp_path).as_posix())
        for item in document["diagnostics"] if "line" in item.get("context", {})
    ]
    assert found == [("content.yaml-too-deep", expected)], document["diagnostics"]


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("position", ["base", "template", "template kind", "overlay", "extra directory", "unselected"])
def test_aliases_that_nest_past_the_decoded_limit_are_refused_by_every_site_reader(
    tmp_path, monkeypatch, capsys, position,
):
    """Filling a bare mapping copied the file first, so 1,200 levels through aliases raised `RecursionError`. The key
    that overrides the merge drops the shallower levels, so the copy met the deepest one first."""
    chain = [f"a0: &a0 {_nested(40)}"] + [f"a{i}: &a{i} " + "[" * 40 + f"*a{i - 1}" + "]" * 40 for i in range(1, 30)]
    body = "properties:\n  <<: {deep: {" + ", ".join(chain) + "}}\n  deep: *a29\n"
    if position == "template kind":
        body += "kind: *a29\n"
    setup = _deep_site(tmp_path, position.removesuffix(" kind"), body=body)
    if position == "template kind":
        _write(tmp_path, "sites/fleet.yaml", "apiVersion: siteops/v1\n" + body)
    for command in ("validate", "plan"):
        code, out, err = _cli(
            monkeypatch, capsys, "-w", str(tmp_path), *setup.get("options", ()), command,
            str(tmp_path / "manifests/widget.yaml"), *setup.get("selector", ()), "--output", "json",
        )
        assert code == 1, err
        assert "content.site-too-large" in [item["code"] for item in json.loads(out)["diagnostics"]]


@pytest.mark.parametrize("position", ["base", "unselected"])
def test_sites_reports_a_site_file_nested_past_the_limit_on_stderr(tmp_path, monkeypatch, capsys, position):
    _deep_site(tmp_path, position, depth=490)
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "sites", "--output", "json")
    assert (code, out) == (1, "")
    assert SYNTAX in " ".join(err.split()), err


def test_the_syntax_and_decoded_depth_limits_are_separate(tmp_path):
    """A mapping under an inline `<<` adds a level as written that the merge removes once decoded."""
    inline = "properties:\n  box: " + "[" * 97 + "{<<: {leaf: 1}}" + "]" * 97 + "\n"
    _workspace(tmp_path, HEAD + inline)
    decoded = yaml.load(HEAD + inline, Loader=yaml.SafeLoader)
    assert bounded_site_value(decoded, "the decoded file") == decoded
    with pytest.raises(ContentError) as refused:
        Orchestrator(tmp_path).load_site("plant")
    assert (refused.value.diagnostic.code, str(refused.value)) == (
        "content.yaml-too-deep", f"sites/plant.yaml {SYNTAX} Reading stopped at line 8.",
    )
    assert refused.value.diagnostic.line == 8


def test_a_parameter_file_nested_past_the_limit_as_written_is_refused(tmp_path):
    path = _write(tmp_path, "parameters/deep.yaml", f"values: {_nested(100)}\n")
    with pytest.raises(ContentError, match=r"cannot be read: it nests deeper than 100 levels as written\. Write it with fewer levels\. Reading stopped at line 1\.$"):
        Orchestrator(tmp_path).load_parameters(path)


@pytest.mark.parametrize("depth", [101, 1000])
def test_a_manifest_nested_past_the_limit_as_written_is_refused(tmp_path, depth):
    manifest = _workspace(tmp_path)
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + f"description: {_nested(depth)}\n", encoding="utf-8",
    )
    result = Orchestrator(tmp_path).validate(manifest)
    assert [(item.code, f"{manifest} {SYNTAX}" in item.private_detail) for item in result.diagnostics] == [
        ("content.yaml-too-deep", True)]


def test_a_composition_contract_nested_past_the_limit_as_written_is_refused(tmp_path):
    manifest = _workspace(tmp_path)
    _write(tmp_path, "contracts/things.yaml", f"apiVersion: siteops/v1\nkind: ParameterComposition\n"
                                             f"name: things\ncollections: {_nested(1000)}\n")
    data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    data["parameterCompositions"] = ["contracts/things.yaml"]
    _write(tmp_path, "manifests/widget.yaml", data)
    details = [item.private_detail for item in Orchestrator(tmp_path).validate(manifest).diagnostics]
    assert any(SYNTAX in detail and "things.yaml" in detail for detail in details), details


@pytest.mark.parametrize("reader", ["site", "parameter", "manifest"])
def test_a_yaml_file_past_the_size_limit_is_refused_before_it_is_parsed(tmp_path, monkeypatch, reader):
    monkeypatch.setattr(yamlio, "MAX_BYTES", 2048)
    padding = "# " + "x" * 2100 + "\n"
    manifest = _workspace(tmp_path)
    if reader == "site":
        _write(tmp_path, "sites/plant.yaml", HEAD + padding)
        with pytest.raises(ContentError) as refused:
            Orchestrator(tmp_path).load_site("plant")
        assert (refused.value.diagnostic.code, str(refused.value)) == (
            "content.yaml-too-large",
            "sites/plant.yaml is larger than 2,048 bytes. Split its values into a SiteTemplate and overlays.",
        )
    elif reader == "parameter":
        path = _write(tmp_path, "parameters/shared.yaml", "tierName: gold\n" + padding)
        with pytest.raises(ContentError, match=r"cannot be read: it is larger than 2,048 bytes\. Split its values"):
            Orchestrator(tmp_path).load_parameters(path)
    else:
        manifest.write_text(manifest.read_text(encoding="utf-8") + padding, encoding="utf-8")
        (item,) = Orchestrator(tmp_path).validate(manifest).diagnostics
        assert item.code == "content.yaml-too-large"
        assert item.private_detail.endswith("is larger than 2,048 bytes. Split its steps into included files.")


def test_a_site_file_that_repeats_aliases_past_the_rule_is_refused(tmp_path):
    levels = "".join(f"  v{n}: &v{n} {{left: *v{n - 1}, right: *v{n - 1}}}\n" for n in range(1, 18))
    _workspace(tmp_path, HEAD + "properties:\n  v0: &v0 {k: v}\n" + levels)
    with pytest.raises(ContentError) as refused:
        Orchestrator(tmp_path).load_site("plant")
    assert (refused.value.diagnostic.code, str(refused.value)) == (
        "content.yaml-too-many-aliases",
        "sites/plant.yaml repeats YAML aliases more than Site Ops reads. Write repeated values with fewer aliases. "
        "Reading stopped at line 17.",
    )


# A Site file that holds a list or a value, or that a parser limit stops, is reported on every route that
# reads it, and a readable Site beside it still resolves.

@pytest.mark.parametrize("content", ["- a\n- b\n", "just text\n"], ids=["list", "scalar"])
def test_a_site_file_that_is_not_a_mapping_is_refused_beside_a_readable_site(tmp_path, monkeypatch, capsys, content):
    """Classification read the file's `kind` with `.get`, so a list or a value raised `AttributeError`."""
    manifest = _workspace(tmp_path)
    _write(tmp_path, "sites/other.yaml", content)
    expected = "Site file sites/other.yaml must contain a mapping. Write its settings, or leave an overlay empty."
    assert Orchestrator(tmp_path).validate(manifest).diagnostics == ()
    by_label = _workspace(tmp_path, sites=None)
    result = Orchestrator(tmp_path).validate(by_label, "location=eastus")
    assert [(item.code, item.private_detail) for item in result.diagnostics][:1] == [("content.invalid-type", expected)]
    assert "plan.target-set-incomplete" in [item.code for item in result.diagnostics]
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "sites", "--output", "json")
    assert (code, out) == (1, "")
    assert expected in err


def test_a_lookup_by_a_name_an_unreadable_file_may_declare_names_that_file(tmp_path):
    _workspace(tmp_path)
    _write(tmp_path, "sites/west.yaml", HEAD.replace("name: plant", "name: western") + f"properties: {_nested(200)}\n")
    engine = Orchestrator(tmp_path)
    assert engine.load_site("plant").name == "plant"
    with pytest.raises(FileNotFoundError) as missing:
        engine.load_site("western")
    assert str(missing.value).startswith("Site file not found: western (searched sites/).")
    assert (
        "Site Ops could not read 1 trusted Site file, and the name may be declared there. "
        f"sites/west.yaml {SYNTAX}"
    ) in str(missing.value)

@pytest.mark.usefixtures("deterministic_local_tools")
def test_a_manifest_that_names_a_site_an_unreadable_file_may_declare_keeps_that_file_refusal(
    tmp_path, monkeypatch, capsys,
):
    """Targeting by `sites:` gathered the names it could not find and dropped why a file could not be read."""
    manifest = _workspace(tmp_path, sites=("western",))
    _write(tmp_path, "sites/west.yaml", HEAD.replace("name: plant", "name: western") + f"properties: {_nested(200)}\n")

    def located(diagnostics):
        return [
            (item.source_path.relative_to(tmp_path).as_posix(), item.line is not None)
            for item in diagnostics if item.source_path is not None and item.source_path.is_relative_to(tmp_path)
        ]

    validated = Orchestrator(tmp_path).validate(manifest).diagnostics
    assert ("sites/west.yaml", True) in located(validated)
    assert any("western" in item.private_detail for item in validated)
    planned = _engine(tmp_path).build_plan(manifest, intent=PlanIntent.EXECUTABLE)
    assert ("sites/west.yaml", True) in located(item.content_diagnostic for item in planned.diagnostics if item.content_diagnostic)
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "validate", str(manifest), "--output", "json")
    assert code == 1
    assert "west.yaml" in [
        Path(item["context"]["sourcePath"]).name for item in json.loads(out)["diagnostics"] if "context" in item
    ]
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "validate", str(manifest))
    assert code == 1
    assert f"sites/west.yaml {SYNTAX}" in " ".join((out + err).split())


@pytest.mark.usefixtures("deterministic_local_tools")
def test_a_manifest_that_names_a_site_whose_parent_file_is_missing_keeps_that_cause(tmp_path, monkeypatch, capsys):
    """Targeting by `sites:` took a missing parent for a missing Site, and said to create the Site that exists."""
    manifest = _workspace(tmp_path, HEAD + "inherits: fleet.yaml\n", sites=("plant",))
    child = tmp_path / "sites/plant.yaml"
    validated, empty = Orchestrator(tmp_path).validate(manifest).diagnostics
    assert empty.code == "plan.targeting.empty"
    assert (validated.code, validated.subject, validated.source_path) == ("content.file-missing", "site", child)
    assert validated.private_detail.startswith(
        f"Inherited file not found for `inherits: fleet.yaml` declared in {child}. Searched:")
    assert str(child.with_name("fleet.yaml")) in validated.private_detail
    planned = _engine(tmp_path).build_plan(manifest, intent=PlanIntent.EXECUTABLE)
    assert [item.content_diagnostic for item in planned.diagnostics if item.content_diagnostic] == [validated]
    code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "validate", str(manifest), "--output", "json")
    item = json.loads(out)["diagnostics"][0]
    assert (code, item["code"], item["context"]) == (1, "content.file-missing", {"sourcePath": str(child)})


def test_only_the_names_that_match_no_site_file_join_the_not_found_list(tmp_path):
    manifest = _workspace(tmp_path, sites=("plant", "east", "west"))
    missing = Orchestrator(tmp_path).validate(manifest).diagnostics[0]
    assert missing.private_detail.startswith("Site files not found for manifest 'widget': east, west. Create those")


_FAULTS = {
    "syntax": ("content.syntax-invalid", "properties:\n  box: [1\n"),
    "a repeated key": ("content.duplicate-key", "properties: {}\nproperties: {}\n"),
    "an impossible date": ("content.syntax-invalid", "properties:\n  day: 2026-02-30\n"),
}
_NAMED = ["Manifest sites", "Manifest selector", "-l name", "-l label", "--site-file", "template", "overlay"]


def _faulty_site(root: Path, route: str, fault: str) -> tuple[Path, list[str], Path]:
    """Write a Site file with `fault` that `route` reads, and return the Manifest, the options and the file."""
    listed = route in ("Manifest sites", "template", "overlay")
    manifest = _workspace(root, HEAD + "labels: {tier: gold}\n", sites=("plant",) if listed else None)
    if route == "Manifest selector":
        document = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        _write(root, "manifests/widget.yaml", {**document, "selector": "tier=gold"})
    if route == "template":
        _write(root, "sites/plant.yaml", HEAD + "inherits: fleet.yaml\n")
        return manifest, [], _write(root, "sites/fleet.yaml", "apiVersion: siteops/v1\nkind: SiteTemplate\n" + fault)
    if route == "overlay":
        return manifest, [], _write(root, "sites.local/plant.yaml", "apiVersion: siteops/v1\nkind: Site\n" + fault)
    if route == "--site-file":
        path = _write(root, "saved.yaml", HEAD + fault)
        return manifest, ["--site-file", str(path)], path
    options = {"-l name": ["-l", "name=plant"], "-l label": ["-l", "tier=gold"]}.get(route, [])
    return manifest, options, _write(root, "sites/plant.yaml", HEAD + fault)


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("fault", _FAULTS)
@pytest.mark.parametrize("route", _NAMED)
@pytest.mark.parametrize("command", COMMANDS)
def test_a_site_file_that_is_not_well_formed_is_reported_with_its_line_on_every_route(
    tmp_path, monkeypatch, capsys, command, route, fault,
):
    """`validate` let the parser's error through on each route that names the Site, and ended in a traceback."""
    code, text = _FAULTS[fault]
    manifest, options, path = _faulty_site(tmp_path, route, text)
    line = 1 + len(path.read_text(encoding="utf-8").splitlines()) - (fault != "syntax")
    arguments = ["-w", str(tmp_path), *COMMANDS[command], str(manifest), *options]
    status, out, err = _cli(monkeypatch, capsys, *arguments, "--output", "json")
    assert status == 1, err
    placed = {(item["code"], item["context"].get("sourcePath"), item["context"].get("line"))
              for item in json.loads(out)["diagnostics"] if "context" in item}
    assert (code, str(path), line) in placed
    status, out, err = _cli(monkeypatch, capsys, *arguments)
    assert status == 1 and re.search(rf'{path.name}"?, line {line}\b', " ".join((out + err).split()))


@pytest.mark.parametrize("fault", _FAULTS)
@pytest.mark.parametrize("arguments", [["plant"], ["-l", "name=plant"], ["-l", "tier=gold"], []])
@pytest.mark.parametrize("output", ["plain", "json"])
def test_sites_names_the_line_of_a_site_file_that_is_not_well_formed(
    tmp_path, monkeypatch, capsys, arguments, output, fault,
):
    _, _, path = _faulty_site(tmp_path, "Manifest sites", _FAULTS[fault][1])
    line = 1 + len(path.read_text(encoding="utf-8").splitlines()) - (fault != "syntax")
    status, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "sites", *arguments, "--output", output)
    assert (status, out) == (1, "") and f'plant.yaml", line {line}' in err


@pytest.mark.parametrize("fault", [b"properties: {box: \x01}\n", b"properties: {box: \xff}\n"], ids=["control", "encoding"])
def test_a_site_file_with_a_byte_that_yaml_does_not_read_is_reported_with_the_file(tmp_path, fault):
    """The parser gives a position rather than a line for these."""
    manifest = _workspace(tmp_path)
    path = tmp_path / "sites/plant.yaml"
    path.write_bytes(HEAD.encode("utf-8") + fault)
    found = Orchestrator(tmp_path).validate(manifest).diagnostics[0]
    assert (found.code, found.subject, found.source_path) == ("content.syntax-invalid", "site", path)
    assert found.private_detail.startswith("sites/plant.yaml cannot be read: ") and "position" in found.private_detail


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("reader", ["parameter", "manifest"])
@pytest.mark.parametrize("command", COMMANDS)
def test_a_value_its_type_cannot_hold_is_reported_with_its_line(tmp_path, monkeypatch, capsys, reader, command):
    manifest = _workspace(tmp_path)
    path = manifest if reader == "manifest" else tmp_path / "parameters/shared.yaml"
    text = path.read_text(encoding="utf-8") + "description: !!int s3cret\n"
    path.write_text(text, encoding="utf-8")
    arguments = ["-w", str(tmp_path), *COMMANDS[command], str(manifest)]
    status, out, err = _cli(monkeypatch, capsys, *arguments, "--output", "json")
    placed = {(item["code"], item["context"].get("sourcePath"), item["context"].get("line"))
              for item in json.loads(out)["diagnostics"] if "context" in item}
    assert status == 1 and ("content.syntax-invalid", str(path), len(text.splitlines())) in placed
    status, plain, err = _cli(monkeypatch, capsys, *arguments)
    assert status == 1 and f'{path.name}", line {len(text.splitlines())}' in " ".join((plain + err).split())
    assert "s3cret" not in out + plain + err


@pytest.mark.usefixtures("deterministic_local_tools")
@pytest.mark.parametrize("command", ["validate", "plan"])
@pytest.mark.parametrize("fault", ["missing", "size"])
def test_a_site_file_that_cannot_be_opened_or_is_too_large_names_its_path_only_in_local_output(
    tmp_path, monkeypatch, capsys, fault, command,
):
    manifest, path = _workspace(tmp_path, sites=None), tmp_path / "saved.yaml"
    if fault == "size":
        path.write_text(HEAD + "# " + "x" * 131_072 + "\n", encoding="utf-8")
    message = "Site file was not found." if fault == "missing" else "Site file exceeds the 128 KiB YAML limit."
    for redacted in (False, True):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
        for output in ("plain", "json"):
            code, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), command, str(manifest),
                                  "--site-file", str(path), "--output", output)
            text = "".join((out + err).split())
            named = path.name in text
            assert (code, named) == (1, not redacted), text
            if output == "plain" and not redacted:
                assert "".join(f"{message} See {path}.".split()) in text


_LIMITS = {
    "depth": (f"deep: {_nested(150)}\n", "content.yaml-too-deep", "100 levels"),
    "bytes": ("# " + "x" * 3000 + "\n", "content.yaml-too-large", "4 MiB"),
    "aliases": ("l0: &l0 [" + ", ".join(["x"] * 10) + "]\n" + "".join(
        f"l{n}: &l{n} [" + ", ".join([f"*l{n - 1}"] * 10) + "]\n" for n in range(1, 6)),
        "content.yaml-too-many-aliases", "aliases"),
}


# What an operator can do about a file past the size limit, by what the file holds.
_SPLITS = {
    "site": "Split its values into a SiteTemplate and overlays.",
    "parameter": "Split its values into several files.",
    "manifest": "Split its steps into included files.",
    "composition": "Shorten the contract, or split it into several that the Manifest lists in `parameterCompositions`, "
                   "keeping each reference rule with the collections it names.",
}


@pytest.mark.parametrize("limit", _LIMITS)
@pytest.mark.parametrize("reader", _SPLITS)
def test_json_names_the_limit_its_remedy_and_the_file(tmp_path, monkeypatch, capsys, reader, limit):
    """JSON gave the generic guidance of its code, which for a Manifest or parameter file said to rerun locally,
    and a composition contract's path was only in local text."""
    payload, code, named = _LIMITS[limit]
    if limit == "bytes":
        monkeypatch.setattr(yamlio, "MAX_BYTES", 2048)
    manifest = _workspace(tmp_path)
    if reader == "site":
        path = _write(tmp_path, "sites/plant.yaml", HEAD + payload)
    elif reader == "parameter":
        path = _write(tmp_path, "parameters/shared.yaml", "tierName: gold\n" + payload)
    elif reader == "manifest":
        path = _write(tmp_path, "manifests/widget.yaml", manifest.read_text(encoding="utf-8") + payload)
    else:
        path = _write(tmp_path, "contracts/things.yaml", "apiVersion: siteops/v1\nkind: ParameterComposition\n"
                                                         "name: things\n" + payload)
        data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        data["parameterCompositions"] = ["contracts/things.yaml"]
        _write(tmp_path, "manifests/widget.yaml", data)
    for redacted in (False, True):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
        code_, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "validate", str(manifest), "--output", "json")
        assert code_ == 1, err
        found = [item for item in json.loads(out)["diagnostics"] if item["code"] == code]
        assert len(found) == 1, json.loads(out)["diagnostics"]
        if redacted:
            assert "context" not in found[0]
        else:
            assert Path(found[0]["context"]["sourcePath"]) == path
        assert named in found[0]["summary"]
        assert "Inspect the detailed error locally" not in found[0]["guidance"]
        _, out, err = _cli(monkeypatch, capsys, "-w", str(tmp_path), "validate", str(manifest))
        stopped = re.search(r"Reading stopped at line (\d+)\.", " ".join((out + err).split()))
        assert (stopped is not None) == (limit != "bytes" and not redacted), out + err
        if stopped:
            assert int(stopped[1]) == found[0]["context"]["line"]
        if limit == "bytes":
            assert [reader_ for reader_, split in _SPLITS.items() if split in found[0]["guidance"]] == [reader]
