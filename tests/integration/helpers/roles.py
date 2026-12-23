"""Role assignments that AIO content makes, for the E2E role assignment modes.

The content names each assignment with Azure Resource Manager's `guid()` over its
scope, principal and role, so a redeploy finds the same assignment. A Site
without a role skip gets those names, which the install, Secret Sync and OPC UA
modules check. The `skip-all` and `storage-existing` modes grant roles under
other names, as an administrator would.

Standard output from `run_az` stays private here, as in `azure.py`, and every
resource ID, principal ID and assignment name is redacted from Azure CLI errors.

What the live role checks publish: the job log and the JUnit report of a fork
run are public, so a failed check names only the Site, the role and counts,
and fixed text. It ends through `require` or `published_failure`, without a
traceback, since pytest renders each frame's arguments under `--tb=long`. The
names each `Grant` holds, such as the storage account, also go to the file
that `MASK_VALUES_FILE` names, so the log and report maskers hide them too.
"""

import json
import os
import re
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from siteops.models import DeploymentStep, Manifest
from siteops.orchestrator import Orchestrator
from siteops.results import OperationStatus, RunResult, RunStatus
from siteops.sanitize import site_name_for_output
from tests.integration.helpers.assertions import assert_output_exists, find_step, site_names
from tests.integration.helpers.azure import is_transient_az_failure, poll_az_observation, run_az

MODE_ENV = "E2E_ROLE_ASSIGNMENT_MODE"
MODES = ("managed", "skip-all", "storage-existing")
FEATURE = "aio.role-assignment-control/v1"

STORAGE_BLOB_DATA_CONTRIBUTOR = "ba92f5b4-2d11-453d-a403-e96b0029c9fe"
DEVICE_REGISTRY_ADMINISTRATOR = "12675fd7-7f59-493f-9201-f7944860a2f1"
KEY_VAULT_SECRETS_USER = "4633458b-17de-408a-b874-0445c86b69e6"
KEY_VAULT_READER = "21090545-7ca7-4776-b22c-e363652d74d2"
EVENT_HUBS_DATA_SENDER = "2b629674-e913-4c01-ae53-ef4638d8f975"

# The Site parameter that skips each kind of grant, besides `skipAllRoleAssignments`.
_SKIPS = {
    "storage": "skipSchemaRegistryStorageRoleAssignments",
    "registry": "skipAioSchemaRegistryRoleAssignments",
    "vault": "skipSecretSyncKeyVaultRoleAssignments",
}

# Azure Resource Manager's guid() is a version 5 UUID in this namespace over its
# arguments joined by hyphens.
_ARM_GUID_NAMESPACE = uuid.UUID("11fb06fb-712d-4ddd-98c7-e71bbd588830")


def arm_guid(*parts: str) -> str:
    """The value of `guid(parts...)` in a template."""
    return str(uuid.uuid5(_ARM_GUID_NAMESPACE, "-".join(parts)))


def role_assignment_mode() -> str:
    """The run's mode, `managed` when the variable is unset or empty."""
    mode = os.environ.get(MODE_ENV, "").strip() or "managed"
    if mode not in MODES:
        raise ValueError(f"{MODE_ENV} must be one of: {', '.join(MODES)}.")
    return mode


def require(condition: bool, message: str) -> None:
    """Fail the check with `message` alone when `condition` is false.

    pytest explains a failed `assert` statement with both sides of its
    comparison and the repr of each object the expression reads, which can hold
    role assignment rows, principal IDs, scopes and account names, and test
    output reaches public logs. So each check computes its result first, and
    its message names only the Site, the role and counts.
    """
    if not condition:
        pytest.fail(message, pytrace=False)


@contextmanager
def published_failure(check: str) -> Iterator[None]:
    """End any error inside a live check as a failure that names `check` and the error's type alone.

    An expected failure already ends through `require`. Any other error, such
    as a missing output or a refused Azure CLI call, would render its frames
    and their arguments, so its message and its chain stay private.
    """
    try:
        yield
    except Exception as error:  # pytest.fail and pytest.skip raise BaseException and pass through.
        raise pytest.fail.Exception(
            f"{check} stopped with {type(error).__name__}. Run it locally for the detail.", pytrace=False,
        ) from None


def _resource_names(resource_id: str) -> list[str]:
    """The subscription, group and resource names in an Azure resource ID, without its fixed segments."""
    parts, names, index = resource_id.strip("/").split("/"), [], 0
    while index + 1 < len(parts):
        if parts[index].casefold() == "providers":
            index += 2
            continue
        names.append(parts[index + 1])
        index += 2
    return [name for name in names if name.casefold() != "default"]


def record_private(*values: str) -> None:
    """Add private values to the file that `MASK_VALUES_FILE` names, one a line, for the output maskers."""
    target = os.environ.get("MASK_VALUES_FILE", "")
    lines = "".join(f"{value.strip()}\n" for value in values if value and value.strip())
    if target and lines:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(lines)


@dataclass(frozen=True, repr=False)
class Grant:
    """One role the content assigns, and the name the content gives the assignment.

    Its repr names the kind and the role only, since its scope, principal and
    assignment name are private.
    """

    kind: str
    label: str
    scope: str
    principal_id: str
    role_id: str
    content_name: str

    def __post_init__(self) -> None:
        record_private(*_resource_names(self.scope), self.principal_id, self.content_name)

    def __repr__(self) -> str:
        return f"Grant({self.kind!r}, {self.label!r})"

    @property
    def redact(self) -> tuple[str, ...]:
        return (self.scope, self.principal_id, self.content_name)


def install_grants(schema_registry: dict, storage_account: dict, aio_extension: dict) -> tuple[Grant, Grant]:
    """The storage and schema registry grants, from the `schema-registry` and `aio-instance` outputs."""
    registry_id = schema_registry["id"]
    container = storage_account["containerUrl"].rstrip("/").rsplit("/", 1)[1]
    container_id = f"{storage_account['id']}/blobServices/default/containers/{container}"
    principal = aio_extension["identityPrincipalId"]
    return (
        Grant("storage", "Storage Blob Data Contributor on the schema registry's storage container",
              container_id, schema_registry["principalId"], STORAGE_BLOB_DATA_CONTRIBUTOR,
              arm_guid(container_id, registry_id, STORAGE_BLOB_DATA_CONTRIBUTOR)),
        Grant("registry", "Azure Device Registry Administrator on the schema registry",
              registry_id, principal, DEVICE_REGISTRY_ADMINISTRATOR,
              arm_guid(registry_id, principal, DEVICE_REGISTRY_ADMINISTRATOR)),
    )


def vault_grants(vault_id: str, principal_id: str) -> tuple[Grant, Grant]:
    """The two Key Vault grants, from the `secretsync` outputs."""
    secrets_user, reader = (
        Grant("vault", f"{label} on the Key Vault", vault_id, principal_id, role,
              arm_guid(vault_id, principal_id, role))
        for label, role in (("Key Vault Secrets User", KEY_VAULT_SECRETS_USER), ("Key Vault Reader", KEY_VAULT_READER))
    )
    return secrets_user, reader


def event_hubs_grant(namespace_id: str, extension_id: str, principal_id: str) -> Grant:
    """The OPC UA solution sample's grant, named for the AIO extension rather than its principal."""
    return Grant("event-hubs", "Azure Event Hubs Data Sender on the sample's Event Hubs namespace",
                 namespace_id, principal_id, EVENT_HUBS_DATA_SENDER,
                 arm_guid(namespace_id, extension_id, EVENT_HUBS_DATA_SENDER))


def content_grants(grants, parameters: dict) -> list[Grant]:
    """The grants the content makes for a Site with these admitted parameters.

    A Site in any role assignment mode can set a skip, so the Site decides, not
    the mode. The OPC UA sample also skips its grant with `createRoleAssignment: false`.
    """
    if parameters.get("skipAllRoleAssignments") is True:
        return []
    return [
        grant for grant in grants
        if parameters.get(_SKIPS.get(grant.kind, "")) is not True
        and not (grant.kind == "event-hubs" and parameters.get("createRoleAssignment") is False)
    ]


def admitted_parameters(orchestrator: Orchestrator, site_name: str) -> dict:
    """The Site's parameters as the content receives them, each renamed setting under its new name."""
    return dict(orchestrator.carried_site(orchestrator.load_site(site_name)).parameters)


def deployed_install_grants(result: RunResult, site_name: str) -> tuple[Grant, Grant]:
    registry = find_step(result, site_name, "schema-registry")
    return install_grants(
        assert_output_exists(registry, "schemaRegistry"),
        assert_output_exists(registry, "storageAccount"),
        assert_output_exists(find_step(result, site_name, "aio-instance"), "aioExtension"),
    )


def deployed_vault_grants(result: RunResult, site_name: str) -> tuple[Grant, Grant]:
    step = find_step(result, site_name, "secretsync")
    return vault_grants(
        assert_output_exists(step, "keyVaultResourceId"), assert_output_exists(step, "managedIdentityPrincipalId"),
    )


def deployed_event_hubs_grant(site_name: str, install: RunResult, sample: RunResult) -> Grant:
    """The sample's grant, with IDs in the casing Azure Resource Manager gave the AIO extension's ID.

    The sample forms both IDs from the deployment's resource group as Azure Resource
    Manager names it, which can differ in case from the Site's resourceGroup, and
    `guid()` compares exact text.
    """
    step = find_step(sample, site_name, "opc-ua-solution")
    extension = assert_output_exists(find_step(install, site_name, "aio-instance"), "aioExtension")
    return event_hubs_grant(
        *sample_ids(extension["id"], assert_output_exists(step, "eventHub")["namespace"],
                    assert_output_exists(step, "resolvedExtensionName")),
        extension["identityPrincipalId"],
    )


def sample_ids(extension_id: str, namespace: str, extension: str) -> tuple[str, str]:
    """The OPC UA sample's Event Hubs namespace ID and AIO extension ID, as its template forms them."""
    group = re.split("/providers/", extension_id, maxsplit=1, flags=re.IGNORECASE)[0]
    return (
        f"{group}/providers/Microsoft.EventHub/namespaces/{namespace}",
        f"{extension_id.rsplit('/', 1)[0]}/{extension}",
    )


def assert_content_names(grants: list[Grant], site_name: str) -> None:
    """Each grant has exactly one assignment, under the name the content gives it.

    A failure names the role and counts, never an ID or a name, since the
    message reaches public logs.
    """
    for grant in grants:
        rows = wait_for_assignment(grant)
        named = [row for row in rows if str(row.get("name", "")).casefold() == grant.content_name]
        require(len(rows) == 1 and len(named) == 1, (
            f"Site '{site_name_for_output(site_name)}': {grant.label} has {len(rows)} assignments, "
            f"{len(named)} under the name the content gives it. Expected exactly one, under that name."
        ))


def assignments_at(scope: str, *, timeout: float = 120) -> list[dict]:
    """Every role assignment made at exactly this scope, neither inherited nor below it."""
    proc = run_az(
        ["az", "role", "assignment", "list", "--scope", scope, "--fill-principal-name", "false",
         "--fill-role-definition-name", "false", "-o", "json"],
        timeout=timeout,
        redact=(scope,),
    )
    try:
        rows = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError("The role assignment listing was not valid JSON.") from None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise AssertionError("The role assignment listing was not a list of objects.")
    return [row for row in rows if str(row.get("scope", "")).casefold() == scope.casefold()]


def matching(rows: list[dict], grant: Grant) -> list[dict]:
    """The assignments of the grant's role to its principal."""
    return [
        row for row in rows
        if str(row.get("principalId", "")).casefold() == grant.principal_id.casefold()
        and str(row.get("roleDefinitionId", "")).rsplit("/", 1)[-1].casefold() == grant.role_id
    ]


def wait_for_assignment(grant: Grant, *, budget_seconds: float = 180, interval_seconds: float = 15) -> list[dict]:
    """The grant's assignments once at least one is listed, or an empty list when none is listed in time."""
    rows, _ = poll_az_observation(
        lambda timeout: matching(assignments_at(grant.scope, timeout=timeout), grant),
        budget_seconds=budget_seconds,
        interval_seconds=interval_seconds,
    )
    return rows or []


def assign(
    grant: Grant,
    name: str,
    *,
    budget_seconds: float = 300,
    interval_seconds: float = 15,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Assign the grant's role under `name`, as an administrator would after the deployment.

    A new identity can take minutes to reach the directory that Azure checks, so
    `PrincipalNotFound` is retried with transient failures. A retry repeats the
    same assignment name, which Azure accepts when an earlier attempt succeeded.
    No attempt starts at or runs past the budget's end, even when a wait ends
    late, and the last failure is raised instead.
    """
    deadline = clock() + budget_seconds
    last: RuntimeError | None = None
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise last or RuntimeError("The time to assign the role ended before the first attempt.")
        try:
            run_az(
                ["az", "role", "assignment", "create", "--assignee-object-id", grant.principal_id,
                 "--assignee-principal-type", "ServicePrincipal", "--role", grant.role_id,
                 "--scope", grant.scope, "--name", name, "-o", "none"],
                timeout=min(120.0, remaining),
                redact=(*grant.redact, name),
            )
            return
        except RuntimeError as error:
            retry = is_transient_az_failure(error) or "PrincipalNotFound" in str(error)
            if not retry or deadline - clock() <= interval_seconds:
                raise
            last = error
        sleep(interval_seconds)


def grant_stage(grants: list[Grant]) -> tuple[dict[str, list[dict]], dict[Grant, str | RuntimeError]]:
    """Read each grant's scope, then assign each role under a new name, as an administrator would.

    Every scope is read before the first grant, so the reads show what the
    deployments left. A failed grant is kept as its error, and the rest still run.
    """
    before = {scope: assignments_at(scope) for scope in dict.fromkeys(grant.scope for grant in grants)}
    granted: dict[Grant, str | RuntimeError] = {}
    for grant in grants:
        name = str(uuid.uuid4())
        try:
            assign(grant, name)
            granted[grant] = name
        except RuntimeError as error:
            granted[grant] = error
    return before, granted


# --- The live checks of tests/integration/test_role_assignment_modes.py --------------------------


def require_mode(mode: str) -> None:
    current = role_assignment_mode()
    if current != mode:
        pytest.skip(f"This check runs in the {mode} role assignment mode, and this run uses {current}.")


def deployments(request: pytest.FixtureRequest, mode: str, *names: str) -> list:
    """The deployment fixtures a check uses, requested only in the check's own mode.

    A fixture named as a parameter would deploy before the mode is known, so a
    run in another mode would deploy content it never checks.
    """
    require_mode(mode)
    return [request.getfixturevalue(name) for name in names]


def _field(document, *keys):
    """The value at `keys` in a parsed document, or None where the document has no such mapping or key."""
    for key in keys:
        document = document.get(key) if isinstance(document, dict) else None
    return document


def skip_all_stage(request: pytest.FixtureRequest) -> dict:
    """What each scope held after the deployments, and the outcome of each grant."""
    install, sample = deployments(request, "skip-all", "aio_install_result", "opc_ua_solution_result")
    stage = {}
    for name in site_names(install):
        grants = [
            *deployed_install_grants(install, name),
            *deployed_vault_grants(install, name),
            deployed_event_hubs_grant(name, install, sample),
        ]
        stage[name] = (grants, *grant_stage(grants))
    return stage


def check_saved_sites(request: pytest.FixtureRequest, directories: list[Path]) -> None:
    """Each Site has one saved Site file, which lists the feature beside the skip and Secret Sync."""
    (install,) = deployments(request, "skip-all", "aio_install_result")
    for name in site_names(install):
        label = site_name_for_output(name)
        paths = [path for directory in directories if (path := directory / f"{name}.yaml").is_file()]
        require(len(paths) == 1, f"Site '{label}' has no single saved Site file.")
        try:
            document = yaml.safe_load(paths[0].read_text(encoding="utf-8"))
            readable = True
        except (OSError, UnicodeError, yaml.YAMLError):
            # A parse error quotes the line it stopped at, which can hold a private value.
            document, readable = None, False
        require(readable, f"Site '{label}': the saved Site file could not be read as YAML.")
        require(_field(document, "requiredFeatures") == [FEATURE],
                f"Site '{label}': the saved Site does not list only {FEATURE} in requiredFeatures.")
        require(_field(document, "parameters", "skipAllRoleAssignments") is True,
                f"Site '{label}': the saved Site does not set skipAllRoleAssignments to true.")
        require(_field(document, "properties", "deployOptions", "enableSecretSync") is True,
                f"Site '{label}': the saved Site does not enable Secret Sync.")


def check_no_role_assigned(stage: dict) -> None:
    for name, (grants, before, _) in stage.items():
        found = {grant.label: len(before[grant.scope]) for grant in grants if before[grant.scope]}
        require(not found, (
            f"Site '{site_name_for_output(name)}': assignments exist before the grant stage at the "
            f"scope of {found}."
        ))


def check_every_role_granted(stage: dict) -> None:
    for name, (grants, _, granted) in stage.items():
        label = site_name_for_output(name)
        failed = [grant.label for grant in grants if isinstance(granted[grant], RuntimeError)]
        require(not failed, f"Site '{label}': the grant stage could not assign {failed}.")
        for grant in grants:
            rows = wait_for_assignment(grant)
            only_its_own = [str(row.get("name", "")).casefold() for row in rows] == [granted[grant]]
            require(only_its_own, (
                f"Site '{label}': {grant.label} has {len(rows)} assignments after the grant stage. "
                "Expected only the stage's own."
            ))


def storage_existing_stage(
    request: pytest.FixtureRequest, orchestrator, selector, install_manifest: Path, workspace: Path,
) -> tuple:
    """Grant the storage role under another name, then redeploy the schema registry with the skip.

    A failed grant is kept as its error, and the redeploy then does not run.
    """
    (install,) = deployments(request, "storage-existing", "aio_install_result")
    observed = {}
    for name in site_names(install):
        grant = deployed_install_grants(install, name)[0]
        before, granted = grant_stage([grant])
        observed[name] = (grant, matching(before[grant.scope], grant), granted[grant])
    if any(isinstance(assignment, RuntimeError) for _, _, assignment in observed.values()):
        return observed, None, {}
    manifest = Manifest.from_file(install_manifest, workspace_root=workspace)
    manifest.steps[:] = [
        step for step in manifest.steps if isinstance(step, DeploymentStep) and step.name == "schema-registry"
    ]
    require(bool(manifest.steps), "aio-install has no schema-registry step to redeploy.")
    sites = orchestrator.resolve_sites(manifest, selector)
    redeploy = orchestrator.deploy(manifest_path=install_manifest, manifest=manifest, sites=sites)
    # The read waits, since the redeploy can finish before the grant is listed.
    after = {name: wait_for_assignment(grant) for name, (grant, _, _) in observed.items()}
    return observed, redeploy, after


def check_no_storage_role_assigned(stage: tuple) -> None:
    observed, _, _ = stage
    for name, (_, before, _) in observed.items():
        require(not before, (
            f"Site '{site_name_for_output(name)}': the install assigned the storage role "
            f"{len(before)} times despite skipSchemaRegistryStorageRoleAssignments."
        ))


def check_redeploy_succeeded(stage: tuple) -> None:
    observed, redeploy, _ = stage
    failed = [site_name_for_output(name) for name, (_, _, assignment) in observed.items()
              if isinstance(assignment, RuntimeError)]
    require(not failed, f"The storage role could not be granted under another name for {failed}.")
    status = redeploy.status
    require(status is RunStatus.SUCCEEDED, f"The schema registry redeploy ended {status.value}.")
    for name in observed:
        step = find_step(redeploy, name, "schema-registry")
        require(step.status is OperationStatus.SUCCEEDED, (
            f"Site '{site_name_for_output(name)}': the schema registry redeploy did not succeed."
        ))


def check_only_the_other_assignment_remains(stage: tuple) -> None:
    observed, _, after = stage
    for name, (grant, _, assignment) in observed.items():
        label = site_name_for_output(name)
        require(not isinstance(assignment, RuntimeError),
                f"Site '{label}': the storage role was not granted under another name.")
        names = [str(row.get("name", "")).casefold() for row in after[name]]
        require(names == [assignment] and assignment != grant.content_name, (
            f"Site '{label}': the container holds {len(names)} storage role "
            "assignments after the redeploy. Expected only the one granted under another name."
        ))
