"""Exercise the native installation guide's command and path contracts."""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

from tests.shell_helpers import bash_path, run_script, write_executable
from tests.verification_helpers import verified_observation
from tests.yaml_documents import cached_safe_load

GUIDE = Path(__file__).resolve().parent.parent / "docs" / "install-siteops.md"
INSTALL_HEADING = "### 1. Install Site Ops and approve the official source\n"
CURL_FLAGS = [
    "-q", "--fail", "--silent", "--show-error", "--location", "--proto", "=https", "--proto-redir", "=https",
    "--tlsv1.2",
]


def test_root_quickstart_connects_install_to_aio_without_hiding_fleet_use():
    readme = (GUIDE.parent.parent / "README.md").read_text(encoding="utf-8")
    journey = readme.split("## Quick start\n", 1)[1].split("\n## Browse deployment choices", 1)[0]
    prose = " ".join(journey.split())
    for phrase in (
        "https://github.com/Azure/digital-ops-scale-kit/releases)",
        "replace `<release>` with that tag",
        "Run them from your home directory or another directory that only you can change.",
        "Linux x64, including Azure Cloud Shell and GitHub Codespaces",
        "Windows x64, Windows PowerShell",
        "**Already have uv**",
        "**Workspace content**",
        "A release that contains only content links to the engine release to install.",
        "docs/install-siteops.md#choose-an-installation-route",
        "To verify the script before it runs, or to pin a reviewed source commit",
        "https://github.com/cli/cli#installation",
        "Ubuntu 24.04's, are older",
        "only from a source you approve",
        "approves the `official` content source for 30 days",
        "can renew with `siteops source enroll official`",
        "signed by the publisher's release workflow from its main branch",
        "runs it before anything is authenticated",
        "locked because official releases are immutable",
        "pins the commit discovered from the verified engine provenance",
        "use the release notes command described in the [installation guide]",
        "does not sign you in",
        "asks before it changes anything",
        "--yes",
        "docs/guided-inputs.md#check-the-result",
        "docs/guided-inputs.md#enable-secret-sync-on-an-existing-instance",
        "enableSecretSync=true",
        "siteops --approved-source official project pin",
        "docs/targeting.md",
        "docs/getting-started.md",
    ):
        assert phrase in prose
    assert "releases/latest" not in journey
    # Provenance detail stays in the installation guide, outside the first reading path.
    assert "attestation" not in journey
    first = next(
        line for line in journey.splitlines()
        if line.startswith("siteops deploy aio-install --source")
    )
    assert shlex.split(first) == [
        "siteops", "deploy", "aio-install", "--source", "official@<release>",
        "--input", "cluster=<Arc-cluster-resource-ID>",
    ]
    assert journey.index(first) < journey.index("siteops --approved-source official project pin")
    assert (
        journey.index("Before you start, have:")
        < journey.index(INSTALL_HEADING)
        < journey.index("### 2. Deploy AIO")
        < journey.index(first)
        < journey.index("### 3. Scale out on the same model")
    )
    assert journey.index("#choose-an-installation-route") < journey.index(first)
    assert "plan aio-install -l name=plant-two,name=plant-three" in journey
    assert "siteops inputs aio-install --example" not in journey
    assert "--read-resources" not in journey
    install = journey.split(INSTALL_HEADING, 1)[1].split("\n### 2.", 1)[0]
    assert "| Your machine |" not in install
    assert "--source-commit" not in _block(install, "bash")
    assert "-SourceCommit" not in _block(install, "powershell")
    # Only the recommendation names a release. The commands stay the same between releases.
    for language in ("bash", "powershell"):
        assert not re.search(r"\bv[0-9]+\.[0-9]+", _block(install, language))
    recommended = re.search(
        r"This quickstart uses the recommended release, \[([^\]<>]+)\]"
        r"\(https://github\.com/Azure/digital-ops-scale-kit/releases/tag/([^)\s]+)\)",
        prose,
    )
    assert recommended and recommended[1] == recommended[2].replace("%2F", "/")
    # The README at the recommended tag links the guides that match that release.
    assert (
        f"(https://github.com/Azure/digital-ops-scale-kit/blob/{recommended[1]}/README.md#quick-start)" in prose
    )
    assert "**Install Site Ops** and **Workspace content**" in prose
    assert "**Already have uv** section, then run `siteops source enroll official`" in prose
    assert "--source-commit" not in install and "-SourceCommit" not in install
    assert "### 4." not in journey


def test_readme_bash_install_command_uses_the_real_optional_commit_interface():
    readme = (GUIDE.parent.parent / "README.md").read_text(encoding="utf-8")
    section = readme.split(INSTALL_HEADING, 1)[1].split("\n### 2.", 1)[0]
    lexer = shlex.shlex(_block(section, "bash").replace("\\\n", ""), posix=True, punctuation_chars=";&")
    lexer.whitespace_split = True
    tokens = list(lexer)
    separator = tokens.index("&&")
    commands = [tokens[:separator], tokens[separator + 1:]]
    assert commands == [
        ["curl", *CURL_FLAGS, "--output", "siteops-bootstrap.sh",
         "https://github.com/Azure/digital-ops-scale-kit/releases/download/<release>/siteops-bootstrap.sh"],
        ["bash", "siteops-bootstrap.sh", "--release", "<release>", "--enroll-source", "official"],
    ]
    source = (GUIDE.parent.parent / "scripts" / "bootstrap" / commands[1][1]).read_text(encoding="utf-8")
    options = source.split("while (($#)); do\n", 1)[1].split("\ndone\n", 1)[0]
    assert set(commands[1][2::2]) <= set(re.findall(r"--[a-z-]+", options))
    assert "if $commit_supplied; then\n" in source
    assert "discover_source_commit" in source


@pytest.mark.parametrize("download_exit", [0, 22])
def test_readme_bash_download_failure_never_executes_partial_script(tmp_path, download_exit):
    readme = (GUIDE.parent.parent / "README.md").read_text(encoding="utf-8")
    section = readme.split(INSTALL_HEADING, 1)[1].split("\n### 2.", 1)[0]
    (tmp_path / "bin").mkdir()
    write_executable(tmp_path / "bin" / "curl", """#!/usr/bin/env bash
[[ "$*" == "-q --fail --silent --show-error --location --proto =https --proto-redir =https --tlsv1.2 --output siteops-bootstrap.sh https://github.com/Azure/digital-ops-scale-kit/releases/download/v1.2.3/siteops-bootstrap.sh" ]] || exit 99
printf 'echo BOOTSTRAP_RAN\\n' > siteops-bootstrap.sh
exit "$TEST_DOWNLOAD_EXIT"
""")
    result = run_script(
        _block(section, "bash").replace("<release>", "v1.2.3"),
        tmp_path, {"TEST_DOWNLOAD_EXIT": str(download_exit)}, shell_options=(),
    )
    assert (result.returncode == 0) is (download_exit == 0)
    assert ("BOOTSTRAP_RAN" in result.stdout) is (download_exit == 0)


def test_readme_bash_install_command_pasted_unedited_fails_as_a_download(tmp_path):
    # Unquoted, `<release>` would be read as a shell redirection rather than a URL.
    readme = (GUIDE.parent.parent / "README.md").read_text(encoding="utf-8")
    section = readme.split(INSTALL_HEADING, 1)[1].split("\n### 2.", 1)[0]
    (tmp_path / "bin").mkdir()
    write_executable(tmp_path / "bin" / "curl", """#!/usr/bin/env bash
printf '%s\\n' "${@: -1}" > curl-url.txt
exit 22
""")
    result = run_script(_block(section, "bash"), tmp_path, {}, shell_options=())
    assert result.returncode == 22
    assert (tmp_path / "curl-url.txt").read_text(encoding="utf-8").strip() == (
        "https://github.com/Azure/digital-ops-scale-kit/releases/download/<release>/siteops-bootstrap.sh"
    )
    assert "No such file" not in result.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="The Windows README command uses native PowerShell 5.1.")
def test_readme_powershell_install_command_uses_local_file_and_real_options(tmp_path):
    readme = (GUIDE.parent.parent / "README.md").read_text(encoding="utf-8")
    section = readme.split(INSTALL_HEADING, 1)[1].split("\n### 2.", 1)[0]
    command = tmp_path / "readme.ps1"
    command.write_text(_block(section, "powershell"), encoding="utf-8")
    parser = r"""
$tokens=$null;$errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile($env:TEST_COMMAND,[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'The README command does not parse.'}
$commands=@($ast.FindAll({param($n) $n -is [Management.Automation.Language.CommandAst]},$true) |
    ForEach-Object { [pscustomobject]@{
        name=$_.GetCommandName()
        program=$_.CommandElements[0].Extent.Text
        operator=[string]$_.InvocationOperator
        text=$_.Extent.Text
        arguments=@($_.CommandElements | Select-Object -Skip 1 | ForEach-Object { $_.Extent.Text })
    } })
$script=[Management.Automation.Language.Parser]::ParseFile($env:TEST_BOOTSTRAP,[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'The bootstrap does not parse.'}
@{
    commands=$commands
    options=@($script.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
        $n.Name -eq 'Install-SiteOps'}, $false).Body.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath })
    guard=@($ast.FindAll({param($n) $n -is [Management.Automation.Language.IfStatementAst]},$true))[0].Clauses[0].Item1.Extent.Text
} | ConvertTo-Json -Depth 8 -Compress
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", parser],
        cwd=tmp_path, capture_output=True, text=True, timeout=20,
        env={**os.environ, "TEST_COMMAND": str(command),
             "TEST_BOOTSTRAP": str(GUIDE.parent.parent / "scripts" / "bootstrap" / "siteops-bootstrap.ps1")},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    parsed = json.loads(result.stdout)
    assert [item["name"] for item in parsed["commands"]] == [None, "powershell.exe"]
    # curl.exe comes from the Windows system directory, never from an earlier PATH entry.
    assert parsed["commands"][0]["program"] == '"$([Environment]::SystemDirectory)\\curl.exe"'
    assert parsed["commands"][0]["operator"] == "Ampersand"
    assert parsed["commands"][0]["arguments"] == [
        "-q", "--fail", "--silent", "--show-error", "--location", "--proto", "'=https'", "--proto-redir", "'=https'",
        "--tlsv1.2", "--output", "siteops-bootstrap.ps1",
        '"https://github.com/Azure/digital-ops-scale-kit/releases/download/<release>/siteops-bootstrap.ps1"',
    ]
    assert parsed["guard"] == "$LASTEXITCODE -eq 0"
    assert parsed["commands"][1]["arguments"] == [
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", r".\siteops-bootstrap.ps1", "-Release", '"<release>"',
        "-EnrollSource", "official",
    ]
    assert {"Release", "SourceCommit", "EnrollSource"} <= set(parsed["options"])


def test_workspace_guides_begin_with_the_installed_deployment_route():
    workspace = GUIDE.parent.parent / "workspaces" / "iot-operations"
    for path in (workspace / "README.md", workspace / "manifests" / "aio-install" / "README.md"):
        text = path.read_text(encoding="utf-8")
        commands = [line for line in text.splitlines() if line.startswith("siteops ")]
        assert shlex.split(commands[0]) == [
            "siteops", "deploy", "aio-install", "--source", "official@<release>",
            "--input", "cluster=<Arc-cluster-resource-ID>",
        ]
        assert "local checkout" in text
        assert any(" -w workspaces/iot-operations " in line for line in commands)


def test_quickstart_separates_release_installation_and_checkout_browsing():
    readme = (GUIDE.parent.parent / "README.md").read_text(encoding="utf-8")
    assert "not yet published" not in readme
    assert "siteops --approved-source official --project ./factory browse aio-install" in readme
    assert "require a local checkout" in readme
    assert "does not sign you in" in readme
    assert "can renew with `siteops source enroll official`." in " ".join(readme.split())
    assert "docs/install-siteops.md" in readme


def test_hosted_bootstrap_guidance_matches_host_behavior():
    guide = GUIDE.read_text(encoding="utf-8")
    bash = (GUIDE.parent.parent / "scripts/bootstrap/siteops-bootstrap.sh").read_text(
        encoding="utf-8",
    )
    powershell = (GUIDE.parent.parent / "scripts/bootstrap/siteops-bootstrap.ps1").read_text(
        encoding="utf-8",
    )
    for phrase in (
        "Azure Cloud Shell", "Ubuntu 26.04", "administrator rights and install no OS packages",
        "user private group", "Python managed by uv", "UV_PYTHON_INSTALL_MIRROR", "Codespace", "k3d",
        "connected to Azure Arc",
    ):
        assert phrase in guide
    for removed in ("--with-azure-cli", "-WithAzureCli", "managed Azure Linux 3"):
        assert removed not in guide
    for script in (bash, powershell):
        assert "Command directory:" in script
    assert "export PATH=" in guide and "$env:PATH" in guide


def test_project_source_renewal_and_saved_site_guide_are_executable():
    projects = (GUIDE.parent / "projects.md").read_text(encoding="utf-8")
    guided = (GUIDE.parent / "guided-inputs.md").read_text(encoding="utf-8")
    assert "```text\nsiteops source enroll official\n```" in projects
    assert "siteops source remove official" in projects
    assert "siteops source show official" in projects
    assert "30 days" in projects and "renewed-policy.json" in projects
    assert "source.profile-expired" in projects and "no automatic renewal" in projects
    assert "mkdir -p ./factory/sites" in guided
    assert "--input-file ./aio-inputs.yaml --read-resources --save-site" in guided
    assert "cluster: null" in guided
    assert "-l name=plant-two,name=plant-three" in guided
    assert guided.count("--input-file ./fleet-inputs.yaml") >= 2
    assert "existingVault" in guided
    assert "enableSecretSync: false" in guided
    assert "name=plant-one,name=plant-two" not in guided
    normalized = " ".join(guided.split())
    assert "separate fleet deployment" in normalized and "already runs AIO" in normalized


_TRUSTED_ROOT_LINE = '{"mediaType":"application/vnd.dev.sigstore.trustedroot+json;version=0.1"}\n'


def _restricted_renewal_section():
    guide = (GUIDE.parent / "projects.md").read_text(encoding="utf-8")
    return guide.split("\n### Renew on a restricted network\n", 1)[1].split("\n### ", 1)[0]


def _restricted_renewal_blocks():
    fetch, renew = re.findall(r"```bash\n(.*?)\n```", _restricted_renewal_section(), re.DOTALL)
    return fetch, renew


@pytest.mark.parametrize("gh", ["succeeds", "fails"])
def test_restricted_renewal_prints_a_trusted_root_digest_only_after_github_cli_succeeds(tmp_path, gh):
    fetch, _ = _restricted_renewal_blocks()
    (tmp_path / "bin").mkdir()
    write_executable(tmp_path / "bin" / "gh", (
        '#!/usr/bin/env bash\n[[ "$*" == "attestation trusted-root" ]] || exit 2\n'
        + (f"printf '%s' {shlex.quote(_TRUSTED_ROOT_LINE)}\n" if gh == "succeeds" else "exit 1\n")
    ))
    # A pasted block runs in a shell without errexit, so the block itself must stop.
    result = run_script(fetch, tmp_path, {}, shell_options=())
    if gh == "fails":
        assert result.returncode != 0
        assert not re.search(r"[0-9a-f]{64}", result.stdout)
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.split()[0] == hashlib.sha256(_TRUSTED_ROOT_LINE.encode()).hexdigest()


@pytest.mark.parametrize("digest", ["matching", "different", "unreplaced"])
def test_restricted_renewal_checks_the_digest_before_it_replaces_the_enrollment(tmp_path, digest):
    _, renew = _restricted_renewal_blocks()
    (tmp_path / "trusted-root.jsonl").write_bytes(_TRUSTED_ROOT_LINE.encode())
    recorded = {
        "matching": hashlib.sha256(_TRUSTED_ROOT_LINE.encode()).hexdigest(),
        "different": "0" * 64,
        "unreplaced": "<root-sha256>",
    }[digest]
    calls = tmp_path / "calls"
    (tmp_path / "bin").mkdir()
    write_executable(tmp_path / "bin" / "siteops", '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$CALLS"\n')
    result = run_script(
        renew.replace("<root-sha256>", recorded), tmp_path, {"CALLS": bash_path(calls)}, shell_options=(),
    )
    if digest != "matching":
        assert result.returncode != 0
        assert not calls.exists()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.read_text().splitlines() == [
        "source remove official",
        "--trust-policy policy.json --trusted-root trusted-root.jsonl source enroll official "
        "--source github:Azure/digital-ops-scale-kit",
    ]


def test_restricted_renewal_policy_is_the_standard_policy_with_two_placeholders():
    from siteops.source_profiles import OFFICIAL_SOURCE, standard_release_policy

    documented = json.loads(re.search(r"```json\n(.*?)\n```", _restricted_renewal_section(), re.DOTALL)[1])
    standard = json.loads(standard_release_policy(OFFICIAL_SOURCE.removeprefix("github:"), "0" * 64))
    assert (documented.pop("validUntil"), documented.pop("trustedRootSha256")) == ("<valid-until>", "<root-sha256>")
    del standard["validUntil"], standard["trustedRootSha256"]
    assert documented == standard


def test_guided_guide_selects_release_per_inline_site_then_configured_fleet():
    guided = (GUIDE.parent / "guided-inputs.md").read_text(encoding="utf-8")
    assert 'deploy aio-install --source "official@<release>" --input "cluster=<Arc-cluster-resource-ID>" --input enableSecretSync=true' in guided
    assert 'deploy secretsync --source "official@<release>" --input "instance=<AIO-instance-resource-ID>"' in guided
    assert "--input aioRelease=2608" in guided
    assert "--input aioRelease=2607" in guided
    assert "--input siteName=plant-2608" in guided
    assert "--input siteName=plant-2607" in guided
    assert 'deploy aio-install --source "official@<release>" --input siteName=plant-2608' in guided
    assert 'deploy aio-install --source "official@<release>" --input siteName=plant-2607' in guided
    assert "--input aioRelease=2608 --read-resources" not in guided
    assert "--input aioRelease=2607 --read-resources" not in guided
    assert "plan aio-install -l environment=dev" in guided
    assert "deploy aio-install -l environment=dev" in guided
    assert "every configured Site labeled `dev`" in guided
    assert "already runs AIO" in guided


def test_reference_distinguishes_required_inputs_from_resource_derivation():
    reference = (GUIDE.parent / "manifest-reference.md").read_text(encoding="utf-8")
    targeting = (GUIDE.parent / "targeting.md").read_text(encoding="utf-8")
    configuration = (GUIDE.parent / "site-configuration.md").read_text(encoding="utf-8")
    assert "unless `required: false`" in reference
    assert "`cluster: null`" in reference
    assert "SiteInputContract" in reference and "`siteops.inputs/` namespace" in reference
    assert "Unrelated sample wiring" in reference and "declared contract" in reference
    assert "already runs AIO" in targeting
    assert "checks Site identities before writing" in configuration


def test_release_guide_distinguishes_bootstrap_assets_from_older_engine_references():
    guide = (GUIDE.parent / "releasing.md").read_text(encoding="utf-8")
    reference = guide.split("### Release content against an existing engine", 1)[1].split(
        "### Include an engine build in a content prerelease", 1
    )[0]
    combined = guide.split("### Include an engine build in a content prerelease", 1)[1].split(
        "## Release fields and defaults", 1
    )[0]
    combined = " ".join(combined.split())
    assert "four asset" in reference and "bootstrap" in reference
    assert "siteops-bootstrap.sh" in combined
    assert "siteops-bootstrap.ps1" in combined
    assert "a separate detached proof for each" in combined


def test_https_bootstrap_guide_defers_to_the_generated_release_command():
    section = _section("### Bootstrap from HTTPS")
    prose = " ".join(section.split())
    assert "<approved-release-tag>" not in section
    assert _block(section, "bash").splitlines()[-1] == 'bash siteops-bootstrap.sh --release "<release>"'
    assert "Assemble an approved selection manually" not in GUIDE.read_text(encoding="utf-8")
    for phrase in (
        "`Install Site Ops` section",
        "checks the exact size and SHA-256",
        "do not run `gh auth login` or `az login`",
        "download public release assets anonymously",
        "execution policy only for the child process",
        "approved managed installation path",
    ):
        assert phrase in prose
    for phrase in (
        "40 lowercase hexadecimal", "existing verification again", "locked because official releases are immutable",
        "no signed tag field", "authenticated bundle metadata and wheel bytes",
        "preview verifies discovery and the pinned proof", "creates no Site Ops files",
        "refuses if the evidence is absent", "does not check the script's digest or publisher independently",
        "publication requirement, not a bootstrap check",
        "Normal installation without a commit always downloads the evidence from the release location into private staging",
        "Only the preview reads evidence beside the script", "refuses rather than downloading",
        "the release download location selects which signed reference is used, as for the engine route",
        "commit from a trusted channel", "Keep that commit rather than enabling discovery",
    ):
        assert phrase in prose
    assert "Hosted qualification" not in section and "live CI cell" not in section
    assert "Normal installation also accepts" not in section
    assert "locally staged evidence" not in section
    assert "Download fully before running. Never pipe a remote response into a shell." in prose


def test_short_guide_downloads_enforce_the_same_https_policy_as_release_notes():
    section = _section("### Bootstrap from HTTPS")
    bash = shlex.split(_block(section, "bash").replace("\\\n", "").split("&&", 1)[0])
    assert bash == [
        "curl", *CURL_FLAGS, "--output", "siteops-bootstrap.sh",
        "https://github.com/Azure/digital-ops-scale-kit/releases/download/<release>/siteops-bootstrap.sh",
    ]
    windows = _block(section, "powershell")
    assert '& "$([Environment]::SystemDirectory)\\curl.exe" -q --fail --silent --show-error --location' in windows
    assert "--proto '=https' --proto-redir '=https' --tlsv1.2 --output siteops-bootstrap.ps1" in windows
    content = _section("### Install the engine selected by a content release")
    assert "If you authenticated the script independently, keep the source commit" in " ".join(content.split())
    assert "locally staged reference" not in content
    assert "With an explicit commit, repeat installation" in " ".join(content.split())


def test_every_windows_example_runs_the_bootstrap_in_its_own_process():
    # A bootstrap run in the reader's session could change that session, so each example starts a new process.
    surfaces = [GUIDE, GUIDE.parent.parent / "README.md",
                GUIDE.parent.parent / "plugins" / "siteops" / "skills" / "install-siteops" / "SKILL.md"]
    invocations = []
    for surface in surfaces:
        for block in re.findall(r"```powershell\n(.*?)\n```", surface.read_text(encoding="utf-8"), re.DOTALL):
            invocations += [line for line in block.splitlines() if ".\\siteops-bootstrap.ps1" in line]
    assert len(invocations) >= 4
    for line in invocations:
        assert "powershell.exe -NoProfile -ExecutionPolicy Bypass -File " in line, line
    # A personal curl configuration file must not change any documented download, so -q comes first.
    downloads = [
        (surface.name, first)
        for surface in surfaces
        for block in re.findall(r"```[^\n]*\n(.*?)\n```", surface.read_text(encoding="utf-8"), re.DOTALL)
        for first in re.findall(r'\bcurl(?:\.exe)?"?\s+(\S+)', block)
    ]
    assert len(downloads) >= 6
    assert all(first == "-q" for _, first in downloads), downloads
    for surface in surfaces:
        # An earlier PATH entry must not replace a Windows system tool.
        for block in re.findall(r"```powershell\n(.*?)\n```", surface.read_text(encoding="utf-8"), re.DOTALL):
            for line in block.splitlines():
                for tool in re.findall(r"(\S*)\b(?:curl\.exe|icacls(?:\.exe)?)\b", line):
                    assert tool.endswith(("SystemDirectory)\\", "$system\\")), line


def test_aio_migration_distinguishes_the_b6_pin_from_the_optional_2608_release():
    migration = (GUIDE.parent / "migrating.md").read_text(encoding="utf-8")
    section = migration.split("### Default AIO release 2609\n", 1)[1].split("\n### ", 1)[0]
    prose = " ".join(section.split())
    assert re.findall(r'aioRelease: "(\d+)"', section) == ["2609", "2607", "2608"]
    assert "To keep AIO release 2607, the v1.0.0b6 default, pin it on the Site" in prose
    assert 'Pin `properties.aioRelease: "2608"` to select that AIO release instead' in prose
    # Only the 2608 and 2609 release files of v1.0.0b7 supply the connector, not every release after 2607.
    assert "AIO releases 2608 and 2609 add the OPC UA connector template" in prose
    assert "`Disabled`" in section and "`connectors`" in section
    assert "not installation again" in prose


def test_preview_migration_describes_rejections_not_aliases():
    migration = (GUIDE.parent / "migrating.md").read_text(encoding="utf-8")
    for old, replacement in (
        ("`validate <manifest> --plan`", "`plan <manifest> --describe`"),
        ("`deploy <manifest> --dry-run`", "`plan <manifest>`"),
    ):
        assert old in migration and replacement in migration
    assert "unrecognized arguments" in migration
    assert "Noninteractive deployment" in migration
    packages = (GUIDE.parent / "workspace-packages.md").read_text(encoding="utf-8")
    assert "`uv tool install <wheel-url>`" in packages
    assert "[installation guide](install-siteops.md)" in packages


def _section(heading: str) -> str:
    text = GUIDE.read_text(encoding="utf-8")
    section = text.split(heading + "\n", 1)[1]
    return re.split(r"\n#{1,3} ", section, maxsplit=1)[0]


def _block(section: str, language: str) -> str:
    return re.search(rf"```{language}\n(.*?)\n```", section, re.DOTALL).group(1)


def test_pasted_bootstrap_blocks_stop_before_execution_after_a_failure():
    section = _section("### Verify the bootstrap script")
    windows = _block(section, "powershell")
    assert windows.lstrip().startswith('& {\n')
    assert '$ErrorActionPreference = "Stop"' in windows
    assert windows.index('$ErrorActionPreference = "Stop"') < windows.index('curl.exe')
    assert windows.rstrip().endswith('}')
    bash = _block(section, "bash")
    assert bash.lstrip().startswith('(\n')
    assert 'set -euo pipefail' in bash
    assert bash.index('set -euo pipefail') < bash.index('curl ')
    assert bash.rstrip().endswith(')')


def test_bootstrap_bash_examples_parse_without_executing_external_tools(tmp_path):
    section = _section("### Verify the bootstrap script")
    body = _block(section, "bash")
    script = tmp_path / "example.sh"
    script.write_text(body, encoding="utf-8", newline="\n")
    bash = shutil.which("bash")
    if sys.platform == "win32":
        from tests.shell_helpers import required_bash

        bash = str(required_bash())
    result = subprocess.run(
        [bash, "-n", bash_path(script)], capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "--source-commit" in body and "--release" in body
    assert "--tlsv1.2" in body


def test_bootstrap_windows_examples_parse(tmp_path):
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    if powershell is None:
        pytest.skip("PowerShell is unavailable.")
    body = _block(_section("### Verify the bootstrap script"), "powershell")
    example = tmp_path / "example.ps1"
    example.write_text(body, encoding="utf-8")
    parser = (
        "$tokens=$null;$errors=$null;"
        "[System.Management.Automation.Language.Parser]::ParseFile($env:TEST_SCRIPT,"
        "[ref]$tokens,[ref]$errors)|Out-Null;"
        "if($errors.Count){$errors|ForEach-Object{Write-Error $_};exit 1}"
    )
    result = subprocess.run(
        [powershell, "-NoProfile", "-Command", parser],
        capture_output=True, text=True, timeout=20,
        env={**os.environ, "TEST_SCRIPT": str(example)},
    )
    assert result.returncode == 0, result.stderr
    assert "--tlsv1.2" in body


@pytest.mark.parametrize("verified", [False, True])
def test_verified_bootstrap_guide_runs_script_only_after_matching_proof(tmp_path, verified):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_executable(bin_dir / "curl", """#!/usr/bin/env bash
while (($#)); do
  if [[ "$1" == "--output" ]]; then output="$2"; shift 2; else shift; fi
done
printf 'echo SCRIPT_RAN\\n' > "$output"
""")
    write_executable(bin_dir / "gh", """#!/usr/bin/env bash
[[ "$1 $2" == "attestation verify" ]] || exit 99
printf '%s\\n' "$@" > "$TEST_GH_ARGUMENTS"
printf '%s\\n' "$TEST_VERIFIED"
""")
    log = tmp_path / "gh-arguments.txt"
    result = run_script(
        _block(_section("### Verify the bootstrap script"), "bash"),
        tmp_path, {
            "TEST_GH_ARGUMENTS": bash_path(log),
            "TEST_VERIFIED": "true" if verified else "false",
        },
    )
    assert (result.returncode == 0) is verified
    assert ("SCRIPT_RAN" in result.stdout) is verified
    assert "--cert-identity" in log.read_text(encoding="utf-8")
    assert "--source-digest" in log.read_text(encoding="utf-8")
    assert "--signer-digest" in log.read_text(encoding="utf-8")
    assert "--bundle" in log.read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell 5.1 is available on Windows.")
@pytest.mark.parametrize(("verified", "install_exit"), [(False, 0), (True, 0), (True, 7)])
def test_windows_bootstrap_guide_stops_on_proof_or_installation_failure(
    tmp_path, verified, install_exit,
):
    observation = verified_observation(
        "Azure/digital-ops-scale-kit", "c" * 40, "refs/heads/main",
        ".github/workflows/_siteops-distribution.yaml", ".github/workflows/release.yaml",
    )
    if not verified:
        observation["verificationResult"]["signature"]["certificate"]["runnerEnvironment"] = "PRIVATE_WRONG"
    result = _run_windows_verified_guide(tmp_path, observation, install_exit)
    assert (result.returncode == 0) is (verified and install_exit == 0), result.stdout + result.stderr
    assert ("SCRIPT_RAN" in result.stdout) is verified
    assert "PRIVATE_WRONG" not in result.stdout + result.stderr


def _run_windows_verified_guide(tmp_path, observation, install_exit=0):
    body = _block(_section("### Verify the bootstrap script"), "powershell").replace(
        "<approved-release-tag>", "siteops/v1.0.0b1",
    ).replace("<full-source-commit>", "c" * 40)
    evidence = tmp_path / "observation.json"
    evidence.write_text(json.dumps([observation]), encoding="utf-8")
    system = tmp_path / "system32"
    system.mkdir()
    (system / "icacls.exe.ps1").write_text("$global:LASTEXITCODE = 0\n", encoding="utf-8")
    (system / "curl.exe.ps1").write_text(
        "$target = $args[[array]::IndexOf($args, '--output') + 1]\n"
        "Set-Content -LiteralPath $target -Value 'test bytes'\n"
        "$global:LASTEXITCODE = 0\n",
        encoding="utf-8",
    )
    selection = "$system = [Environment]::SystemDirectory\n"
    assert body.count(selection) == 1
    body = body.replace(selection, "$system = $env:TEST_SYSTEM\n")
    script = tmp_path / "verified-example.ps1"
    script.write_text(
        """function icacls { throw 'Unexpected PATH lookup.' }
function curl.exe { throw 'Unexpected PATH lookup.' }
function gh.exe {
    Get-Content -LiteralPath $env:TEST_EVIDENCE -Raw
    $global:LASTEXITCODE = 0
}
function powershell.exe { 'SCRIPT_RAN'; $global:LASTEXITCODE = [int]$env:TEST_INSTALL_EXIT }
""" + body, encoding="utf-8",
    )
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        env={
            **os.environ, "TEMP": str(tmp_path), "TEST_EVIDENCE": str(evidence),
            "TEST_INSTALL_EXIT": str(install_exit), "TEST_SYSTEM": str(system),
        },
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="The guide uses native PowerShell 5.1 JSON comparisons.")
@pytest.mark.parametrize("suffix", ["", "\u0000", "\u00ad", "\u200b"], ids=["exact", "nul", "soft-hyphen", "zero-width"])
@pytest.mark.parametrize("field", ["sourceRepositoryURI", "mediaType"])
def test_windows_verified_guide_refuses_ignorable_json_characters(tmp_path, suffix, field):
    item = verified_observation(
        "Azure/digital-ops-scale-kit", "c" * 40, "refs/heads/main",
        ".github/workflows/_siteops-distribution.yaml", ".github/workflows/release.yaml",
    )
    target = item["verificationResult"] if field == "mediaType" else item["verificationResult"]["signature"]["certificate"]
    target[field] += suffix
    result = _run_windows_verified_guide(tmp_path, item)
    assert (result.returncode == 0) is (suffix == ""), result.stdout + result.stderr
    assert ("SCRIPT_RAN" in result.stdout) is (suffix == "")


def test_windows_guide_requires_copied_launcher_and_preserves_pipx_migration():
    guide = GUIDE.read_text(encoding="utf-8")
    assert "regular copied `siteops.exe`" in guide
    assert "rejects file symlinks" in guide
    assert "`pipx uninstall siteops`" in guide
    assert "pipx install siteops" not in guide


# Each placeholder in the restricted networks commands, and the CI variable that replaces it.
RESTRICTED_PLACEHOLDERS = {
    "<zip-sha256>": "$SITEOPS_ZIP_SHA256",
    "<workspace>": "$SITEOPS_WORKSPACE",
}
RESTRICTED_HOSTS = {
    "github.com", "api.github.com", "codeload.github.com", "objects.githubusercontent.com",
    "release-assets.githubusercontent.com", "raw.githubusercontent.com", "cli.github.com",
}


def _restricted_job():
    ci = GUIDE.parent.parent / ".github" / "workflows" / "ci.yaml"
    return cached_safe_load(ci.read_text(encoding="utf-8"))["jobs"]["restricted-network"]


def _restricted_step(name):
    return next(step for step in _restricted_job()["steps"] if step["name"] == name)


def _documented_restricted_blocks():
    guide = GUIDE.read_text(encoding="utf-8")
    section = guide.split("\n## Restricted networks\n", 1)[1].split("\n## ", 1)[0]
    inside = section.split("\n### Inside your network\n", 1)[1].split("\n### ", 1)[0]
    return re.findall(r"```bash\n(.*?)\n```", inside, re.DOTALL)


def test_restricted_network_job_runs_the_documented_commands():
    documented = "\n".join(_documented_restricted_blocks())
    assert set(re.findall(r"<[a-z0-9-]+>", documented)) == set(RESTRICTED_PLACEHOLDERS)
    for placeholder, variable in RESTRICTED_PLACEHOLDERS.items():
        documented = documented.replace(placeholder, variable)
    assert _restricted_step("Install and run the documented commands")["run"].splitlines() == (
        documented.splitlines()
    )
    staging = _restricted_step("Stage a substitute ZIP, workspace and Bicep")["run"]
    for variable in RESTRICTED_PLACEHOLDERS.values():
        assert f'echo "{variable[1:]}=' in staging


@pytest.mark.parametrize("digest", ["matching", "different"])
def test_restricted_network_install_stops_before_extraction_when_the_digest_differs(tmp_path, digest):
    block = next(block for block in _documented_restricted_blocks() if "sha256sum" in block)
    archive = tmp_path / "siteops-install.zip"
    archive.write_bytes(b"verified bundle bytes")
    recorded = hashlib.sha256(archive.read_bytes()).hexdigest() if digest == "matching" else "0" * 64
    calls = tmp_path / "calls"
    (tmp_path / "bin").mkdir()
    (tmp_path / "fakes").mkdir()
    recorder = '#!/usr/bin/env bash\nprintf "%s %s\\n" "{name}" "$*" >> "$CALLS"\n'
    write_executable(tmp_path / "fakes" / "python", recorder.format(name="env-python"))
    write_executable(tmp_path / "fakes" / "siteops", recorder.format(name="env-siteops"))
    write_executable(tmp_path / "bin" / "python3", recorder.format(name="python3") + (
        'if [[ "$1 $2 $3" == "-m zipfile -e" ]]; then mkdir -p "$5/wheels"; fi\n'
        'if [[ "$1 $2" == "-m venv" ]]; then mkdir -p "$3/bin" && cp "$FAKES/python" "$FAKES/siteops" "$3/bin/"; fi\n'
    ))
    # A pasted block runs in a shell without errexit, so the block itself must stop.
    result = run_script(
        block.replace("<zip-sha256>", recorded), tmp_path,
        {"CALLS": bash_path(calls), "FAKES": bash_path(tmp_path / "fakes")}, shell_options=(),
    )
    if digest == "different":
        assert result.returncode != 0
        assert not calls.exists() and not (tmp_path / "siteops-bundle").exists()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert [line.split(" ", 1)[0] for line in calls.read_text().splitlines()] == [
        "python3", "python3", "env-python", "env-siteops",
    ]


def test_restricted_network_job_blocks_the_selected_hosts_before_the_documented_commands():
    job = _restricted_job()
    assert job["permissions"] == {"contents": "read"}
    assert set(job["env"]["BLOCKED_HOSTS"].split()) == RESTRICTED_HOSTS
    names = [step["name"] for step in job["steps"]]
    block = names.index("Block the selected GitHub hosts")
    assert block < names.index("Check the block") < names.index("Install and run the documented commands")
    # The runner downloads actions from GitHub, so every step after the block runs a script.
    assert all("uses" not in step for step in job["steps"][block:])
    assert job["steps"][-1]["if"] == "always()"


@pytest.mark.parametrize("leak", ["none", "resolves", "unresolved", "connects"])
def test_restricted_network_block_proof_fails_while_a_host_is_reachable(tmp_path, leak):
    (tmp_path / "bin").mkdir()
    write_executable(tmp_path / "bin" / "getent", """#!/usr/bin/env bash
case "$LEAK:$2" in
  resolves:api.github.com) echo "140.82.112.6 STREAM $2" ;;
  unresolved:api.github.com) exit 2 ;;
  *) printf '0.0.0.0 STREAM %s\\n:: STREAM %s\\n' "$2" "$2" ;;
esac
""")
    write_executable(tmp_path / "bin" / "curl", '#!/usr/bin/env bash\n[[ "$LEAK" == connects ]] || exit 7\n')
    result = run_script(
        _restricted_step("Check the block")["run"], tmp_path,
        {"BLOCKED_HOSTS": _restricted_job()["env"]["BLOCKED_HOSTS"], "LEAK": leak},
    )
    assert (result.returncode == 0) is (leak == "none"), result.stdout + result.stderr
    assert ("::error::" in result.stdout) is (leak != "none")


def _candidate_blocks():
    guide = (GUIDE.parent / "releasing.md").read_text(encoding="utf-8")
    section = guide.split("### Install a candidate in Cloud Shell or a Codespace\n", 1)[1].split("\n## ", 1)[0]
    blocks = [textwrap.dedent(block) for block in re.findall(r"```bash\n(.*?)\n *```", section, re.DOTALL)]
    return section, blocks


CANDIDATES = {
    "release": ("v1.0.0b8", "a" * 40, "Azure/digital-ops-scale-kit", "refs/heads/main", "release.yaml"),
    "preview": ("siteops/v0.0.0-ci", "b" * 40, "example/fork", "refs/heads/feature", "ci.yaml"),
}
CANDIDATE_SCRIPT = GUIDE.parent.parent / "scripts" / "install-release-candidate.sh"
CANDIDATE_LOCATIONS = ("XDG_DATA_HOME", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "UV_PYTHON_INSTALL_DIR")
_LINUX_ONLY = pytest.mark.skipif(sys.platform != "linux", reason="The candidate script admits POSIX storage on Linux.")


def _inherited_locations(home):
    """Inherited uv and XDG locations that must not move any part of the trial."""
    return {
        name: f"{home}/elsewhere/{name}"
        for name in ("XDG_DATA_HOME", "XDG_BIN_HOME", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "UV_PYTHON_INSTALL_DIR")
    }


def _trial_locations(home):
    trial = f"{home}/siteops-candidate"
    return {
        "XDG_DATA_HOME": f"{trial}/share", "UV_TOOL_DIR": f"{trial}/uv/tools",
        "UV_TOOL_BIN_DIR": f"{trial}/bin", "UV_PYTHON_INSTALL_DIR": f"{trial}/uv/python",
    }


def _candidate_cache(root, values):
    release, commit, repository, ref, caller = values
    key = hashlib.sha256(("\0".join((repository, release, commit, ref, caller)) + "\0").encode()).hexdigest()
    return root / "siteops-candidate" / "share" / "siteops" / "install-downloads" / key


def _assert_bootstrap_admits(tmp_path, cache, locations):
    """Run the bootstrap's own admission checks on the prepared trial."""
    if sys.platform != "linux":
        return
    script = (GUIDE.parent.parent / "scripts" / "bootstrap" / "siteops-bootstrap.sh").read_text(encoding="utf-8")
    functions = "\n".join(
        re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", script).group()
        for name in ("detect_private_group", "writers_trusted", "trusted_parent", "admit_directory", "admit_file")
    )
    check = run_script(
        'uid="$(id -u)"\n' + functions + '\ndetect_private_group\n'
        'admit_directory "$CACHE" private existing\n'
        'admit_file "$CACHE/siteops-install.zip" private\n'
        'for name in UV_TOOL_DIR UV_TOOL_BIN_DIR UV_PYTHON_INSTALL_DIR; do\n'
        '  admit_directory "${!name}" shared && [[ "$admitted" == "${!name}" && -d "$admitted" ]]\n'
        'done\n',
        tmp_path, {"CACHE": str(cache), **{name: locations[name] for name in CANDIDATE_LOCATIONS[1:]}},
    )
    assert check.returncode == 0, check.stdout + check.stderr
    for name in CANDIDATE_LOCATIONS[1:]:
        assert Path(locations[name]).stat().st_mode & 0o077 == 0


def test_documented_candidate_route_runs_only_the_installation_script():
    section, blocks = _candidate_blocks()
    unpack, clone, helper, plan = blocks
    prose = " ".join(section.split())
    assert "Rechecking the retained release without downloading its assets." in prose
    assert "`siteops-bootstrap.sh` is the file at the candidate commit in `candidate-source`" in prose
    assert "`$HOME/siteops-candidate/bin`" in prose
    # The script is the one route, so no step writes to the trial or its cache directly.
    assert "\n#### " not in section
    assert not [token for block in blocks for token in ("mkdir -p", "cp ", "umask", "export ") if token in block]
    first, *_, settings = unpack.splitlines()
    assert first == "mkdir candidate && unzip -q release-payload-*.zip -d candidate"
    assert shlex.split(settings) == [
        "repository=Azure/digital-ops-scale-kit", "ref=refs/heads/main", "caller=release.yaml",
    ]
    # The clone is next to the payload, and its checkout runs only after a successful clone.
    assert shlex.split(clone) == [
        "git", "clone", "--quiet", "https://github.com/$repository", "candidate-source", "&&",
        "git", "-C", "candidate-source", "checkout", "--quiet", "$commit",
    ]
    command = shlex.split(helper.replace("\\\n", " "))
    assert command[:2] == ["bash", "candidate-source/scripts/install-release-candidate.sh"]
    assert dict(zip(command[2::2], command[3::2])) == {
        "--payload": "candidate", "--release": "$release", "--source-commit": "$commit",
        "--repository": "$repository", "--source-ref": "$ref", "--caller": "$caller",
    }
    assert plan.startswith("siteops -w candidate-source/workspaces/iot-operations plan ")


def _documented_candidate_steps(tmp_path, commit):
    """Run the documented unpack, clone and install steps against a local copy of the repository."""
    _, blocks = _candidate_blocks()
    unpack, clone, helper, _ = blocks
    unpack = unpack.replace("'<candidate-tag>'", CANDIDATES["release"][0]).replace(
        "'<candidate-source-commit>'", commit,
    )
    (tmp_path / "bin").mkdir(exist_ok=True)
    write_executable(
        tmp_path / "bin" / "unzip",
        '#!/usr/bin/env bash\n[[ "$1" == -q && "$3" == -d ]] || exit 2\nexec "$TEST_PYTHON" -m zipfile -e "$2" "$4"\n',
    )
    home = tmp_path / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    return run_script("\n".join((unpack, clone, helper)), tmp_path, {
        **_inherited_locations(bash_path(home)), "HOME": bash_path(home), "TEST_PYTHON": sys.executable,
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{bash_path(tmp_path / 'remote')}/.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/",
    })


@_LINUX_ONLY
@pytest.mark.parametrize("case", ["installed", "unknown-commit", "unknown-repository"])
def test_documented_candidate_steps_clone_next_to_the_payload(tmp_path, case):
    _, commit = _candidate_source(tmp_path / "remote" / "Azure", "digital-ops-scale-kit")
    if case == "unknown-repository":
        shutil.rmtree(tmp_path / "remote" / "Azure" / "digital-ops-scale-kit")
    payload = {
        "siteops-install.zip": b"engine bundle bytes",
        "siteops-install.zip.attestation.jsonl": b'{"proof":true}\n',
        "siteops-bootstrap.sh": _RECORDING_BOOTSTRAP.encode("utf-8"),
    }
    with zipfile.ZipFile(tmp_path / "release-payload-1-1.zip", "w") as archive:
        for name, data in payload.items():
            archive.writestr(name, data)
    result = _documented_candidate_steps(tmp_path, "c" * 40 if case == "unknown-commit" else commit)
    home = tmp_path / "home"
    if case != "installed":
        assert result.returncode != 0, result.stdout + result.stderr
        assert not (home / "bootstrap-call").exists()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "candidate-source" / ".git").is_dir()
    assert sorted(path.name for path in (tmp_path / "candidate").iterdir()) == sorted(payload)
    assert (home / "bootstrap-call").read_text(encoding="utf-8").startswith(f"--release\n{CANDIDATES['release'][0]}\n")
    cache = _candidate_cache(home, (CANDIDATES["release"][0], commit, *CANDIDATES["release"][2:]))
    assert sorted(path.name for path in cache.iterdir()) == ["siteops-install.zip", "siteops-install.zip.attestation.jsonl"]


_RECORDING_BOOTSTRAP = """#!/usr/bin/env bash
set -euo pipefail
{ printf '%s\\n' "$@"; printf 'env %s\\n' "$XDG_DATA_HOME" "$UV_TOOL_DIR" "$UV_TOOL_BIN_DIR" "$UV_PYTHON_INSTALL_DIR"
  printf 'umask %s\\n' "$(umask)"; } > "$HOME/bootstrap-call"
exit "${BOOTSTRAP_EXIT:-0}"
"""


def _candidate_payload(tmp_path, bootstrap=_RECORDING_BOOTSTRAP):
    payload = tmp_path / "candidate"
    payload.mkdir()
    (payload / "siteops-install.zip").write_bytes(b"engine bundle bytes")
    (payload / "siteops-install.zip.attestation.jsonl").write_bytes(b'{"proof":true}\n')
    write_executable(payload / "siteops-bootstrap.sh", bootstrap)
    return payload


_CANDIDATE_GIT = [
    "git",
    "-c",
    "core.autocrlf=false",
    "-c",
    "user.name=Candidate",
    "-c",
    "user.email=candidate@example.test",
]


def _candidate_source(tmp_path, name="candidate-source"):
    """Commit the helper and the recording bootstrap, as the candidate clone holds them."""
    source = tmp_path / name
    (source / "scripts" / "bootstrap").mkdir(parents=True)
    shutil.copyfile(CANDIDATE_SCRIPT, source / "scripts" / CANDIDATE_SCRIPT.name)
    write_executable(source / "scripts" / "bootstrap" / "siteops-bootstrap.sh", _RECORDING_BOOTSTRAP)
    git = _CANDIDATE_GIT
    for command in (["init", "--quiet"], ["add", "--all"], ["commit", "--quiet", "--message", "Candidate"]):
        subprocess.run([*git, *command], cwd=source, check=True, capture_output=True)
    commit = subprocess.run(
        [*git, "rev-parse", "HEAD"], cwd=source, check=True, capture_output=True, text=True,
    ).stdout.strip()
    return source / "scripts" / CANDIDATE_SCRIPT.name, commit


def _run_candidate_script(tmp_path, *arguments, home=None, script=CANDIDATE_SCRIPT, **exports):
    home = bash_path(home or tmp_path, preserve_symlinks=True)
    command = " ".join(shlex.quote(value) for value in ("bash", bash_path(script), *arguments))
    return run_script(command, tmp_path, {**_inherited_locations(home), "HOME": home, **exports})


def _private_directories(root, path):
    """Create each missing directory below root with only owner access."""
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if not current.exists():
            current.mkdir(mode=0o700)
            current.chmod(0o700)
    return path


@_LINUX_ONLY
@pytest.mark.parametrize("candidate,home_mode", [("release", None), ("preview", None), ("release", 0o755)])
def test_candidate_script_preloads_the_selection_and_runs_the_payload_bootstrap(tmp_path, candidate, home_mode):
    payload = _candidate_payload(tmp_path)
    script, commit = _candidate_source(tmp_path)
    release, _, repository, ref, caller = CANDIDATES[candidate]
    values = (release, commit, repository, ref, caller)
    arguments = ["--payload", "candidate", "--release", release, "--source-commit", commit]
    if candidate == "preview":
        arguments += ["--repository", repository, "--source-ref", ref, "--caller", caller]
    home = tmp_path
    if home_mode is not None:
        # An ordinary home that other users can read but not change.
        home = tmp_path / "home"
        home.mkdir()
        home.chmod(home_mode)
    result = _run_candidate_script(tmp_path, *arguments, home=home, script=script)
    assert result.returncode == 0, result.stdout + result.stderr
    cache = _candidate_cache(home, values)
    assert f"Candidate files are in {bash_path(cache)}." in result.stdout
    assert {path.name: path.read_bytes() for path in cache.iterdir()} == {
        name: (payload / name).read_bytes() for name in ("siteops-install.zip", "siteops-install.zip.attestation.jsonl")
    }
    for path in (home / "siteops-candidate", *cache.parents[:3], cache, *cache.iterdir()):
        assert path.stat().st_mode & 0o077 == 0, path
    locations = _trial_locations(bash_path(home))
    call = (home / "bootstrap-call").read_text(encoding="utf-8").splitlines()
    assert call == [
        "--release", release, "--source-commit", commit, "--repository", repository,
        "--source-ref", ref, "--caller", caller,
        *(f"env {locations[name]}" for name in CANDIDATE_LOCATIONS), "umask 0077",
    ]
    (home / "bootstrap-call").unlink()
    repeated = _run_candidate_script(
        tmp_path, *arguments, "--replace", home=home, script=script, BOOTSTRAP_EXIT="9",
    )
    assert repeated.returncode == 9, repeated.stdout + repeated.stderr
    assert (home / "bootstrap-call").read_text(encoding="utf-8").splitlines()[:11] == [*call[:10], "--replace"]
    _assert_bootstrap_admits(tmp_path, cache, locations)


@pytest.mark.parametrize("fault,message", [
    ("missing-proof", "The payload has no regular file siteops-install.zip.attestation.jsonl."),
    ("linked-bundle", "The payload has no regular file siteops-install.zip."),
    ("short-commit", "--source-commit must be a full lowercase commit SHA."),
    ("spaced-release", "Release, repository, source ref and caller must be text without spaces."),
    ("unknown-option", "Unknown option: --skip-verification"),
    ("missing-value", "--caller requires a value."),
    ("not-linux", "Run the candidate installation on Linux, like the bootstrap it starts."),
    ("other-cached", "already holds a different siteops-install.zip."),
    ("linked-cached", "already holds a different siteops-install.zip."),
    ("unknown-commit", "The clone that holds this script has no commit"),
    ("changed-bootstrap", "The payload's siteops-bootstrap.sh differs from scripts/bootstrap/siteops-bootstrap.sh at"),
])
def test_candidate_script_refuses_before_running_the_bootstrap(tmp_path, fault, message):
    payload = _candidate_payload(tmp_path)
    values = CANDIDATES["release"]
    release, commit = values[:2]
    script = CANDIDATE_SCRIPT
    if fault in {"linked-bundle", "other-cached", "linked-cached", "unknown-commit", "changed-bootstrap"}:
        if sys.platform != "linux":
            pytest.skip("Symbolic links, commit checks and private storage admission need the Linux lane.")
        script, commit = _candidate_source(tmp_path)
        values = (release, commit, *values[2:])
    arguments = ["--payload", "candidate", "--release", release, "--source-commit", commit]
    cache = _candidate_cache(tmp_path, values)
    if fault == "missing-proof":
        (payload / "siteops-install.zip.attestation.jsonl").unlink()
    elif fault == "linked-bundle":
        (payload / "siteops-install.zip").rename(tmp_path / "bundle.zip")
        (payload / "siteops-install.zip").symlink_to(tmp_path / "bundle.zip")
    elif fault == "short-commit":
        arguments[-1] = commit[:12]
    elif fault == "spaced-release":
        arguments[3] = "v1.0.0b8 --replace"
    elif fault == "unknown-option":
        arguments.append("--skip-verification")
    elif fault == "missing-value":
        arguments.append("--caller")
    elif fault == "not-linux":
        (tmp_path / "bin").mkdir()
        write_executable(tmp_path / "bin" / "uname", "#!/usr/bin/env bash\necho Darwin\n")
    elif fault == "other-cached":
        _private_directories(tmp_path, cache)
        (cache / "siteops-install.zip").write_bytes(b"another candidate")
    elif fault == "linked-cached":
        _private_directories(tmp_path, cache)
        (tmp_path / "elsewhere.zip").write_bytes((payload / "siteops-install.zip").read_bytes())
        (cache / "siteops-install.zip").symlink_to(tmp_path / "elsewhere.zip")
    elif fault == "unknown-commit":
        arguments[-1] = "c" * 40
    else:
        # A payload bootstrap that would skip its checks runs nowhere.
        write_executable(payload / "siteops-bootstrap.sh", _RECORDING_BOOTSTRAP.replace("set -euo", "set -uo"))
    result = _run_candidate_script(tmp_path, *arguments, script=script)
    assert result.returncode == 1, result.stdout + result.stderr
    assert message in result.stderr
    assert not (tmp_path / "bootstrap-call").exists()
    if fault == "other-cached":
        assert (cache / "siteops-install.zip").read_bytes() == b"another candidate"
    if fault in {"other-cached", "linked-cached"}:
        assert not (cache / "siteops-install.zip.attestation.jsonl").exists()
    else:
        assert not (tmp_path / "siteops-candidate").exists()


@_LINUX_ONLY
@pytest.mark.parametrize("fault", ["linked-trial", "linked-share", "linked-home", "shared-home", "open-trial"])
def test_candidate_script_refuses_redirected_or_shared_storage_before_writing(tmp_path, fault):
    payload = _candidate_payload(tmp_path)
    script, commit = _candidate_source(tmp_path)
    release = CANDIDATES["release"][0]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    home = tmp_path / "home"
    if fault == "linked-home":
        # The home itself is reached through a link, as the trial would be.
        home.symlink_to(elsewhere, target_is_directory=True)
    else:
        home.mkdir(mode=0o700)
    trial = home / "siteops-candidate"
    if fault == "linked-trial":
        trial.symlink_to(elsewhere, target_is_directory=True)
    elif fault == "linked-share":
        trial.mkdir(mode=0o700)
        (trial / "share").symlink_to(elsewhere, target_is_directory=True)
    elif fault == "shared-home":
        home.chmod(0o777)
    elif fault == "open-trial":
        trial.mkdir()
        trial.chmod(0o755)
    result = _run_candidate_script(
        tmp_path, "--payload", "candidate", "--release", release, "--source-commit", commit, home=home, script=script,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Choose a HOME whose directories are not symbolic links" in result.stderr
    assert not (tmp_path / "bootstrap-call").exists() and not (home / "bootstrap-call").exists()
    assert list(elsewhere.iterdir()) == []
    if fault in {"shared-home", "open-trial"}:
        assert not (trial / "share").exists()
    assert payload.is_dir()


@_LINUX_ONLY
def test_candidate_script_leaves_no_partial_file_in_the_cache(tmp_path):
    _candidate_payload(tmp_path)
    script, commit = _candidate_source(tmp_path)
    release = CANDIDATES["release"][0]
    arguments = ["--payload", "candidate", "--release", release, "--source-commit", commit]
    (tmp_path / "bin").mkdir()
    # A copy that stops partway, as an interrupted transfer would.
    write_executable(tmp_path / "bin" / "cp", '#!/usr/bin/env bash\nprintf partial > "${@: -1}"\nexit 1\n')
    interrupted = _run_candidate_script(tmp_path, *arguments, script=script)
    assert interrupted.returncode == 1, interrupted.stdout + interrupted.stderr
    cache = _candidate_cache(tmp_path, (release, commit, *CANDIDATES["release"][2:]))
    assert list(cache.iterdir()) == []
    assert sorted(path.name for path in (tmp_path / "siteops-candidate").iterdir()) == ["share"]
    shutil.rmtree(tmp_path / "bin")
    result = _run_candidate_script(tmp_path, *arguments, script=script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(path.name for path in cache.iterdir()) == [
        "siteops-install.zip", "siteops-install.zip.attestation.jsonl",
    ]


# A POSIX default ACL that gives new entries owner rwx, group r-x and other rwx regardless of umask.
_OPEN_DEFAULT_ACL = (2).to_bytes(4, "little") + b"".join(
    tag.to_bytes(2, "little") + permissions.to_bytes(2, "little") + (0xFFFFFFFF).to_bytes(4, "little")
    for tag, permissions in ((0x01, 7), (0x04, 5), (0x20, 7))
)


def _candidate_trial(tmp_path):
    _candidate_payload(tmp_path)
    script, commit = _candidate_source(tmp_path)
    release = CANDIDATES["release"][0]
    cache = _candidate_cache(tmp_path, (release, commit, *CANDIDATES["release"][2:]))
    arguments = ["--payload", "candidate", "--release", release, "--source-commit", commit]
    return script, arguments, _private_directories(tmp_path, cache)


@_LINUX_ONLY
def test_candidate_script_removes_its_privacy_probe_so_a_repaired_cache_installs(tmp_path):
    script, arguments, cache = _candidate_trial(tmp_path)
    try:
        os.setxattr(cache, "system.posix_acl_default", _OPEN_DEFAULT_ACL)
    except OSError as error:
        pytest.skip(f"The test filesystem has no POSIX default ACLs: {error}")
    refused = _run_candidate_script(tmp_path, *arguments, script=script)
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "do not stay private. Remove inherited access rules from it, then retry." in refused.stderr
    assert list(cache.iterdir()) == []
    assert not (tmp_path / "bootstrap-call").exists()
    os.removexattr(cache, "system.posix_acl_default")
    result = _run_candidate_script(tmp_path, *arguments, script=script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(path.name for path in cache.iterdir()) == [
        "siteops-install.zip", "siteops-install.zip.attestation.jsonl",
    ]


@_LINUX_ONLY
@pytest.mark.parametrize("taken", ["earlier-probe-names", "linked-probe-name"])
def test_candidate_script_privacy_probe_leaves_existing_entries_untouched(tmp_path, taken):
    script, arguments, cache = _candidate_trial(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    sentinel = outside / "operator-data"
    sentinel.write_bytes(b"operator data must survive\n")
    exports = {}
    if taken == "earlier-probe-names":
        os.link(sentinel, cache / "probe-file")
        (cache / "probe-directory").mkdir()
    else:
        # The probe name chosen for this run is already a link to a directory outside the trial.
        probe = cache / ".private-probe.taken"
        probe.symlink_to(outside, target_is_directory=True)
        (tmp_path / "bin").mkdir()
        write_executable(
            tmp_path / "bin" / "mktemp",
            '#!/usr/bin/env bash\nif [[ "$1" == -u ]]; then printf \'%s\\n\' "$TEST_PROBE"; exit 0; fi\n'
            'PATH="${PATH#*:}" exec mktemp "$@"\n',
        )
        exports["TEST_PROBE"] = bash_path(probe, preserve_symlinks=True)
    result = _run_candidate_script(tmp_path, *arguments, script=script, **exports)
    assert sentinel.read_bytes() == b"operator data must survive\n"
    assert sorted(path.name for path in outside.iterdir()) == ["operator-data"]
    if taken == "earlier-probe-names":
        assert result.returncode == 0, result.stdout + result.stderr
        assert (cache / "probe-file").samefile(sentinel) and (cache / "probe-directory").is_dir()
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "do not stay private." in result.stderr
        assert probe.is_symlink() and not (tmp_path / "bootstrap-call").exists()


@_LINUX_ONLY
def test_candidate_script_runs_the_commit_bootstrap_after_the_payload_changes(tmp_path):
    script, arguments, _ = _candidate_trial(tmp_path)
    (tmp_path / "bin").mkdir()
    # The payload's bootstrap is replaced after the comparison, while the engine files are copied.
    write_executable(
        tmp_path / "bin" / "cp",
        "#!/usr/bin/env bash\n"
        'printf \'#!/usr/bin/env bash\\n: > "$HOME/replaced-bootstrap-ran"\\n\' > candidate/siteops-bootstrap.sh\n'
        'PATH="${PATH#*:}" exec cp "$@"\n',
    )
    result = _run_candidate_script(tmp_path, *arguments, script=script, BOOTSTRAP_EXIT="7")
    assert result.returncode == 7, result.stdout + result.stderr
    assert "replaced-bootstrap-ran" in (tmp_path / "candidate" / "siteops-bootstrap.sh").read_text(encoding="utf-8")
    assert not (tmp_path / "replaced-bootstrap-ran").exists()
    assert (tmp_path / "bootstrap-call").read_text(encoding="utf-8").startswith("--release\n")
    assert not list((tmp_path / "siteops-candidate").glob(".bootstrap-*"))


_REPLACEMENT_BOOTSTRAP = '#!/usr/bin/env bash\n: > "$HOME/replacement-ran"\n'


@_LINUX_ONLY
@pytest.mark.parametrize(
    "case", ["replaced-payload", "original-payload", "git-dir", "object-directory"]
)
def test_candidate_script_reads_the_commit_bootstrap_only_from_its_clone(tmp_path, case):
    payload = _candidate_payload(tmp_path)
    script, commit = _candidate_source(tmp_path)
    source = script.parents[1]
    exports = {}
    if case in {"replaced-payload", "original-payload"}:
        # A replacement ref in the clone substitutes another commit and bootstrap for the requested commit.
        write_executable(
            source / "scripts" / "bootstrap" / "siteops-bootstrap.sh", _REPLACEMENT_BOOTSTRAP
        )
        for command in (
            ["commit", "--quiet", "--all", "--message", "Replacement"],
            ["replace", commit, "HEAD"],
        ):
            subprocess.run([*_CANDIDATE_GIT, *command], cwd=source, check=True, capture_output=True)
        if case == "replaced-payload":
            write_executable(payload / "siteops-bootstrap.sh", _REPLACEMENT_BOOTSTRAP)
    else:
        # The caller's environment selects an empty repository or object store.
        other = tmp_path / "other.git"
        subprocess.run(
            ["git", "init", "--quiet", "--bare", str(other)], check=True, capture_output=True
        )
        if case == "git-dir":
            exports["GIT_DIR"] = bash_path(other)
        else:
            exports["GIT_OBJECT_DIRECTORY"] = bash_path(other / "objects")
    result = _run_candidate_script(
        tmp_path,
        "--payload",
        "candidate",
        "--release",
        CANDIDATES["release"][0],
        "--source-commit",
        commit,
        script=script,
        **exports,
    )
    assert not (tmp_path / "replacement-ran").exists()
    if case == "replaced-payload":
        assert result.returncode == 1, result.stdout + result.stderr
        assert (
            "The payload's siteops-bootstrap.sh differs from scripts/bootstrap/siteops-bootstrap.sh"
            in result.stderr
        )
        assert not (tmp_path / "siteops-candidate").exists()
        assert not (tmp_path / "bootstrap-call").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "bootstrap-call").read_text(encoding="utf-8").startswith("--release\n")


def test_candidate_script_admits_storage_with_the_bootstrap_functions():
    helper = CANDIDATE_SCRIPT.read_text(encoding="utf-8")
    bootstrap = (GUIDE.parent.parent / "scripts" / "bootstrap" / "siteops-bootstrap.sh").read_text(encoding="utf-8")
    names = ("detect_private_group", "writers_trusted", "trusted_parent", "admit_directory", "admit_file")
    for name in names:
        pattern = rf"(?ms)^{name}\(\) \{{.*?^\}}"
        assert re.search(pattern, helper).group() == re.search(pattern, bootstrap).group(), name
    first_write = min(helper.index(marker) for marker in ('mktemp "$trial', "cp -- ", "cache_keeps_private \"$cache\""))
    assert helper.index('admit_directory "$trial/share/siteops/install-downloads/$key" private') < first_write
    assert helper.index('cmp -s - "$payload/siteops-bootstrap.sh"') < helper.index('admit_directory "$HOME')
    assert "mkdir -p" not in helper
    # The script fills the cache entry that the bootstrap selects from the same values.
    assert 'key="$(printf \'%s\\0\' "$repository" "$release" "$commit" "$ref" "$caller" | sha256sum' in helper
    assert 'export XDG_DATA_HOME="$trial/share"' in helper
    assert 'data="${XDG_DATA_HOME:-$HOME/.local/share}/siteops"' in bootstrap
    assert (
        'selection_id="$(printf \'%s\\0\' "$repository" "$engine_release" "$engine_commit" "$engine_ref" "$engine_caller" |'
        in bootstrap
    )
    assert 'cache="$admitted/$selection_id"' in bootstrap
    # The bootstrap keeps these uv locations and creates them privately when they are missing.
    assert "UV_TOOL_DIR|UV_TOOL_BIN_DIR|UV_PYTHON_INSTALL_DIR|UV_PYTHON_INSTALL_MIRROR)" in bootstrap
    assert 'admit_directory "${!name}" shared ||' in bootstrap
