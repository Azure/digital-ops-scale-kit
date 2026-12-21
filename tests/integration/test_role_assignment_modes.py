"""Integration tests for the E2E role assignment modes.

`E2E_ROLE_ASSIGNMENT_MODE` selects how the run's Site treats the roles that AIO
content assigns:

- `managed`, the default: the content assigns every role, and the install,
  Secret Sync and OPC UA modules check the names it gives them. This module
  runs nothing.
- `skip-all`: the Site that `siteops inputs --save-site` wrote with
  `skipAllRoleAssignments=true` assigns none. After the install and the OPC UA
  solution sample deploy, this module checks that no role is assigned at the
  storage container, the schema registry, the Key Vault or the Event Hubs
  namespace, then grants every role as an administrator would. The later
  modules then need those grants for AIO health, a delivered secret, a schema
  write and telemetry.
- `storage-existing`: the Site skips only the storage role. This module grants
  that role under another name and redeploys the schema registry with the
  skip, which Azure would otherwise refuse with `RoleAssignmentExists`.

The workflow runs this module first, so the grants exist before the modules
that use them.
"""

import pytest

from tests.integration.conftest import WORKSPACE_PATH, _extra_sites_dirs
from tests.integration.helpers import roles

pytestmark = [pytest.mark.integration]

INSTALL = WORKSPACE_PATH / "manifests" / "aio-install" / "manifest.yaml"


@pytest.fixture(scope="module")
def skip_all_stage(request):
    """What each scope held after the deployments, and the outcome of each grant."""
    with roles.published_failure("The skip-all grant stage"):
        return roles.skip_all_stage(request)


class TestSkipAllRoleAssignments:
    """A Site saved with `skipAllRoleAssignments=true` deploys without any role assignment."""

    def test_the_saved_site_lists_the_feature_beside_the_skip(self, request):
        with roles.published_failure("The saved Site check"):
            roles.check_saved_sites(request, _extra_sites_dirs())

    def test_no_role_is_assigned_at_any_scope(self, skip_all_stage):
        with roles.published_failure("The check that no role is assigned"):
            roles.check_no_role_assigned(skip_all_stage)

    def test_the_grant_stage_assigns_every_role(self, skip_all_stage):
        with roles.published_failure("The grant stage check"):
            roles.check_every_role_granted(skip_all_stage)


@pytest.fixture(scope="module")
def storage_existing_stage(request, orchestrator, selector):
    """Grant the storage role under another name, then redeploy the schema registry with the skip.

    A failed grant is kept as its error, and the redeploy then does not run.
    """
    with roles.published_failure("The storage-existing stage"):
        return roles.storage_existing_stage(request, orchestrator, selector, INSTALL, WORKSPACE_PATH)


class TestStorageExistingRoleAssignment:
    """A storage role granted under another name survives a redeploy with `skipSchemaRegistryStorageRoleAssignments`."""

    def test_the_skipped_install_assigned_no_storage_role(self, storage_existing_stage):
        with roles.published_failure("The check that the install assigned no storage role"):
            roles.check_no_storage_role_assigned(storage_existing_stage)

    def test_the_redeploy_with_the_skip_succeeds(self, storage_existing_stage):
        with roles.published_failure("The redeploy check"):
            roles.check_redeploy_succeeded(storage_existing_stage)

    def test_only_the_assignment_under_another_name_remains(self, storage_existing_stage):
        with roles.published_failure("The check of the storage role after the redeploy"):
            roles.check_only_the_other_assignment_remains(storage_existing_stage)
