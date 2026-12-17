# Install AIO on several clusters

Read this file when the user wants AIO on more than one cluster. It replaces
steps 6 and 7 of the deploy-aio skill. Steps 1 to 5 still apply to each
cluster, including the check for an existing AIO instance, and every rule in
"Stay on this path" still holds.

Site Ops pins one release in a project directory, saves one Site per cluster
there, then plans and deploys the selected Sites together from that pin.

## 1. Agree on the project and names

Agree with the user on a project directory, such as `./factory`, and a Site
name for each cluster, such as the cluster name. Site names use lowercase
letters, digits and hyphens.

Confirm that each cluster is in its own resource group. AIO supports one
instance per resource group.

## 2. Pin the release

Every later command reads the release from the project's pin, so all Sites
in the project use one release. Check whether the project has one:

```text
siteops project show "<project>"
```

It prints the pinned release on its `Source:` line, or reports
`Workspace pin not found` or `Project directory not found` when the project
has no pin yet. These two messages are expected here, so continue. When it
reports a pin, tell the user which release it selects and keep it unless
they want another, because pinning another release changes it for every
Site in the project. When you keep it, `<source>` in the commands below is
the approved source whose `siteops source show <source>` names the
publisher on that `Source:` line. If none does, tell the user and ask
rather than guess.

When the project has no pin, or the user wants another release, ask, then
pin the source and release from step 3 of the deploy-aio skill. This
creates the project directory if it does not exist:

```text
siteops --approved-source <source> project pin "<project>" --release <release>
```

Ask before creating files, then create the project's `sites` directory if
it does not exist.

## 3. Save one Site per cluster

The cluster read fills in each Site's subscription, resource group and
region. Give every Site the same optional inputs:

```text
siteops --approved-source <source> --project "<project>" inputs aio-install --input "cluster=<cluster-resource-ID>" --input siteName=<site-name> --read-resources --save-site "<project>/sites/<site-name>.yaml"
```

Site Ops never overwrites a file or reuses the name of a configured Site. If
it refuses, ask the user rather than choosing another name.

## 4. Plan only the new Sites

Select the Sites by name:

```text
siteops --approved-source <source> --project "<project>" plan aio-install -l name=<site-name>,name=<other-site-name>
```

The manifest deploys three Sites at once by default. For more, add
`--parallel` with the Site count to both plan and deploy. Do not select by a
shared label such as `environment=dev`. It can include clusters that already
run AIO, and deploying `aio-install` again can overwrite their settings.

Continue only when the plan prints `Executable: yes`. Summarize the plan
with one line for each Site (name, resource group, region, AIO release, and
each role grant that runs as written or skipped, read per step and setting
as step 6 of the deploy-aio skill describes), then each line under a Site's
`Settings changed from their defaults:`, every warning under
`Diagnostics:`, including one that starts `Warning (N Sites):` and any lines
that continue it, and the plan's Operations line. End your reply with this
line, in plain text: "Reply deploy to run this plan." Do not ask through a
question tool or form. Then end your turn. Do not deploy in this turn.

## 5. Deploy after confirmation

When the user's next message agrees to this plan, such as `deploy` or
`yes`:

```text
siteops --approved-source <source> --project "<project>" deploy aio-install -l name=<site-name>,name=<other-site-name> --yes
```

Report the result for each Site, then continue with step 8 of the deploy-aio
skill for each cluster. For each Site whose plan skipped a grant, an
administrator checks that Site's skipped grants and supplies whichever is
missing, before any health check. The saved Sites and the pin remain in the
project, so a later upgrade can reuse them with the upgrade-aio skill.
