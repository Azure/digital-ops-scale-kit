# contracts/

Documents owned by the workspace: rules for composing parameter sources
before a deployment template receives them, and the content interface that
Site Ops admits Sites against.

`aio-catalog.yaml` declares:

- collection identity for devices, assets, endpoints, profiles, and dataflows
- seed identities that the provider owns, such as `default`
- provider references such as asset `deviceRef` and dataflow `endpointRef`
- nested lookup from an asset endpoint name into its selected device
- fields recorded with their bound value and reason when the current catalog
  cannot resolve their target

Site Ops interprets only the generic path and identity grammar. Azure IoT
Operations names and reference semantics remain in this workspace.

Resource set authors normally edit files under `resource-sets/`, not this
contract. Change the contract when a new resource kind or provider reference
joins the catalog.

`content-interface.yaml` declares what this content provides to Sites: the
feature `aio.role-assignment-control/v1` with the four role assignment skips,
and `skipRoleAssignments` as the earlier name of
`skipSecretSyncKeyVaultRoleAssignments`. See
[content interface](../../../docs/content-interface.md) and
[Azure roles](../../../docs/ci-cd-setup.md#azure-roles).

Each template that a Manifest deploys and that writes a role assignment,
directly or through the modules it deploys, declares
`skipAllRoleAssignments` and, when it is `true`, skips every grant it
writes. A module that holds grants, such as
`templates/secretsync/modules/keyvault-roles.bicep`, need not declare the
setting when the template that deploys it skips the whole module.
`skipAllRoleAssignments` keeps its meaning, every grant the content writes,
so it covers the samples' grants and every later one. A skip for one grant is named
`skip<Identity><Target>RoleAssignments`, plural, where `<Identity>` names the
identity that receives the grant, such as `Aio` for the AIO extension,
`SchemaRegistry` for the schema registry or `SecretSync` for the Secret Sync
managed identity, and `<Target>` names the resource that the grant is on.
When a new grant goes to the same identity on the same resource as an
existing skip's, add the role's short name before `RoleAssignments`, such as
`skipSecretSyncKeyVaultCertificatesRoleAssignments`. Never reuse a published
name. Each per grant skip covers exactly the grants that
[Assign Azure roles](../../../docs/ci-cd-setup.md#assign-azure-roles) lists for it,
and those never change: a new grant gets its own skip in a new content
feature, since a published content feature's settings never change, and
every later release keeps providing each published feature. The OPC UA
solution sample's `createRoleAssignment` setting predates these skips and
keeps its name.

A new grant needs each of these, and
`tests/workspace/test_role_assignment_control.py` pins the grant to the
settings that skip it and checks each table against it:

- the skip in a new content feature in `content-interface.yaml`,
  with its row in `entry.yaml`, and a typed input in the input contract of
  each Manifest under `manifests` that deploys the grant, its `inputs.yaml`
  or, beside a Manifest file of another name, `<name>.inputs.yaml`
- its row in the role table of
  [Assign Azure roles](../../../docs/ci-cd-setup.md#assign-azure-roles), and
  its principal, scope and lookup command in
  [Deploy without role assignment rights](../../../docs/ci-cd-setup.md#deploy-without-role-assignment-rights)
- a row in each table that maps a step to its skip: "RoleAssignmentExists"
  in [troubleshooting](../../../docs/troubleshooting.md#roleassignmentexists),
  and the plugin's `troubleshoot-siteops/references/errors.md` and
  `deploy-aio/SKILL.md`
