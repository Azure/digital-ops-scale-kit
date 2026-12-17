"""Typed answers for the role assignment skips: optional, without defaults, and adding the feature they need."""

import shutil

import pytest
import yaml

from siteops import cli
from siteops.guided_inputs import GuidedInputError, load_contract
from siteops.orchestrator import Orchestrator
from siteops.planning import resolve_plan_value
from tests.workspace.plan_helpers import MANUAL, _parameters, _plan
from tests.workspace.role_assignment_helpers import FEATURE, SKIPS, _project


def test_an_omitted_guided_skip_keeps_a_fleet_template_skip(workspace, tmp_path, monkeypatch):
    """Guided answers write no skip they leave out, so a saved Site that later inherits a fleet template
    keeps the fleet's skip rather than overriding it with false."""
    site = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml").resolve(inline=MANUAL)
    assert not set(SKIPS) & set(site.parameters)
    saved = {**cli._site_for_file(site), "inherits": "fleet.yaml"}
    project = _project(tmp_path, saved, {"requiredFeatures": [FEATURE], "parameters": {"skipAllRoleAssignments": True}})
    plan = _plan(workspace, tmp_path, "aio-install", monkeypatch, selector=f"name={site.name}",
                 site_config_root=project)
    for step in ("schema-registry", "schema-registry-role"):
        assert resolve_plan_value(_parameters(plan, step)["skipAllRoleAssignments"], {}) is True, step


def test_typed_skips_reach_the_site_and_need_the_feature(workspace):
    answers = ["skipAllRoleAssignments=true", "skipSchemaRegistryStorageRoleAssignments=true", "skipAioSchemaRegistryRoleAssignments=false"]
    site = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml").resolve(inline=[*MANUAL, *answers])
    assert {name: site.parameters[name] for name in SKIPS if name in site.parameters} == {
        "skipAllRoleAssignments": True, "skipSchemaRegistryStorageRoleAssignments": True, "skipAioSchemaRegistryRoleAssignments": False,
    }
    assert Orchestrator(workspace).declare_needed_features(site).required_features == (FEATURE,)


def test_the_vault_skip_is_asked_only_with_secret_sync(workspace):
    document = yaml.safe_load((workspace / "manifests" / "aio-install" / "inputs.yaml").read_text(encoding="utf-8"))
    field = next(field for field in document["inputs"] if field["name"] == "skipSecretSyncKeyVaultRoleAssignments")
    assert (field["sitePath"], field["when"]) == (
        "parameters.skipSecretSyncKeyVaultRoleAssignments", {"input": "enableSecretSync", "equals": True},
    )
    contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
    with pytest.raises(GuidedInputError, match=(
        "Input 'skipSecretSyncKeyVaultRoleAssignments' applies only when 'enableSecretSync' is true. Remove it, or set "
        "'enableSecretSync' to true."
    )):
        contract.resolve(inline=[*MANUAL, "skipSecretSyncKeyVaultRoleAssignments=true"])


LIST = "Run `siteops inputs MANIFEST` with the options that chose the content to list the declared inputs."


def test_the_earlier_vault_skip_name_suggests_only_the_vault_input(workspace):
    contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
    renamed = {item.path: item.replacement for item in Orchestrator(workspace).content_interface().renamed}
    for answer, hint in (
        ("skipRoleAssignments=true", "Did you mean 'skipSecretSyncKeyVaultRoleAssignments'?"),
        ("skipAllRoleAssignment=true", "Did you mean 'skipAllRoleAssignments'?"),
    ):
        with pytest.raises(GuidedInputError) as raised:
            contract.bind(inline=[*MANUAL, answer], renamed=renamed)
        assert raised.value.private_message.endswith(hint)
        # resolve() reads the published renames as bind() does.
        with pytest.raises(GuidedInputError) as raised:
            contract.resolve(inline=[*MANUAL, answer], renamed=renamed)
        assert raised.value.private_message.endswith(hint)
    # Without the rename, the old name leaves out a word of every skip, so it is offered none of them, and
    # never the global skip, which skips every grant, not only the vault's.
    with pytest.raises(GuidedInputError) as raised:
        contract.bind(inline=[*MANUAL, "skipRoleAssignments=true"])
    assert raised.value.private_message.endswith(LIST)
    with pytest.raises(GuidedInputError) as raised:
        contract.bind(inline=["skipRoleAssignments=true"], renamed={"parameters.skipRoleAssignments": "parameters.other"})
    assert raised.value.private_message.endswith(LIST)


@pytest.mark.parametrize("guess,hint", [
    # A misspelled word that tells one grant from another.
    ("skipValutRoleAssignments", LIST),
    ("skipStoragRoleAssignments", LIST),
    ("skipAoiRoleAssignments", LIST),
    # Shortened, reworded or extended guesses, which can mean a broader input.
    ("skipVaultRoleAssignments", LIST),
    ("skipStorageRoleAssignments", LIST),
    ("skipAioRoleAssignments", LIST),
    ("skipRegistryRoleAssignments", LIST),
    ("skipEventHubsRoleAssignments", LIST),
    ("skipAioStorageRoleAssignments", LIST),
    ("skipAioKeyVaultRoleAssignments", LIST),
    ("skipAdrRoleAssignments", LIST),
    ("skipArcRoleAssignments", LIST),
    ("skipaioroleassignments", LIST),
    ("skipAllxxRoleAssignments", LIST),
    ("skipAclRoleAssignments", LIST),
    ("skipAlRoleAssignments", LIST),
    ("extensionSettings", LIST),
    ("fooExtensionSettings", LIST),
    ("fooLocation", LIST),
    ("zzz", LIST),
    ("", LIST),
    ("a" * 300, LIST),
    # Misspellings that keep every word.
    ("skipAllRoleAsignments", "Did you mean 'skipAllRoleAssignments'?"),
    ("skipallroleassignments", "Did you mean 'skipAllRoleAssignments'?"),
    ("skipallroleasignments", "Did you mean 'skipAllRoleAssignments'?"),
    ("skipLalRoleAssignments", "Did you mean 'skipAllRoleAssignments'?"),
    ("skipSecretSyncKeyVaultRoleAsignments", "Did you mean 'skipSecretSyncKeyVaultRoleAssignments'?"),
    ("locaton", "Did you mean 'location'?"),
    ("clster", "Did you mean 'cluster'?"),
    ("enableSecertSync", "Did you mean 'enableSecretSync'?"),
])
def test_a_guess_at_one_grant_never_suggests_a_broader_skip(workspace, guess, hint):
    """A suggestion names only an input that the typed name misspells, keeping every word. A guess that leaves
    out, adds or rewords a word gets the list, since those words can name a broader input, such as
    skipAllRoleAssignments, which skips every grant, and the list shows what each input does."""
    contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
    with pytest.raises(GuidedInputError) as raised:
        contract.bind(inline=[*MANUAL, f"{guess}=true"])
    assert raised.value.private_message == f"Inline inputs contain an unknown input '{guess}'. {hint}"


@pytest.mark.parametrize("guess", ["customLocaton", "clster"])
def test_an_input_that_site_ops_derives_is_never_suggested(workspace, guess):
    """Secret Sync derives customLocation and cluster from the instance, so neither can be supplied."""
    contract = load_contract(workspace / "manifests" / "secretsync" / "manifest.yaml")
    with pytest.raises(GuidedInputError) as raised:
        contract.bind(inline=[f"{guess}=x"])
    assert raised.value.private_message == f"Inline inputs contain an unknown input '{guess}'. {LIST}"
    derived = guess.replace("Locaton", "Location").replace("clster", "cluster")
    with pytest.raises(GuidedInputError, match=f"Input '{derived}' is derived from 'instance' and cannot be supplied."):
        contract.bind(inline=[f"{derived}=x"])


def test_a_renamed_setting_never_suggests_an_input_that_site_ops_derives(workspace, tmp_path):
    """The old name of a renamed setting points to the input that sets its replacement only when an operator can
    supply that input. Secret Sync derives cluster from the instance, so the old name gets the list instead."""
    manifest = tmp_path / "secretsync"
    shutil.copytree(workspace / "manifests" / "secretsync", manifest)
    document = yaml.safe_load((manifest / "inputs.yaml").read_text(encoding="utf-8"))
    next(row for row in document["inputs"] if row["name"] == "cluster")["sitePath"] = "parameters.clusterResourceId"
    (manifest / "inputs.yaml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    contract = load_contract(manifest / "manifest.yaml")
    renamed = {"parameters.previousClusterResourceId": "parameters.clusterResourceId"}
    with pytest.raises(GuidedInputError) as raised:
        contract.bind(inline=["previousClusterResourceId=x"], renamed=renamed)
    assert raised.value.private_message == (
        f"Inline inputs contain an unknown input 'previousClusterResourceId'. {LIST}"
    )


@pytest.mark.parametrize("manifest,shown", [
    ("aio-install", "aio-install"),
    ("manifests/aio-install/manifest.yaml", "manifests/aio-install/manifest.yaml"),
])
def test_the_list_command_names_the_manifest_the_command_received(workspace, monkeypatch, capsys, manifest, shown):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    for name in ("GITHUB_ACTIONS", "TF_BUILD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(workspace)
    arguments = [argument for answer in [*MANUAL, "skipVaultRoleAssignments=true"] for argument in ("--input", answer)]
    monkeypatch.setattr("sys.argv", ["siteops", "-w", str(workspace), "inputs", manifest, *arguments])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code != 0
    assert (f"unknown input 'skipVaultRoleAssignments'. Run `siteops inputs {shown}` with the options that chose "
            "the content to list the declared inputs.") in capsys.readouterr().err


@pytest.mark.parametrize("manifest,shown", [
    ("aio-install", "aio-install"),
    ("C:/content/manifests/aio-install.yaml", "C:/content/manifests/aio-install.yaml"),
    ("manifests\\aio-install\\manifest.yaml", "MANIFEST"),
    ("plant's/aio-install.yaml", "MANIFEST"),
    ("my content/aio-install.yaml", "MANIFEST"),
    ("$(touch x).yaml", "MANIFEST"),
    ("-aio-install", "MANIFEST"),
])
def test_the_list_command_names_the_manifest_only_where_every_shell_reads_it_unquoted(workspace, manifest, shown):
    """Bash, PowerShell and cmd quote differently, so a name that needs quotes, or a backslash that Bash reads as
    an escape, gets the placeholder rather than a command that one of them would split."""
    contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
    with pytest.raises(GuidedInputError) as raised:
        contract.bind(inline=[*MANUAL, "skipVaultRoleAssignments=true"], manifest=manifest)
    assert raised.value.private_message.endswith(
        f"Run `siteops inputs {shown}` with the options that chose the content to list the declared inputs."
    )


def test_typed_answers_with_the_earlier_vault_skip_name_point_to_the_vault_input(workspace, monkeypatch, capsys):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "0")
    for name in ("GITHUB_ACTIONS", "TF_BUILD"):
        monkeypatch.delenv(name, raising=False)
    arguments = [argument for answer in [*MANUAL, "skipRoleAssignments=true"] for argument in ("--input", answer)]
    monkeypatch.setattr("sys.argv", ["siteops", "-w", str(workspace), "inputs", "aio-install", *arguments])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code != 0
    assert "unknown input 'skipRoleAssignments'. Did you mean 'skipSecretSyncKeyVaultRoleAssignments'?" in capsys.readouterr().err


def test_secret_sync_asks_for_the_global_and_vault_skips(workspace):
    inputs = {
        field["name"]: field for field in yaml.safe_load(
            (workspace / "manifests" / "secretsync" / "inputs.yaml").read_text(encoding="utf-8"),
        )["inputs"]
    }
    for name in ("skipAllRoleAssignments", "skipSecretSyncKeyVaultRoleAssignments"):
        assert inputs[name]["sitePath"] == f"parameters.{name}"
        assert inputs[name]["type"] == "boolean" and inputs[name]["required"] is False and "default" not in inputs[name]


def test_no_typed_skip_has_a_default(workspace):
    for manifest in ("aio-install", "secretsync"):
        document = yaml.safe_load((workspace / "manifests" / manifest / "inputs.yaml").read_text(encoding="utf-8"))
        for field in document["inputs"]:
            if field["name"] in SKIPS:
                assert field.get("required") is False and "default" not in field, (manifest, field["name"])
