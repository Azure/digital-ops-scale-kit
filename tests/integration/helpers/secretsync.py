"""Diagnostic helpers specific to the SecretSync data path.

These helpers live in their own module (rather than `kube.py`) because
they hardcode Azure SecretStore extension conventions: CRD shortnames,
namespace defaults, and the schema of the SecretSync controller's
status fields. Generic kubectl primitives stay in `kube.py`.
"""

from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml

from tests.integration.helpers.kube import KubectlError, kubectl_text

# The Secret Sync sample's steps that PUT the Secret Provider Class from `secrets`.
SECRET_PROVIDER_CLASS_STEPS = ("secretsync", "sync-secrets")


def sample_secrets(sample: dict[str, Any], sites: Iterable[Any]) -> list[dict[str, Any]] | None:
    """The `secrets` list that the selected Sites deploy the Secret Sync sample with.

    A Site's own `secrets` parameter replaces the sample's list. Returns None
    when the Sites use different lists, which one step parameter file cannot keep.
    """
    lists = [site.parameters.get("secrets", sample["secrets"]) for site in sites]
    return lists[0] if lists and all(entries == lists[0] for entries in lists) else None


def add_sample_secret(manifest: Any, secrets: list[dict[str, Any]], added: dict[str, str], folder: Path) -> Path:
    """Add one secret to a loaded Secret Sync sample through a step parameter file.

    The file lists the `secrets` the Sites deploy and the added one, and the
    added value in `secretValues`, which merges with the other values. Both
    steps that PUT the Secret Provider Class take it, so the class keeps every
    object the Sites declare, and step parameters outrank the Site and the manifest.
    """
    steps = [step for step in manifest.steps if step.name in SECRET_PROVIDER_CLASS_STEPS]
    if sorted(step.name for step in steps) != sorted(SECRET_PROVIDER_CLASS_STEPS):
        raise RuntimeError(
            "The Secret Sync sample no longer has one `secretsync` and one "
            "`sync-secrets` step. Update add_sample_secret."
        )
    path = folder / "added-secret.yaml"
    path.write_text(
        yaml.safe_dump({
            "secrets": [*secrets, {"secretName": added["secretName"]}],
            "secretValues": {added["secretName"]: added["value"]},
        }),
        encoding="utf-8",
    )
    for step in steps:
        step.parameters.append(str(path))
    return path


def dump_secretsync_status(
    secretsync_name: str,
    spc_name: str,
    namespace: str,
    controller_namespace: str = "azure-secret-store",
) -> str:
    """Return the .status of the SecretSync CR and SPC plus controller pod phases.

    Args:
        secretsync_name: name of the SecretSync custom resource.
        spc_name: name of the SecretProviderClass custom resource.
        namespace: namespace where the SecretSync and SPC live.
        controller_namespace: namespace of the Azure SecretStore extension
            pods. Defaults to `azure-secret-store`, the Arc extension's
            conventional `releaseNamespace`. Pass an explicit value when
            the cluster's extension was installed with a non-default
            namespace.

    Returns the diagnostic text. Pure status fields and pod metadata only,
    so the output is safe to interpolate into a `pytest.fail` message.
    """
    queries = [
        (
            f"SecretSync `{secretsync_name}` .status",
            ["get", "secretsync", secretsync_name, "-n", namespace,
             "-o", "jsonpath={.status}"],
        ),
        (
            f"SecretProviderClass `{spc_name}` .status",
            ["get", "secretproviderclass", spc_name, "-n", namespace,
             "-o", "jsonpath={.status}"],
        ),
        (
            f"Pods in `{controller_namespace}`",
            ["get", "pods", "-n", controller_namespace, "--no-headers"],
        ),
    ]
    parts: list[str] = []
    for label, args in queries:
        parts.append(f"[{label}]")
        try:
            out = kubectl_text(args).strip()
            parts.append(out or "(empty)")
        except KubectlError as e:
            parts.append(f"(diagnostic query failed: {e})")
        parts.append("")
    return "\n".join(parts).rstrip()
