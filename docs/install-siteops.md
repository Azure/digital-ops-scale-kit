# Install Site Ops from a release

Install an identified Site Ops build without cloning this repository.
If uv is available, use the release's exact wheel command. Otherwise, use
its generated Windows or Linux bootstrap. Both routes use
stock [uv](https://docs.astral.sh/uv/) and its normal tool and Python locations.

The wheel route uses your approved dependency feed. The bootstrap
authenticates an archive containing the same engine wheel and its complete
recorded dependencies. Choose the route whose requirements and provenance
guarantees match your environment.

A Site Ops release installs the engine only. Workspace content has its own
source and version. Select a compatible release from an approved source with
`--source SOURCE@RELEASE` in the [guided deployment](guided-inputs.md),
use a [workspace pin](projects.md#run-project-pin) for repeatable fleets,
or use a local checkout. Installing the engine does not acquire or authorize
that content.

A release without these assets uses the
[linked Site Ops release](releasing.md#release-content-against-an-existing-engine)
or the [contributor source installation](../CONTRIBUTING.md#development-setup)
path.

## Choose an installation route

The bootstrap scripts support Windows x64 and x64 Linux distributions based
on glibc, such as Ubuntu 24.04, Ubuntu 26.04 and Azure Cloud Shell. Install
`curl` and GitHub CLI 2.95 or a later 2.x release first. The scripts need no
administrator rights and install no OS packages. Run them as your own
user: the Linux script refuses to run as root through `sudo`, and the
Windows script reports an elevated terminal. Run the PowerShell script with
`powershell.exe -NoProfile -ExecutionPolicy Bypass -File`, as the examples
do, so its changes stay in that process. It refuses to run when dot-sourced
or through `Invoke-Expression`. Select an exact approved release. Its release notes provide complete commands with the
tag, source commit, publisher and script digest already filled in.
Do not use a floating branch or `latest` as installation
authority. Both scripts disclose required tool changes and ask for consent.
With an explicit source commit, print those changes and stop without downloading anything by adding
`--dry-run` on Linux or `-DryRun` on Windows to the script invocation.
Use `--yes` on Linux or `-Yes` on Windows only for an explicitly approved
unattended installation. On Windows, the bootstrap also adds uv's command
directory to your user PATH, so new terminals find `siteops`. Add
`-NoModifyPath` to keep your saved PATH unchanged. Use these routes with
releases that contain the bootstrap and compatible workspace assets. Check
the selected release's asset inventory before using these commands. Azure
login and deployment are separate.

| Route | Choose it when | Requirements |
|---|---|---|
| [You have uv](#install-the-release-wheel) | uv and a package feed that serves the runtime dependencies are already configured. | uv from an approved channel and a configured package feed. |
| [One command](#bootstrap-from-https) | uv is not installed, or you want the verified installation archive. | Supported shell, `curl` and GitHub CLI 2.95 or a later 2.x release. No administrator rights. |
| [Checks the script's GitHub attestation before it runs](#verify-the-bootstrap-script) | Your policy requires publisher provenance before any installer code runs. | The same as one command, with GitHub CLI 2.95 or a later 2.x release from an approved channel. No GitHub login. |
| [Restricted networks](#restricted-networks) | Your network blocks GitHub. | A connected machine to verify the release. Inside your network, Python 3.10 or newer, and Azure CLI and Bicep from approved channels. |

Managed environments can [provision approved tools first](#before-you-start),
then use the same verified bootstrap. This keeps one bundle verification
and installation path.

The uv route trusts the approved release channel and dependency feed.
Native uv does not verify the detached proof. The one command route trusts
official HTTPS delivery for the initial script, which is not independently
authenticated before it starts. It is suitable when your policy accepts the
official release endpoint as that authority. Later verification of the
archive does not retroactively authenticate that script. For publisher
provenance before any installer code runs, select the verified path. It
checks the detached proof, exact publisher, source commit, signing workflow,
caller and runner before execution. A checksum obtained alongside a script
from the same location does not add independent publisher authentication.
The script enrolls a source only when you ask it to.

### Bootstrap from HTTPS

Run the commands from your home directory or another directory that only you can change.
Replace `<release>` with an approved release that includes an engine:

```bash
curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
  --tlsv1.2 --output siteops-bootstrap.sh \
  "https://github.com/Azure/digital-ops-scale-kit/releases/download/<release>/siteops-bootstrap.sh" &&
bash siteops-bootstrap.sh --release "<release>"
```

```powershell
& "$([Environment]::SystemDirectory)\curl.exe" -q --fail --silent --show-error --location `
  --proto '=https' --proto-redir '=https' --tlsv1.2 --output siteops-bootstrap.ps1 `
  "https://github.com/Azure/digital-ops-scale-kit/releases/download/<release>/siteops-bootstrap.ps1"
if ($LASTEXITCODE -eq 0) {
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\siteops-bootstrap.ps1 -Release "<release>"
}
```

If the tag contains `/`, use `%2F` in the download URL and keep the original
tag in the script's release argument.

If a release's bootstrap requires a source commit, use its explicit release
notes command instead.

Every `curl` command starts with `-q`, which keeps a personal curl
configuration file such as `.curlrc` from changing the download. Proxy and
certificate settings from the environment and the system still apply. The
Windows commands run `curl.exe` and `icacls.exe` from the Windows system
directory, so an earlier `PATH` entry cannot replace them.

The short command downloads the script over HTTPS and runs it before anything
is authenticated. It trusts the official HTTPS endpoint and the complete
script bytes it serves. It does not check the script's digest or publisher
independently. Download fully before running. Never pipe a remote
response into a shell. Both forms stop before execution if the download fails.
The PowerShell form runs the file at its explicit local path. It creates no private download directory
or ACL grants. Use a protected directory, not shared writable storage.
Normal installation without a commit always downloads the evidence from the
release location into private staging. Only the preview reads evidence beside
the script. It admits the script's location and both files, and refuses rather
than downloading if any admission check fails.

Without `--source-commit` or `-SourceCommit`, the bootstrap verifies the
engine archive's detached attestation under the selected repository, source
branch, caller, signing workflow identity, OIDC issuer and runner policy.
The defaults authenticate the official publisher's main branch and release
workflow on the required runner class.
It requires one unambiguous source commit of 40 lowercase hexadecimal
characters from the verified certificate, then runs the existing verification
again with that commit pinned as both source and signer digest.
It uses the same admitted GitHub CLI and disables its telemetry.
A failed discovery or pinned check stops installation.
Supplying a source commit keeps the explicit pinned route and skips discovery.

Direct engine selection binds the requested tag through that release's
download location, which is locked because official releases are immutable.
This is a publication requirement, not a bootstrap check. The archive has
no signed tag field.
The existing payload checks compare the engine version with its authenticated
bundle metadata and wheel bytes. They do not prove that the archive names
the requested tag. With content selection below, the authenticated reference
names the requested content release. Without a commit, the release download
location selects which signed reference is used, as for the engine route.
Neither route takes a commit from a tag API, release JSON or filename.

For `--dry-run` or `-DryRun` without a commit, first stage the release's
`siteops-install.zip` and its detached proof beside the script in that protected
directory. For content selection, stage `siteops-engine.json` and its proof
instead. The preview verifies discovery and the pinned proof, prints the
discovered commit and creates no Site Ops files. It refuses if the evidence
is absent. It reports source provenance, not resolution of a content reference
or validation of the engine payload. GitHub CLI may refresh its signing roots,
so this is not a claim of offline verification.

For a size and digest check before execution, copy the complete Bash or
PowerShell command from your approved release's
`Install Site Ops` section. It downloads the script fully, checks the exact
size and SHA-256 from the reviewed release instructions, then runs it from
a fresh private directory. A failed download or mismatch stops execution.
The command removes its temporary script when it finishes.
It also pins the reviewed source commit. If you authenticate the script
independently, use this pinned invocation or pass `--source-commit` or
`-SourceCommit` with a commit from a trusted channel. Keep that commit rather
than enabling discovery.

Run it from a trusted user shell with the normal protected temporary
directory. The generated command installs the engine only. It asks before
tool changes and leaves Azure authentication and source enrollment separate.
The scripts do not run `gh auth login` or `az login`, and they download
public release assets anonymously. The PowerShell command sets its
execution policy only for the child process. An organization policy may
still prohibit unsigned scripts. Use your approved managed installation
path in that case.

With an explicit source commit, repeating the same
selected installation checks the retained bundle before
skipping native tool changes. The script retains the authenticated ZIP and proof
in private user storage for that exact release selection. It rechecks
their proof on repeat without downloading the same assets again. Without
a commit, discovery downloads the archive and proof again before choosing
that cache. This
uses additional disk space beside the extracted bundle. A different
build or an explicit repair requires
`--replace` on Linux or `-Replace` on Windows. This opts into native
uv replacement or repair in ordinary shared uv tool storage. Review the
selected version, source commit and existing installation before using it. An interrupted
extraction or changed retained bundle fails for inspection rather than
overwriting the existing directory. The bootstrap does not claim a
transactional rollback.

### Install the engine selected by a content release

With a reviewed bootstrap that supports content selection, use
`--content-release` or `-ContentRelease` in place of the direct engine
`--release` or `-Release` input. Supply the content release's tag and full
source commit:

```bash
bash ./siteops-bootstrap.sh --content-release "<content-release-tag>" \
  --source-commit "<content-source-commit>"
```

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\siteops-bootstrap.ps1 `
  -ContentRelease "<content-release-tag>" -SourceCommit "<content-source-commit>"
```

Obtain and approve the bootstrap itself through one of the routes above.
If you authenticated the script independently, keep the source commit from
your trusted instructions. For the HTTPS route, you may omit the source commit.
Discovery verifies the content release's
engine reference under `_release-candidate.yaml`, reads its certified source
commit, then rechecks the reference with that commit pinned. The existing
reference parser requires its signed release tag and revision to match the
requested content selection before selecting an engine.
Content selection does not authenticate a script you already executed.
The selected content release must publish `siteops-engine.json` and its
detached proof. The bootstrap verifies that reference, displays the selected
engine, then separately checks the exact engine bundle, proof and version
before installation. The referenced engine may belong to an earlier release
in the same source repository.

Direct engine installation remains available with `--release` or `-Release`,
including older combined releases. A missing or rejected content reference
does not fall back to another engine or a source checkout. For a release
without that metadata, use its explicit engine installation instructions.
Do not combine the two release inputs.

With an explicit commit, repeat installation
rechecks both retained proofs without downloading the same assets again.
Otherwise, discovery downloads the reference and proof again before choosing
those caches. Changing engines still requires explicit replacement.
Source enrollment remains a separate choice and applies to the selected
content source, not a policy supplied by the engine reference. Installation
does not acquire workspace content, sign in or authorize Azure deployment.

### Verify the bootstrap script

Your release's notes contain this command with every value filled in.
Expand `Verify the script before it runs` in their `Install Site Ops`
section and copy it from there. The placeholders below explain the checks
and let you build the command without the notes.

Install GitHub CLI 2.95 or a later 2.x release through an approved channel
before any route. Some distribution packages, such as Ubuntu 24.04's, are
older than the qualified verifier. Download the versioned script and its proof without
executing either one. Neither public asset requires GitHub authentication.
The verification below uses the source commit from your reviewed release
instructions, not an identity read from the script or proof.

Linux:

```bash
(
  set -euo pipefail
  tag="<approved-release-tag>"; sha="<full-source-commit>"
  download="$(mktemp -d)"; chmod 700 "$download"
  script="$download/siteops-bootstrap.sh"
  url="https://github.com/Azure/digital-ops-scale-kit/releases/download/${tag//\//%2F}/"
  curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --tlsv1.2 --max-redirs 3 --max-time 120 --output "$script" "${url}siteops-bootstrap.sh"
  curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --tlsv1.2 --max-redirs 3 --max-time 120 --output "$script.attestation.jsonl" \
    "${url}siteops-bootstrap.sh.attestation.jsonl"
  repository="Azure/digital-ops-scale-kit"
  source_ref="refs/heads/main"
  signer="https://github.com/$repository/.github/workflows/_siteops-distribution.yaml@$source_ref"
  builder="https://github.com/$repository/.github/workflows/release.yaml@$source_ref"
  query="length > 0 and all(.[]; .verificationResult.mediaType == \"application/vnd.dev.sigstore.verificationresult+json;version=0.1\" and (.verificationResult.signature.certificate | .buildConfigURI == \"$builder\" and .buildConfigDigest == \"$sha\" and .runnerEnvironment == \"self-hosted\"))"
  verified="$(gh attestation verify "$script" --bundle "$script.attestation.jsonl" \
    --repo "$repository" --cert-identity "$signer" --source-ref "$source_ref" \
    --source-digest "$sha" --signer-digest "$sha" \
    --cert-oidc-issuer https://token.actions.githubusercontent.com \
    --predicate-type https://slsa.dev/provenance/v1 --hostname github.com \
    --digest-alg sha256 --format json --jq "$query")"
  [[ "$verified" == true ]] || { echo "Script verification failed." >&2; exit 1; }
  bash "$script" --release "$tag" --source-commit "$sha"
)
```

Windows PowerShell:

```powershell
& {
  $ErrorActionPreference = "Stop"
  $tag = "<approved-release-tag>"; $sha = "<full-source-commit>"
  $system = [Environment]::SystemDirectory
  $download = Join-Path $env:TEMP ("siteops-bootstrap-" + [guid]::NewGuid())
  New-Item -ItemType Directory -Path $download | Out-Null
  $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
  & "$system\icacls.exe" $download /inheritance:r /grant:r "*${sid}:(OI)(CI)F" | Out-Null
  if ($LASTEXITCODE -ne 0) { throw "The download directory could not be protected." }
  $script = Join-Path $download "siteops-bootstrap.ps1"
  $url = "https://github.com/Azure/digital-ops-scale-kit/releases/download/$([uri]::EscapeDataString($tag))/"
  foreach ($name in @("siteops-bootstrap.ps1", "siteops-bootstrap.ps1.attestation.jsonl")) {
    & "$system\curl.exe" -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' `
      --tlsv1.2 --max-redirs 3 --max-time 120 --output (Join-Path $download $name) ($url + $name)
    if ($LASTEXITCODE -ne 0) { throw "A bootstrap asset could not be downloaded." }
  }
  $repository = "Azure/digital-ops-scale-kit"; $sourceRef = "refs/heads/main"
  $signer = "https://github.com/$repository/.github/workflows/_siteops-distribution.yaml@$sourceRef"
  $builder = "https://github.com/$repository/.github/workflows/release.yaml@$sourceRef"
  $lines = [Collections.Generic.List[string]]::new(); $bytes = 0
  $preference = $ErrorActionPreference
  try {
    $ErrorActionPreference = "Continue"
    & gh.exe attestation verify $script --bundle "$script.attestation.jsonl" `
      --repo $repository --cert-identity $signer --source-ref $sourceRef `
      --source-digest $sha --signer-digest $sha `
      --cert-oidc-issuer https://token.actions.githubusercontent.com `
      --predicate-type https://slsa.dev/provenance/v1 --hostname github.com `
      --digest-alg sha256 --format json 2>$null | ForEach-Object {
        $bytes += [Text.Encoding]::UTF8.GetByteCount($_) + 1
        if ($bytes -gt 8388608) { throw "Verification evidence is too large." }
        $lines.Add($_)
      }
    $status = $LASTEXITCODE
  } finally { $ErrorActionPreference = $preference }
  if ($status -ne 0 -or $lines.Count -eq 0) { throw "Script verification failed." }
  $observations = @((($lines -join "`n") | ConvertFrom-Json))
  if ($observations.Count -lt 1 -or $observations.Count -gt 128) {
    throw "Script verification returned an unsupported result count."
  }
  $expected = @{
    subjectAlternativeName = $signer
    issuer = "https://token.actions.githubusercontent.com"
    sourceRepositoryURI = "https://github.com/$repository"
    sourceRepositoryDigest = $sha
    sourceRepositoryRef = $sourceRef
    buildSignerDigest = $sha
    buildConfigURI = $builder
    buildConfigDigest = $sha
    runnerEnvironment = "self-hosted"
  }
  foreach ($item in $observations) {
    $verified = $item.verificationResult
    $certificate = $verified.signature.certificate
    if ($verified -isnot [pscustomobject] -or $certificate -isnot [pscustomobject] -or
        $verified.mediaType -isnot [string] -or
        -not [string]::Equals($verified.mediaType,
          "application/vnd.dev.sigstore.verificationresult+json;version=0.1", [StringComparison]::Ordinal)) {
      throw "Unsupported verified script observation."
    }
    foreach ($key in $expected.Keys) {
      $value = $certificate.PSObject.Properties[$key].Value
      if ($value -isnot [string] -or
          -not [string]::Equals($value, $expected[$key], [StringComparison]::Ordinal)) {
        throw "The verified script certificate differs from the selected release."
      }
    }
  }
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File $script `
    -Release $tag -SourceCommit $sha
  if ($LASTEXITCODE -ne 0) { throw "Site Ops installation did not complete." }
}
```

Do not change these publisher, workflow or runner values to accommodate a
failed check. Confirm that the repository is the publisher you intend. The
checks prove that its workflows built the script, not that it is the right
publisher. The command installs the engine only. Enroll a content source
separately, as described in [Use the installed CLI](#use-the-installed-cli).
The release ZIP has its own detached proof and is verified
again by the authenticated script. In a managed environment,
[provision approved tools first](#before-you-start). Preinstalled tools that
already meet the supported versions are retained.

### Azure Cloud Shell and Codespaces

Azure Cloud Shell provides `curl`, GitHub CLI and Azure CLI. The bootstrap
acquires pinned native uv when needed and provisions Python managed by uv,
without requiring a system Python, pipx or virtualenv installation.
On every host it makes no OS package changes and fails with a remedy if
`curl` or GitHub CLI is missing. It reports a missing Azure CLI without
failing, because only later Azure operations need it.

The authenticated application uses only bundled wheels and no package index.
Runtime downloads use uv's verified catalog and system certificates, or an
explicitly configured HTTPS `UV_PYTHON_INSTALL_MIRROR`. Keep configuration
and diagnostics private. uv does not read pip configuration. The ordinary
online wheel route separately uses your approved uv package index.
Check whether your Cloud Shell storage persists `$HOME`. An idle
or interrupted session may end a long deployment. Confirm the current Azure
identity and subscription privately before resource reads or deployment.

The Bash bootstrap keeps retained files under
`${XDG_DATA_HOME:-$HOME/.local/share}/siteops` and stages downloads inside
it, so the system temporary directory is not used. The directory must be
private to the current user, and its ancestors must not be untrusted or
symlinked. Ancestors may be writable by your own user private group, as
with the common `0002` login umask, but not by other users or shared groups.
If your XDG data path is shared, select a private location that you own with
trusted ancestors before installing. The script checks the existing
directories before it asks for consent, without creating any, and rejects
an unsafe root before choosing a retained uv executable or reading cached
assets. The Windows bootstrap checks the same boundary for its
`LOCALAPPDATA\siteops` directory, including ancestor write access and
reparse points, before asking for consent and again before using retained
tools or downloads. It stages
downloads in `LOCALAPPDATA\siteops\install-staging`, never `%TEMP%`, and
removes each run's directory when it exits. Both scripts use the first
GitHub CLI on `PATH` only when the executable and every parent directory
are owned by you or the system and other users cannot modify, delete or
change permissions on them. Standard Program Files installations and
installations for a single user qualify. Shims in shared locations do not.
Site Ops turns off GitHub CLI telemetry for the commands it runs. It also
checks the complete path and ACL of selected uv tools, ordinary uv storage
and the concrete Python that uv manages before running them. Existing qualified uv
0.12.20 is reused when its executable bytes and path pass admission.
Otherwise the script acquires the native archive pinned by checksum into a
protected Site Ops tooling cache without changing another uv installation.
When no uv is on `PATH`, both scripts also place the pinned uv in your
ordinary command directory for later `uv tool uninstall siteops`. Both
scripts provision Python without command aliases, and the Windows
bootstrap adds no Python registry entries. Explicit
`UV_TOOL_DIR`, `UV_TOOL_BIN_DIR` and `UV_PYTHON_INSTALL_DIR` are honored
after path admission. The runtime download uses uv's trusted system
certificates or an explicitly configured HTTPS
`UV_PYTHON_INSTALL_MIRROR`. The authenticated application installation
uses only bundled wheels and no package index.
An otherwise private data root does not make an existing writable
child directory or executable safe. On Windows, the fixed
`ROOT_PATH`, `ROOT_ANCESTOR_*` and `ROOT_DATA_*` error categories
distinguish a path, ancestor or data directory rejection. `TOOL_*`
identifies a selected executable or its parent, and `RUNTIME_*` a selected
Python runtime. None of them prints the
directory or account identity. Inspect the affected directory and
its ACL locally. Select private user storage beneath trusted
ancestors rather than relaxing permissions on shared storage.
The Windows bootstrap requires a regular copied `siteops.exe` whose bytes
match the selected environment's executable. It rejects file symlinks,
redirected directories, unrelated commands and changed launcher bytes
before running the command.

The `Azure-Samples/explore-iot-operations` Codespace may use Ubuntu 24.04,
but its base image can change. Check `/etc/os-release` and tool versions in
the actual session. The bootstrap preserves another uv installation and
uses a pinned executable when its selected version is not qualified.
Application and Python directories remain ordinary uv storage, including
explicit directory selections that pass admission. Group write access is
accepted only from your own user private group. Directories writable by
other users or shared groups are refused rather than having their
permissions changed automatically. Select protected storage after reviewing
the access needed by other applications.
Sign in to Azure explicitly when needed. Its local k3d cluster is not
connected to Azure Arc until you connect it separately with authorization.
For both hosted journeys, installing the CLI is only the first step: obtain
a workspace from an approved source and review a plan before deploying to
an existing cluster connected to Azure Arc.

The script verifies `siteops` inside its child shell and prints its
`Command directory:` on success.

On Windows, the bootstrap then adds that directory to your user PATH with
`uv tool update-shell`, unless the directory is already there. An existing
entry counts when every PowerShell release would find this installation's
`siteops.exe` through it, including another spelling of the folder, such as
other letter case or a trailing `\`, and a link to it. The bootstrap compares
Windows file IDs, so another spelling counts only when Windows reports the ID
of the file found through it. PowerShell ignores spaces before an entry and
searches no entry in quotes, so a quoted entry does not count. An entry with
spaces after it does not count either, because Windows PowerShell and
PowerShell 7.6 or earlier search no such entry. An entry also needs a drive
or a network share, because one such as `\Users\me\.local\bin` depends on the
current drive. The bootstrap never changes the machine PATH or the order of
other entries. Open a new terminal to use `siteops`, or add the directory to
the current terminal:

```powershell
$env:PATH = "<printed command directory>;" + $env:PATH
```

If another `siteops`, such as a pip installation or a `siteops.ps1` script,
would run first in a new terminal, the bootstrap names it in a warning,
unless Windows reports no file ID for that command or for this
installation. Windows searches the machine PATH entries before the user
entries, so a command in a machine entry runs first. In each folder,
PowerShell runs a `siteops.ps1` script before any other `siteops` file.
PowerShell 7.7 and later also search an entry with spaces after it, so the
warning covers a command that only those releases run first.
Remove that command with the tool that installed it. With
`-NoModifyPath`, or when the user PATH cannot be checked or updated, the
bootstrap prints the commands for this terminal and for new terminals
instead. A saved PATH that cannot be read never stops the installation.

uv saves the whole user PATH with expandable names, so the bootstrap leaves
it unchanged and says why when the saved PATH is plain text that contains
`%`, or when the command directory contains `%`. Saving either would turn
`%NAME%` text into the value of that variable. Add the directory yourself in
that case. The bootstrap also says so when uv finds the directory text
inside a longer entry, such as one in quotes, and saves nothing.

On Linux, if `siteops` is not on the parent shell's current PATH, add the
printed directory for this session:

```bash
export PATH="<printed command directory>:$PATH"
```

For new Linux terminals, run `uv tool update-shell`, then open a new
terminal. If `uv` is not on `PATH`, run the `uv` in the printed directory.

The printed directory can differ when a native manager location was
explicitly selected. Do not assume a fixed command directory.

## Before you start

Run as your ordinary user rather than as an administrator or with `sudo`, and
keep downloaded files in a private directory. The Linux bootstrap refuses to
run as root through `sudo`. A root shell without `sudo`, as in a container,
installs for root, and `sudo -u` with another ordinary user installs for that
user. On Windows an elevated terminal works, and the bootstrap says that
it is elevated. After consent, the bootstrap
provisions only uv and managed Python. Install `curl` and GitHub CLI first,
through your organization's approved channels when software installation is
centrally managed.

| Prerequisite | Requirement | Needed for |
|---|---|---|
| Platform | Windows x64, or x64 Linux based on glibc such as Ubuntu 24.04, Ubuntu 26.04 or Azure Cloud Shell | Bootstrap |
| Native manager | uv 0.12.20 from an approved channel. The bootstrap acquires a copy pinned by checksum when no qualified uv is on `PATH`. | Release wheel |
| Python | CPython managed by uv, without a system Python installation. A new installation uses 3.14.7, and uv downloads it when it is absent. The bootstrap keeps the runtime of an existing Site Ops installation when you rerun it or replace the installation. | Both routes, with no separate installation |
| Package feed | An approved index that serves the required runtime wheels. Configure it in uv. | Online release wheel |
| GitHub CLI | 2.95 or a later 2.x release | Bootstrap, and Site Ops verification of published workspace content. No login. |

Obtain these tools through your organization's managed software channel or their
official instructions:
[uv](https://docs.astral.sh/uv/getting-started/installation/),
[managed Python](https://docs.astral.sh/uv/guides/install-python/), and
[GitHub CLI](https://cli.github.com/).
The bootstrap preserves another uv installation and uses an admitted qualified
executable or a pinned tooling copy. The application and runtime remain in
normal uv storage. It does not borrow Azure CLI's interpreter or change global
Python aliases.

Installing the CLI does not authenticate to Azure or deploy resources. Review
workspace content separately, then select it with `--source SOURCE@RELEASE`,
an operator project or `-w`. Azure CLI, Bicep and kubectl requirements depend
on the operations you select, as described in
[Azure CLI and az login](#azure-cli-and-az-login).

### Azure CLI and az login

Site Ops currently makes every Azure call through Azure CLI (`az`), using the
account you signed in with `az login`. `siteops plan` and `siteops deploy`
check the tools the selected steps need and name any missing tool with its
fix. `siteops validate` and `siteops browse` need no Azure tools.

| What the selected steps do | What you need |
|---|---|
| Deployment steps, wait steps, and resource reads such as `inputs --read-resources` or resource ID answers to `plan` and `deploy` | [Azure CLI](https://aka.ms/installazurecli) 2.70.0 or newer. Bicep templates in local content compile with `az bicep build`. |
| `kubectl` steps on a cluster connected through Azure Arc | Azure CLI with the connectedk8s extension (`az extension add --name connectedk8s`), and kubectl. The cluster needs cluster connect enabled, and the account needs [Kubernetes permissions](ci-cd-setup.md#kubernetes-rbac-for-arc-proxy-operations). On first use, `az connectedk8s proxy` downloads its proxy binary. |

Any `az login` mode works: an interactive user, device code, a service
principal with a secret or certificate, a managed identity, or federated
credentials in CI as shown in [CI/CD setup](ci-cd-setup.md). Each Site's
subscription must be visible to that account. Run `az account list` to check
before deploying. Run `az upgrade` when `siteops plan` reports an older
Azure CLI. The connectedk8s and azure-iot-ops extensions require the same
minimum version.

## Install the release wheel

This is the ordinary path. It trusts the release channel you download from and
the package feed your environment is configured to use.

With uv available, use the exact release wheel on either platform. uv owns the
managed Python runtime and ordinary tool locations. Set an approved
`UV_DEFAULT_INDEX` for dependency downloads if your organization requires a
private feed. uv does not read pip's index configuration.

```powershell
uv tool install "https://github.com/Azure/digital-ops-scale-kit/releases/download/<tag>/siteops-<version>-py3-none-any.whl" `
  --python 3.14.7 --managed-python --no-build --system-certs
```

```bash
uv tool install "https://github.com/Azure/digital-ops-scale-kit/releases/download/<tag>/siteops-<version>-py3-none-any.whl" \
  --python 3.14.7 --managed-python --no-build --system-certs
```

Use the exact command printed in the release notes to avoid assembling the
tag and wheel filename yourself. `--no-build` requires built wheels rather
than executing downloaded source builds.

Runtime dependencies come from the package index your environment is already
configured to use. To name that index in the command instead, add
`--default-index <your approved index>`. An unreachable index fails the
installation. Use your own approved configuration rather than another
organization's index URL.

Native uv does not verify the publisher's detached attestation. Use the
verified bundle path when you require independent publisher authentication
and the producer's complete recorded dependency set. The standalone wheel's
proof remains available for independent inspection. The verified bootstrap
instead authenticates the ZIP containing that same wheel.

Replacing or repairing an online installation uses the same exact wheel
command with `--reinstall`. Confirm the result with `siteops --version`.
Review the [installation transitions](#select-another-build-repair-or-remove)
before switching between online and verified routes.

## Install the verified bundle

Use either bootstrap route above. Both authenticate `siteops-install.zip`
against its detached proof before extracting the installer helper. For
provenance before the first script runs, choose
[Verify the bootstrap script](#verify-the-bootstrap-script).
An environment with centrally provisioned tools uses that same route.

### Release assets

| Asset | Contents | Use it for |
|---|---|---|
| `siteops-<version>-py3-none-any.whl` | The Site Ops engine wheel | Ordinary installation from a release you already trust |
| `siteops-install.zip` | That identical wheel, pinned runtime dependency wheels, `pylock.toml`, `siteops-install.py`, the bundle inventory and license notices | Verified installation with a recorded dependency set and no package index |

Each asset has its own detached proof, `<asset>.attestation.jsonl`.
Releases with `siteops-bootstrap.sh` and `siteops-bootstrap.ps1` also provide
a proof for each script. Both bootstrap routes run the same platform
script and consume the authenticated archive.

Use the script and engine ZIP from the same release. The script verifies
archive provenance before extracting the helper to fresh protected storage.
The helper cannot select the publisher or authorize its own archive.

The ZIP contains the engine wheel, all recorded runtime dependency wheels,
`pylock.toml` and the shared installer helper. The helper checks the complete
payload before calling native uv with its `--offline`, `--no-index` and
`--no-build` options,
then checks the installed application bytes and runtime binding. A raw
`uv tool install --with-requirements pylock.toml` command is not a substitute
for those checks. Keep the producer's lock unchanged.

The bootstrap retains protected release files for repeat or repair requests.
It runs a fresh helper from the authenticated archive, not an unchecked
retained copy. You do not separately download the standalone wheel or its
proof for this route.

### Publisher and managed environment policy

The expected repository, source ref, source commit, signing workflow, caller
and runner class come from your approved release selection. Downloaded
metadata cannot choose them. The official scripts require the exact
`_siteops-distribution.yaml` signer and `release.yaml` caller at the selected
commit, with `self-hosted` provenance. This class does not identify a
particular runner pool. An explicitly selected CI preview uses its own
repository, source ref, commit and `ci.yaml` caller. It does not qualify as
an official release.

GitHub CLI verifies the signing chain and file digest. The bootstrap also
checks the source, signer, caller and runner fields before extraction.
`--bundle` reads the detached proof without a GitHub login. Refreshing the
trusted root can still use the network. Verification establishes origin and
integrity, not the absence of defects.

Application installation uses only admitted bundle wheels, but the bootstrap
is not a fully offline installer. Runtime or tool acquisition, release
downloads and trusted root refresh can require network access. A managed
environment must approve those channels and storage locations before use.
If its policy cannot permit them, stop and use an independently approved
managed distribution rather than bypassing verification.

## Restricted networks

You can install and run Site Ops where your network blocks GitHub. The
publisher is verified only on a connected machine. Inside your network, the
SHA-256 digest and source commit that you record there are what tie the
copied files to that verification, so compare them after every transfer.
Nothing checks the publisher again when you install from those copies or run
the imported workspace, so keep them where only approved people can change
them.

### On a connected machine

Install the release with the [verified bootstrap](#verify-the-bootstrap-script).
It checks `siteops-install.zip` against its publisher before it installs
anything, and keeps that ZIP in `<data>/install-downloads/<selection>/`, as
[installation storage](saved-data.md#installation-storage) describes.
Record the ZIP's SHA-256, for example with `sha256sum` or `Get-FileHash`.

Clone the content at the same release, and check that the printed commit
is the source commit in your reviewed release instructions. Record that
commit:

```bash
git clone --depth 1 --branch "<release>" https://github.com/Azure/digital-ops-scale-kit
git -C digital-ops-scale-kit rev-parse HEAD
```

Carry the ZIP and the repository into your network, for example by
importing the repository into Azure Repos. Keep the recorded digest and
commit with your review, apart from the copied files.

### Inside your network

These commands use a Linux shell and Python 3.10 or newer. Run this block
in the folder with the copied ZIP. It stops unless the ZIP matches the digest
you recorded, then installs the engine wheel from the ZIP into a new
environment, without a package index:

```bash
(
  set -euo pipefail
  echo "<zip-sha256>  siteops-install.zip" | sha256sum --check --strict
  python3 -m zipfile -e siteops-install.zip siteops-bundle
  python3 -m venv siteops-env
  siteops-env/bin/python -m pip install --no-index --find-links siteops-bundle/wheels \
    siteops-bundle/wheels/siteops-*-py3-none-any.whl
  siteops-env/bin/siteops --version
)
```

To use an internal feed instead, upload the wheels that the block extracts
to `siteops-bundle/wheels`, and install `siteops==<version>` from that feed.
`<version>` is the version in the engine wheel's name,
`siteops-<version>-py3-none-any.whl`. A content release can select an engine
from an earlier release, so do not assume it matches the content tag.

`plan` and `deploy` also need Azure CLI 2.70.0 or newer and Bicep. The
release verification does not cover them, so install them from channels
your organization approves, with `bicep` on `PATH` as in a
[manual installation](https://learn.microsoft.com/azure/azure-resource-manager/bicep/install#install-manually).
Azure CLI otherwise downloads Bicep on first use and checks for newer
releases, so tell it to use yours:

```bash
az config set bicep.use_binary_from_path=true bicep.check_version=false
```

In a pipeline, you can set the `AZURE_BICEP_USE_BINARY_FROM_PATH` and
`AZURE_BICEP_CHECK_VERSION` variables to the same values instead.

Check that the imported repository is a clean checkout of the commit you
recorded: in a clone of it, `git status --porcelain` prints nothing and
`git rev-parse HEAD` prints that commit. Then run its content as a local
workspace from the folder with `siteops-env`. `plan --describe` needs
neither Azure CLI nor Bicep, and `plan` compiles the templates with your
Bicep. These commands need no Azure sign in for the Sites in your workspace.

```bash
siteops-env/bin/siteops -w "<workspace>" validate aio-install
siteops-env/bin/siteops -w "<workspace>" plan aio-install --describe
siteops-env/bin/siteops -w "<workspace>" plan aio-install
```

These commands use a local workspace, which needs no approved source. A
project pinned to a published release and run with `--approved-source`
checks that source on every use, including `--offline-content` runs, and a
standard enrollment lasts 30 days. To renew it inside your network, follow
[Renew on a restricted network](projects.md#renew-on-a-restricted-network).

In Azure Pipelines, reference the imported repository as a `git` resource
and set `siteopsSource` on `siteops-validate.yaml` and `siteops-deploy.yaml`.
The agent then installs Site Ops with pip from its configured feed, instead
of running the bootstrap, which downloads from GitHub:

```yaml
resources:
  repositories:
    - repository: scalekit
      type: git
      name: <project>/<imported-repository>
      ref: refs/tags/<release>

stages:
  - template: /.pipelines/templates/siteops-validate.yaml@scalekit
    parameters:
      templateRepository: scalekit
      workspace: <workspace>
      manifest: <manifest>
      siteopsSource: siteops==<version>
```

[CI/CD setup](ci-cd-setup.md#reference-the-deployment-template-from-another-repository)
describes the other parameters. An agent that you host needs the template's
Python version in its
[tool cache](https://learn.microsoft.com/azure/devops/pipelines/tasks/reference/use-python-version-v0#how-can-i-configure-a-self-hosted-agent-to-use-this-task).

### Network access during deployment

AIO and Azure Arc need no GitHub access. Allow the endpoints in
[Azure IoT Operations endpoints](https://learn.microsoft.com/azure/iot-operations/deploy-iot-ops/overview-deploy#azure-iot-operations-endpoints),
which links the Azure Arc and Azure CLI lists it needs. For traffic inside
the cluster, see
[network policies for Azure IoT Operations](https://learn.microsoft.com/azure/iot-operations/manage-layered-network/howto-configure-network-policies).

The OPC UA samples, `opc-ua-solution` and `aio-with-opc-ua`, include their
simulator manifest, so they need no GitHub access while they deploy either.
The cluster pulls the simulator images from `mcr.microsoft.com`.

## Use the installed CLI

```text
siteops --version
siteops --help
```

The package and command report the exact artifact version. Versioned releases
use their declared source package version, and identified builds add a suffix,
for example `1.0.0b1+build.12345.1.gabcdef123456`. The engine version and Scale
Kit content version remain separate identities.

If the command is not found, the next step depends on how you installed:

- After the Windows bootstrap, open a new terminal. If the bootstrap printed
  manual steps instead, because you passed `-NoModifyPath` or it could not
  update your user PATH, follow those steps.
- After the Linux bootstrap, or a release wheel installation on Windows or
  Linux, run `uv tool update-shell` to add uv's command directory to `PATH`,
  then open a new terminal.

A successful installation message is not proof that `PATH` resolves to that
command: check `siteops --version` after any installation change.

Before using published content, enroll its source once. Run the same
command again to renew the 30 day enrollment:

```text
siteops source enroll official
```

[Approved sources](projects.md#use-an-approved-source) covers other
publishers and custom policies. Then continue with the
[direct guided deployment](guided-inputs.md), or use
`siteops -w <workspace>` with local content. The same
[Site configuration](site-configuration.md) and
[manifest model](manifest-reference.md) support retained projects and fleets.

## Select another build, repair, or remove

Select the intended release and its complete command before changing the
installation. Neither route follows `latest` automatically.

| Task | Command |
|---|---|
| Confirm a verified installation | Rerun the same release's bootstrap command. |
| Upgrade, downgrade or repair a verified installation | Add `--replace` to the final Bash script invocation or `-Replace` to the PowerShell invocation. |
| Upgrade, downgrade or repair an online installation | Rerun the exact wheel command with `--reinstall`. |
| Move an online uv installation to a verified one | Use the selected bootstrap with `--replace` or `-Replace`. |
| Move a verified installation to an online one | Review the different dependency and provenance guarantees, then use the exact wheel command with `--reinstall`. |
| Remove Site Ops | `uv tool uninstall siteops` |
| Renew the content source enrollment | `siteops source enroll official`, using the name you enrolled. Rerunning the bootstrap with `--enroll-source` or `-EnrollSource` also renews it. |

The bootstrap leaves a matching, validated installation unchanged.
Replacement uses native uv and the selected admitted runtime. It does not
edit uv's environment or metadata by hand. Keep tool maintenance and Python
runtime maintenance separate from application replacement.
A missing or inconsistent runtime binding requires inspection and native
`uv tool uninstall siteops` before a fresh installation. `--replace` and
`-Replace` repair the selected application, not an invalid runtime binding.

Installation behavior:

- A changed or truncated bundle payload is refused before native installation.
- An unrelated exposed command is preserved. Remove it with its owning manager
  only after inspection, then rerun the selected installation.
- If an older pipx installation owns `siteops`, use `pipx uninstall siteops`
  after inspection, then install the approved release with uv. Do not remove
  unrelated pipx tools or shared uv storage.
- Unknown Python startup files stop a verified replacement. Inspect the tool
  before using `uv tool uninstall siteops`, then reinstall from the approved
  release. Installation does not silently remove those files.
- Native `uv tool upgrade` and an online reinstall do not perform the
  bootstrap's publisher and payload checks. Use the verified bootstrap route
  for verified maintenance.
- Confirm `siteops --version` and command ownership after a reported failure.
- Interruption is not a transaction. Forced process termination, power loss, or
  storage failure is not a guaranteed rollback.

## Retained files and private diagnostics

| Platform | Bootstrap data root |
|---|---|
| Windows | `%LOCALAPPDATA%\siteops` |
| Linux | `$XDG_DATA_HOME/siteops`, or `~/.local/share/siteops` |

Keep retained bundles and their recorded wheel/lock paths intact. The bootstrap
rechecks retained state. Inspect a mismatch rather than overwriting the
directory. Rerun the approved bootstrap selection to acquire missing assets.

uv owns application environments, Python installations and command exposure.
The bootstrap honors admitted `UV_TOOL_DIR`, `UV_TOOL_BIN_DIR` and
`UV_PYTHON_INSTALL_DIR` locations. These may be shared with other uv tools.
Uninstalling Site Ops does not authorize deleting shared uv storage, runtimes,
tooling or approved sources. Diagnostics can contain local paths and
environment detail. Keep them private and review them before sharing.

## Usage data

Site Ops makes every Azure call through Azure CLI. For each Azure CLI
process it starts, Site Ops adds this value to `AZURE_HTTP_USER_AGENT`, and
Azure CLI appends it to the user agent of its Azure requests:

```text
siteops/<version> (ci=<github|ado|other|none>; manifest=<official Manifest name|other>)
```

| Value | Meaning |
|---|---|
| `siteops/<version>` | The Site Ops version that made the request. |
| `ci=github` | GitHub Actions runs the command. |
| `ci=ado` | Azure Pipelines runs the command. |
| `ci=other` | Another CI system runs the command, because `CI` holds a value other than `0`, `false`, `no` or `off`, or `TEAMCITY_VERSION` is set. |
| `ci=none` | No recognized CI marker is set. |
| `manifest=<name>` | You selected a Manifest or an official sample by its exact name, such as `aio-install` or `aio-with-opc-ua`, from a verified official Scale Kit release. |
| `manifest=other` | Site Ops reports `other` for everything else, including your own Manifests, other publishers' packages, local workspaces, `-w`, explicit paths and names outside `[a-z0-9][a-z0-9-]{0,62}`. |

Nothing else is added: no Site, resource or Manifest names from your
content, no parameter values, and no paths or identifiers. Site Ops makes no
extra calls for this data. It travels only with the Azure requests that the
command already makes. An existing `AZURE_HTTP_USER_AGENT` value is kept,
with the Site Ops value after it.

To turn this off, set `SITEOPS_TELEMETRY_OPTOUT` to `1`, `true` or `yes`.
Site Ops then adds nothing and leaves `AZURE_HTTP_USER_AGENT` unchanged.

```bash
export SITEOPS_TELEMETRY_OPTOUT=1
```

```powershell
$env:SITEOPS_TELEMETRY_OPTOUT = "1"
```

Azure CLI collects its own usage data separately, with its own setting. Turn
it off with `az config set core.collect_telemetry=no`, as
[Azure CLI configuration](https://learn.microsoft.com/cli/azure/azure-cli-configuration)
describes.

## Common problems

| Symptom | Action |
|---|---|
| Attestation verification fails | Stop before extracting or installing. Confirm the selected release, source commit, both files, and a trusted GitHub CLI installation. |
| GitHub CLI 2.95 or newer is required | Install GitHub CLI from https://cli.github.com or your approved channel, then retry. Some distribution packages are older than the qualified version. |
| The GitHub CLI executable must be protected from other users | Use a GitHub CLI installed in a location that only you or administrators can change, earlier in `PATH` than any shared shim. |
| No matching distribution during a release wheel installation | The configured feed does not serve a required runtime wheel for this interpreter. Use the verified bundle, which carries them. |
| `uv` is not found | Use the bootstrap, or provision the qualified uv through an approved channel. |
| The installed build is not the one you selected | Use the intended release's bootstrap with `--replace` or `-Replace`, then check command ownership and version. |
| `siteops` runs an unexpected program | Another command with that name is earlier in `PATH`. On Windows, the bootstrap names it in a warning that starts with `Warning: new terminals run`. Resolve the ownership of that command before retrying. |
| The Windows bootstrap refuses a retained uv executable or Python directory | Inspect the selected path, ACL and pinned bytes before retrying. It preserves another uv installation and will not overwrite an unrelated command. |
| The tool has unrecognized Python startup files | Inspect the environment before using native uninstall. Rerun the approved bootstrap after removing the tool with its manager. |
| A retained bundle fails validation | Preserve it for private inspection. Acquire the selected release again in an approved private location rather than editing the lock or wheels. |

## Supported platforms

Each Site Ops release qualifies the verified bundle and the release wheel on
Windows Server 2025 and Ubuntu 24.04 across CPython 3.10 through 3.14 before
publication. The Bash and PowerShell bootstraps run with CPython 3.14, the
runtime they install, on those hosts and on Ubuntu 26.04. The PowerShell
bootstrap also runs as a standard Windows user, which acquires its own uv and
Python without administrator rights. These checks use hosted runners, so they
do not cover interactive UAC prompts on a Windows desktop. PyPy, Python builds
with free threading, Linux distributions based on musl, macOS, and ARM are
outside the supported matrix.
