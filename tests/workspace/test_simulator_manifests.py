"""Both OPC PLC simulator copies keep the runtime contract that the live checks rely on.

The live suite waits for each simulator's readiness, reads its pods by label and records its
restarts, so the names it uses and the trust Job of each copy are checked here, where a refresh of a
copy from upstream would otherwise drop them unnoticed.
"""

import re
from pathlib import Path

import pytest
import yaml

from tests.integration import test_opc_ua_solution_manifest as opc_ua
from tests.integration import test_resource_set_samples_manifest as resource_set
from tests.shell_helpers import run_script

SAMPLES = Path(__file__).resolve().parents[2] / "workspaces" / "iot-operations" / "samples"
COPIES = {
    "opc-ua-solution": (
        SAMPLES / "opc-ua-solution" / "opc-plc-simulator.k8s",
        (opc_ua.SIMULATOR_DEPLOYMENT_NAME, opc_ua.SIMULATOR_SERVICE_NAME,
         opc_ua.SIMULATOR_SELECTOR),
    ),
    "resource-set-composition": (
        SAMPLES / "resource-set-composition" / "opc-plc.k8s",
        (resource_set._SIMULATOR_DEPLOYMENT, resource_set._SIMULATOR_SERVICE,
         resource_set._SIMULATOR_SELECTOR),
    ),
}


def _objects(path: Path) -> dict[str, list[dict]]:
    objects: dict[str, list[dict]] = {}
    for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        objects.setdefault(document["kind"], []).append(document)
    return objects


@pytest.mark.parametrize("copy", COPIES)
def test_the_live_checks_name_the_simulator_the_copy_deploys(copy):
    path, (deployment_name, service_name, selector) = COPIES[copy]
    objects = _objects(path)
    [deployment], [service] = objects["Deployment"], objects["Service"]

    labels = deployment["spec"]["selector"]["matchLabels"]
    assert deployment["spec"]["template"]["metadata"]["labels"] == labels
    assert deployment["metadata"]["name"] == deployment_name
    assert service["metadata"]["name"] == service_name
    assert ",".join(f"{key}={value}" for key, value in sorted(labels.items())) == selector
    assert service["spec"]["selector"] == labels


def _needed_grants(script: str) -> dict[str, set[str]]:
    """The Secret verbs the trust script needs: `get` on each certificate it reads and each Secret it
    waits for, and `get` and `patch` on each Secret it patches."""
    grants: dict[str, set[str]] = {}
    for name in [*re.findall(r"wait_for_certificate ([\w-]+)", script),
                 *re.findall(r"^\s*wait_for_secret ([\w-]+)$", script, re.MULTILINE)]:
        grants.setdefault(name, set()).add("get")
    for name in re.findall(r"kubectl patch secret ([\w-]+)", script):
        grants.setdefault(name, set()).update({"get", "patch"})
    return grants


@pytest.mark.parametrize("copy", COPIES)
def test_the_trust_role_grants_only_the_secrets_its_script_uses(copy):
    """The names come from the script, so a Secret the script starts to read or patch fails here
    until the Role names it too."""
    objects = _objects(COPIES[copy][0])
    [role], [binding], [job], [script] = objects["Role"], objects["RoleBinding"], objects["Job"], objects["ConfigMap"]
    [body] = script["data"].values()

    granted: dict[str, set[str]] = {}
    for rule in role["rules"]:
        assert (rule["apiGroups"], rule["resources"]) == ([""], ["secrets"]) and rule.get("resourceNames")
        for name in rule["resourceNames"]:
            granted.setdefault(name, set()).update(rule["verbs"])

    assert granted == _needed_grants(body) and len(granted) == 4
    assert binding["roleRef"]["name"] == role["metadata"]["name"]
    assert [subject["name"] for subject in binding["subjects"]] == [
        job["spec"]["template"]["spec"]["serviceAccountName"]
    ]


# Each copy's trust list and certificate. The connector's certificate and trust list are shared.
TRUST = {
    "opc-ua-solution": ("opc-plc-trust-list", "opc-plc-default-application-cert"),
    "resource-set-composition": ("resource-set-opc-plc-trust", "resource-set-opc-plc-cert"),
}
CONNECTOR_CERTIFICATE = "aio-opc-opcuabroker-default-application-cert"
CONNECTOR_TRUST = "aio-opc-ua-broker-trust-list"
# As kubectl does, a read of a Secret that does not exist yet fails. A certificate's Secret then
# exists without its certificate for one more read. Reads and patches are logged, and so is one
# outside `timeout`, which could wait for the API server without end. In a pod, kubectl finds the
# API server only while no connection option is set, so a call with one fails, as it does there.
KUBECTL = r"""
timeout() { (shift; bounded=1; "$@"); }
kubectl() {
  case "$*" in
    *--request-timeout*|*--server*|*--token*|*--certificate-authority*|*--context*|*--cluster*)
      echo "localhost:8080 $*" >> calls.log; return 1 ;;
    *"get secret "*|*"patch secret "*)
      [ -n "${bounded:-}" ] || echo "unbounded $*" >> calls.log ;;
  esac
  case "$*" in
    *"get secret "*)
      name=$(printf '%s\n' "$*" | sed -n 's/.*get secret \([^ ]*\).*/\1/p')
      echo "read $name" >> calls.log
      reads=$(cat "reads-$name" 2>/dev/null || echo 0)
      echo $((reads + 1)) > "reads-$name"
      [ "$reads" -gt 0 ] || return 1
      case "$*" in *jsonpath*) [ "$reads" -gt 1 ] && printf 'Y2VydA==' ;; esac
      return 0 ;;
    *"create secret generic temp "*) printf '{"cert":"Y2VydA=="}' ;;
    *"patch secret "*)
      echo "patch $(printf '%s\n' "$*" | sed -n 's/.*patch secret \([^ ]*\).*/\1/p')" >> calls.log ;;
    *) echo "unexpected $*" >> calls.log; return 1 ;;
  esac
}
sleep() { :; }
"""


@pytest.mark.parametrize("copy", COPIES)
def test_the_trust_job_patches_each_trust_list_once_its_secrets_exist(copy, tmp_path):
    objects = _objects(COPIES[copy][0])
    [job], [script] = objects["Job"], objects["ConfigMap"]
    [body] = script["data"].values()
    simulator_trust, simulator_certificate = TRUST[copy]

    # The Job runs the script with /bin/sh, whose command substitutions keep `set -e`, as Bash does
    # in POSIX mode. So a read that fails inside one ends the script unless it is handled.
    result = run_script(body, tmp_path, {}, shell_options=("-o", "posix"), functions=KUBECTL)

    assert job["spec"]["backoffLimit"] == 6 and body.splitlines()[:2] == ["#!/bin/sh", "set -eu"]
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines() == [
        *[f"read {CONNECTOR_CERTIFICATE}"] * 3, f"patch {simulator_trust}",
        *[f"read {simulator_certificate}"] * 3, *[f"read {CONNECTOR_TRUST}"] * 2,
        f"patch {CONNECTOR_TRUST}",
    ]
