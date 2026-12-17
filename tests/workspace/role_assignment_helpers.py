"""The role assignment skips that AIO content declares, and a project of configured Sites, for the workspace tests."""

from pathlib import Path

import yaml

FEATURE = "aio.role-assignment-control/v1"
ALL = "skipAllRoleAssignments"
STORAGE_SKIP = "skipSchemaRegistryStorageRoleAssignments"
REGISTRY_SKIP = "skipAioSchemaRegistryRoleAssignments"
VAULT_SKIP = "skipSecretSyncKeyVaultRoleAssignments"
SKIPS = (ALL, STORAGE_SKIP, REGISTRY_SKIP, VAULT_SKIP)


def _project(tmp_path: Path, site: dict, fleet: dict | None = None) -> Path:
    project = tmp_path / "project"
    (project / "sites").mkdir(parents=True)
    if fleet is not None:
        (project / "sites" / "fleet.yaml").write_text(yaml.safe_dump(
            {"apiVersion": "siteops/v1", "kind": "SiteTemplate", **fleet}), encoding="utf-8")
    (project / "sites" / f"{site['name']}.yaml").write_text(yaml.safe_dump(site), encoding="utf-8")
    return project
